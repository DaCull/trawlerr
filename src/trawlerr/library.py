"""Library backends: is a recording already owned, and register a fetched file.

The musefs backend reads the musefs stores directly (read-only) for the check,
and registers new files in the loose store through musefs's own scanner and the
external-writer contract: the audio file itself is never touched."""

import os
import re
import sqlite3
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


class MusefsLibrary:
    def __init__(self, cfg):
        self.binary = cfg.musefs_binary
        self.loose_db = cfg.loose_db
        self.stores = [cfg.loose_db, *cfg.other_dbs]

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
                        return Owned(db, row[0], "mbid")
                if not want_t or not want_a:
                    continue
                # Pre-filter with SQL LIKE on a word that is plain ASCII in the
                # original title (an accent-stripped word wouldn't match "Canción").
                probe = max((w for w in re.split(r"\W+", title) if w.isascii() and w.isalnum()), key=len, default="")
                sql = "SELECT g.track_id, g.value FROM tags g WHERE g.key = 'title' AND g.ordinal = 0" + (
                    " AND g.value LIKE ?" if probe else ""
                )
                rows = conn.execute(sql, (f"%{probe}%",) if probe else ()).fetchall()
                hits = [tid for tid, value in rows if norm(value) == want_t]
                for tid in hits:
                    names = {
                        norm(v)
                        for (v,) in conn.execute(
                            "SELECT value FROM tags WHERE track_id = ? AND key IN ('artist', 'albumartist')", (tid,)
                        )
                    }
                    if want_a not in names:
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
                    return Owned(db, path, "name")
            finally:
                conn.close()
        return None

    # -- registering a fetched file ----------------------------------------
    def register(self, path, tags):
        """Add `path` to the loose store and give it these tags (store only).

        `tags` is a list of (key, value) pairs, or a function that gets the file's
        own tags ({lower-case key: [values]}) and returns the pairs to write."""
        from musefs_common import paths, scan, store

        # musefs skips a file that "changed during probe": slskd may still be finishing
        # it off (moving it, setting its time). Give it a few seconds and try again.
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
            return tid
        finally:
            conn.close()

    # -- removing a rejected file ----------------------------------------------
    def unregister(self, path, keep_dir=None):
        """Forget a fetched file and delete it: the requester said it's the wrong one.
        Only ever for files in the loose store (trawlerr's own downloads)."""
        from musefs_common import paths, store

        conn = store.connect(self.loose_db)
        try:
            store.check_schema_version(conn)
            tid = store.track_id_for_path(conn, paths.realpath_key(path))
            if tid is None:
                raise RuntimeError(f"{path} isn't in the loose library")
            store.delete_tracks(conn, [tid])
            conn.commit()
        finally:
            conn.close()
        if os.path.exists(path):
            os.remove(path)
        folder = os.path.dirname(path)
        if keep_dir and os.path.realpath(folder) == os.path.realpath(keep_dir):
            return
        try:
            os.rmdir(folder)  # only if that left it empty
        except OSError:
            pass


def make_library(cfg):
    if cfg.backend == "musefs":
        return MusefsLibrary(cfg)
    raise ValueError(f"unknown library backend {cfg.backend!r}")
