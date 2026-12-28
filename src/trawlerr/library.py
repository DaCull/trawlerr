"""Library backends: is a recording already owned, and register a fetched file.

A backend has find, loose_tracks, owned_at, register, set_mbid and unregister. There are
two: musefs, here, and a plain folder (folder.py).

The musefs backend reads the musefs stores directly (read-only) for the check,
and registers new files in the loose store through musefs's own scanner and the
external-writer contract: the audio file itself is never touched."""

import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass

from .util import norm

MBID_KEYS = ("musicbrainz_trackid", "musicbrainz_track_id")
LIVE_WORDS = {"live", "unplugged", "concert", "bootleg"}


@dataclass
class Owned:
    store: str  # path of the store that has it
    path: str  # the backing file
    how: str  # "mbid" or "name"
    title: str = ""  # its stored title and artist, to find it in the media server by
    artist: str = ""


# the hourly refresh (or another registration) can hold the loose store for a while
LOCKED_WAITS_S = (5, 10, 20, 30, 45, 60)
_register_lock = threading.Lock()


def inside(path, root):
    """Is this file in that folder, once links are followed?"""
    root = os.path.realpath(root)
    return os.path.commonpath([root, os.path.realpath(path)]) == root


def _locked(e):
    return "database is locked" in str(e) or "database is busy" in str(e)


def _bare(title):
    """The title without bracketed notes, unless they name a version (Live, a remix,
    an edit): then None, since the plain title is a different recording."""
    from .matcher import VARIANT_WORDS

    inside = " ".join(re.findall(r"[\(\[]([^\)\]]*)[\)\]]", title or ""))
    if not inside or set(norm(inside).split()) & VARIANT_WORDS:
        return None
    return norm(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", " ", title)) or None


class MusefsLibrary:
    def __init__(self, cfg):
        self.binary = cfg.musefs_binary
        self.loose_db = cfg.loose_db
        self.stores = [cfg.loose_db, *cfg.other_dbs]
        self.downloads_dir = None  # set by App: the only folder files may be deleted from

    # -- the check -------------------------------------------------------
    @staticmethod
    def _ro(db):
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def find(self, artist, title, mbid=None):
        """Where this exact recording already is, or None.

        By MusicBrainz recording ID first; otherwise by artist and the full
        title (so "Song (Live)" does not count as "Song"). A name match from a
        release tagged as live (Picard/Lidarr's releasetype "album; live") only
        counts when a live version was asked for, since live albums usually
        keep the plain song title."""
        want_t, want_a = norm(title), norm(artist)
        want_live = bool(set(want_t.split()) & LIVE_WORDS)
        # "Song (Single Version)" or "Song (feat. X)" may be stored as plain "Song";
        # used only when no store has the full title
        bare_t = _bare(title)
        for want in (want_t, bare_t) if bare_t and bare_t != want_t else (want_t,):
            found = self._find(artist, title, mbid if want == want_t else None, want, want_a, want_live)
            if found:
                return found
        return None

    def _find(self, artist, title, mbid, want_t, want_a, want_live):
        for db in self.stores:
            if not os.path.exists(db):
                continue
            conn = self._ro(db)
            try:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tags'").fetchone():
                    continue  # a store musefs hasn't initialised yet
                if mbid:
                    row = conn.execute(
                        "SELECT t.backing_path FROM tags g JOIN tracks t ON t.id = g.track_id "
                        "WHERE lower(replace(g.key, ' ', '_')) IN (?, ?) AND lower(g.value) = ? LIMIT 1",
                        (*MBID_KEYS, mbid.lower()),
                    ).fetchone()
                    if row:
                        return Owned(db, row[0], "mbid", title, artist)
                if not want_t or not want_a:
                    continue
                # Pre-filter with SQL LIKE on a word that is plain ASCII in the
                # original title (an accent-stripped word wouldn't match "Canción").
                probe = max(
                    (w for w in re.split(r"\W+", title) if w.isascii() and w.isalnum() and w.lower() in want_t.split()),
                    key=len,
                    default="",
                )
                sql = "SELECT g.track_id, g.value FROM tags g WHERE g.key = 'title' AND g.ordinal = 0" + (
                    " AND g.value LIKE ?" if probe else ""
                )
                rows = conn.execute(sql, (f"%{probe}%",) if probe else ()).fetchall()
                hits = [(tid, value) for tid, value in rows if norm(value) == want_t]
                for tid, stored_title in hits:
                    artists = conn.execute(
                        "SELECT key, value FROM tags WHERE track_id = ? AND key IN ('artist', 'albumartist')", (tid,)
                    ).fetchall()
                    if want_a not in {norm(v) for _, v in artists}:
                        continue
                    types = " ".join(
                        norm(v)
                        for (v,) in conn.execute(
                            "SELECT value FROM tags WHERE track_id = ? AND lower(replace(key, ' ', '_')) IN "
                            "('releasetype', 'musicbrainz_albumtype', 'release_type')",
                            (tid,),
                        )
                    )
                    if not want_live and set(types.split()) & LIVE_WORDS:
                        continue  # a live album's "Song" isn't the studio "Song"
                    (path,) = conn.execute("SELECT backing_path FROM tracks WHERE id = ?", (tid,)).fetchone()
                    stored_artist = next((v for k, v in artists if k == "artist"), artist)
                    return Owned(db, path, "name", stored_title, stored_artist)
            finally:
                conn.close()
        return None

    def loose_tracks(self, max_age=0):
        """Every track in the loose store: [{path, title, artist, mbid}]."""
        if not os.path.exists(self.loose_db):
            return []
        conn = self._ro(self.loose_db)
        try:
            rows = conn.execute(
                "SELECT t.id, t.backing_path, g.key, g.value FROM tracks t LEFT JOIN tags g ON g.track_id = t.id "
                f"AND g.key IN ('title', 'artist', {', '.join('?' * len(MBID_KEYS))}) ORDER BY t.id, g.ordinal",
                MBID_KEYS,
            ).fetchall()
        except sqlite3.OperationalError:  # a store musefs hasn't initialised yet
            return []
        finally:
            conn.close()
        tracks = {}
        for tid, path, key, value in rows:
            t = tracks.setdefault(tid, {"path": path, "title": "", "artist": "", "mbid": ""})
            field_ = "mbid" if key in MBID_KEYS else key
            if field_ and value and not t.get(field_):
                t[field_] = value
        return list(tracks.values())

    def owned_at(self, path):
        """The loose-store track for a file trawlerr fetched, if it's still there."""
        if not path or not os.path.exists(self.loose_db):
            return None
        conn = self._ro(self.loose_db)
        try:
            row = conn.execute(
                "SELECT id, backing_path FROM tracks WHERE backing_path IN (?, ?)", (path, os.path.realpath(path))
            ).fetchone()
            if not row:
                return None
            tags = {}
            for k, v in conn.execute(
                "SELECT key, value FROM tags WHERE track_id = ? AND key IN ('title', 'artist') ORDER BY ordinal",
                (row[0],),
            ):
                tags.setdefault(k, v)
            return Owned(self.loose_db, row[1], "earlier request", tags.get("title", ""), tags.get("artist", ""))
        except sqlite3.OperationalError:  # a store musefs hasn't initialised yet
            return None
        finally:
            conn.close()

    # -- registering a fetched file ----------------------------------------
    def register(self, path, tags):
        """Add `path` to the loose store and give it these tags (store only); returns
        where the file is, which is where it was.

        `tags` is a list of (key, value) pairs, or a function that gets the file's
        own tags ({lower-case key: [values]}) and returns the pairs to write."""
        from musefs_common import paths, scan, store

        # musefs skips a file that "changed during probe": slskd may still be finishing
        # it off (moving it, setting its time). Give it a few seconds and try again.
        with _register_lock:  # one registration at a time from trawlerr itself
            waits = iter(LOCKED_WAITS_S)
            while True:
                try:
                    return self._register(path, tags, scan, store, paths)
                except Exception as e:
                    wait = next(waits, None) if _locked(e) else None
                    if wait is None:
                        raise
                    time.sleep(wait)

    def _register(self, path, tags, scan, store, paths):
        for attempt in range(4):
            result = scan.run_scan(self.binary, self.loose_db, path, timeout=300)
            if "changed during probe" not in (result.stderr or ""):
                break
            time.sleep(3 * (attempt + 1))
        conn = store.connect(self.loose_db)
        try:
            store.check_schema_version(conn)
            tid = store.track_id_for_path(conn, paths.realpath_key(path))
            if tid is None:
                raise RuntimeError(f"musefs did not ingest {path}" + (f": {result.stderr}" if result.stderr else ""))
            if callable(tags):
                own = {}
                for row in store.tags_for_track(conn, tid):
                    if row.value_blob is None:
                        own.setdefault(row.key.lower(), []).append(row.value)
                tags = tags(own)
            if tags:
                store.merge_tags(conn, tid, list(tags), [])
            conn.commit()
            return path
        finally:
            conn.close()

    def set_mbid(self, path, mbid):
        """Give a loose track its MusicBrainz recording ID, and nothing else: musefs
        builds the view's folders from the other tags, and moving the file there
        would make it a new song to Navidrome (losing its plays, stars, playlists)."""
        from musefs_common import paths, store

        with _register_lock:
            conn = store.connect(self.loose_db)
            try:
                store.check_schema_version(conn)
                tid = store.track_id_for_path(conn, paths.realpath_key(path))
                if tid is None:
                    raise RuntimeError(f"{path} isn't in the loose library")
                store.merge_tags(conn, tid, [(MBID_KEYS[0], mbid)], list(MBID_KEYS[1:]))
                conn.commit()
            finally:
                conn.close()

    # -- removing a rejected file ----------------------------------------------
    def unregister(self, path, keep_dir=None):
        """Forget a fetched file and delete it: the requester said it's the wrong one.
        Only ever for files in the loose store and inside slskd's downloads folder
        (trawlerr's own downloads); that folder itself is never removed."""
        from musefs_common import paths, store

        root = self.downloads_dir or keep_dir
        if not root:  # nothing says which files are trawlerr's own: then none are deleted
            raise RuntimeError("the downloads folder isn't known, so nothing is removed")
        if not inside(path, root):
            raise RuntimeError(f"{path} isn't in the downloads folder ({root}): remove it yourself if it should go")
        with _register_lock:
            conn = store.connect(self.loose_db)
            try:
                store.check_schema_version(conn)
                tid = store.track_id_for_path(conn, paths.realpath_key(path))
                if tid is None:
                    raise RuntimeError(f"{path} isn't in the loose library")
                store.delete_tracks(conn, [tid])
                if os.path.exists(path):  # before the commit: if it can't go, the store keeps it too
                    os.remove(path)
                conn.commit()
            finally:
                conn.close()
        folder = os.path.dirname(path)
        if os.path.realpath(folder) == os.path.realpath(root):
            return
        try:
            os.rmdir(folder)  # only if that left it empty
        except OSError:
            pass


def make_library(cfg):
    if cfg.backend == "musefs":
        return MusefsLibrary(cfg)
    if cfg.backend == "folder":
        from .folder import FolderLibrary

        return FolderLibrary(cfg)
    raise ValueError(f"unknown library backend {cfg.backend!r}")
