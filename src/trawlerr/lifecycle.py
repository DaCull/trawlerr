"""The library lifecycle: what users think of tracks, and loose tracks to remove.

Signals come from Navidrome, read as each user (their own API key): every song
with that user's play count, last play, rating and star, per library, plus the
songs in their playlists. Likes are stars or high ratings; a dislike is a low
rating (1 by default). They're stored in trawlerr's database and refreshed every
`signals_every_s`.

Loose-store tracks are matched to their Navidrome songs (by the song ID trawlerr
noted when it fetched the file, else by MusicBrainz ID, else by title and
artist), and the cleanup report proposes ones nobody wants: disliked by someone
and liked by nobody, or never played for `unplayed_days` and in nobody's
playlist. Nothing is removed unless asked for by ID, and only proposed tracks
can be. The main library is never touched."""

import hashlib
import logging
import sqlite3
import threading
import time
from datetime import datetime

from .util import norm

log = logging.getLogger("trawlerr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS nd_songs (
    song_id TEXT PRIMARY KEY, library TEXT NOT NULL, title TEXT, artist TEXT, mbid TEXT,
    created REAL, synced REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nd_user_songs (
    user TEXT NOT NULL, song_id TEXT NOT NULL, play_count INTEGER NOT NULL DEFAULT 0,
    last_played REAL, rating INTEGER NOT NULL DEFAULT 0, starred REAL,
    PRIMARY KEY (user, song_id)
);
CREATE TABLE IF NOT EXISTS nd_playlist_songs (
    user TEXT NOT NULL, playlist_id TEXT NOT NULL, playlist TEXT, song_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nd_playlist_song ON nd_playlist_songs (song_id);
CREATE TABLE IF NOT EXISTS nd_sync (
    user TEXT PRIMARY KEY, at REAL NOT NULL, songs INTEGER, playlists INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS removed (
    path TEXT NOT NULL, title TEXT, artist TEXT, reason TEXT, at REAL NOT NULL
);
"""

DAY = 86400


def when(iso):
    """An ISO 8601 date from Navidrome -> epoch seconds (None if absent)."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def track_id(path):
    """A short stable ID for a loose track, to name it when removing."""
    return hashlib.sha1(path.encode()).hexdigest()[:10]


class Lifecycle:
    def __init__(self, cfg, navidrome, library, jobs, db_path, now=time.time):
        self.cfg, self.navidrome, self.library, self.jobs, self.now = cfg, navidrome, library, jobs, now
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self._stop = threading.Event()
        with self.lock:
            self.conn.executescript(SCHEMA)

    # -- reading signals ------------------------------------------------------------
    def users(self):
        """[(name, Navidrome client as that user)]."""
        if self.cfg.users:
            return [(u.name, self.navidrome.as_user(u.navidrome_api_key)) for u in self.cfg.users]
        return [(None, self.navidrome)]  # the owner of [navidrome].api_key; named at sync

    def sync(self):
        """Read every user's signals now. Returns {user: summary or error}."""
        out = {}
        for name, nav in self.users():
            started = self.now()
            try:
                name = name or nav.username() or "owner"
                songs, user_rows, libs = [], [], {}
                for lib in nav.libraries():
                    libs[str(lib["id"])] = lib["name"]
                    for s in nav.songs(lib["id"]):
                        songs.append((s, lib["name"]))
                        plays, rating, starred = s.get("playCount") or 0, s.get("userRating") or 0, s.get("starred")
                        if plays or rating or starred:
                            user_rows.append((name, s["id"], plays, when(s.get("played")), rating, when(starred)))
                playlists = nav.playlists()
                self._store(name, started, songs, user_rows, playlists)
                out[name] = {"songs": len(songs), "with_signals": len(user_rows), "playlists": len(playlists)}
            except Exception as e:  # noqa: BLE001 - one user's failure doesn't stop the others
                log.warning("reading %s's Navidrome signals failed: %s", name or "the owner", e)
                with self.lock:
                    self.conn.execute(
                        "INSERT OR REPLACE INTO nd_sync (user, at, error) VALUES (?, ?, ?)",
                        (name or "owner", started, str(e)),
                    )
                    self.conn.commit()
                out[name or "owner"] = {"error": str(e)}
        return out

    def _store(self, user, started, songs, user_rows, playlists):
        with self.lock, self.conn:
            for s, lib in songs:
                self.conn.execute(
                    "INSERT OR REPLACE INTO nd_songs (song_id, library, title, artist, mbid, created, synced) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        s["id"],
                        lib,
                        s.get("title", ""),
                        s.get("displayArtist") or s.get("artist", ""),
                        s.get("musicBrainzId") or "",
                        when(s.get("created")),
                        started,
                    ),
                )
            self.conn.execute("DELETE FROM nd_user_songs WHERE user = ?", (user,))
            self.conn.executemany("INSERT INTO nd_user_songs VALUES (?, ?, ?, ?, ?, ?)", user_rows)
            self.conn.execute("DELETE FROM nd_playlist_songs WHERE user = ?", (user,))
            self.conn.executemany(
                "INSERT INTO nd_playlist_songs VALUES (?, ?, ?, ?)",
                [(user, p["id"], p["name"], sid) for p in playlists for sid in p["songs"]],
            )
            # songs gone from Navidrome (not seen by any sync in two rounds)
            self.conn.execute(
                "DELETE FROM nd_songs WHERE synced < ?", (started - 2 * max(self.cfg.lifecycle.signals_every_s, 60),)
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO nd_sync (user, at, songs, playlists, error) VALUES (?, ?, ?, ?, NULL)",
                (user, started, len(songs), len(playlists)),
            )

    def last_syncs(self):
        with self.lock:
            return [dict(r) for r in self.conn.execute("SELECT * FROM nd_sync ORDER BY user")]

    def start(self):
        """Read signals now and then every signals_every_s, in the background."""

        def loop():
            while True:
                try:
                    self.sync()
                except Exception:
                    log.exception("signals sync failed")
                if self._stop.wait(max(self.cfg.lifecycle.signals_every_s, 300)):
                    return

        threading.Thread(target=loop, name="signals", daemon=True).start()

    def stop(self):
        self._stop.set()

    # -- loose tracks and their signals -------------------------------------------
    def loose(self):
        """Every loose-store track with its Navidrome song and everyone's signals."""
        with self.lock:
            songs = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT * FROM nd_songs WHERE library = ?", (self.cfg.lifecycle.loose_library,)
                )
            ]
            signals = {}
            for r in self.conn.execute("SELECT * FROM nd_user_songs"):
                signals.setdefault(r["song_id"], []).append(dict(r))
            in_playlists = {}
            for r in self.conn.execute("SELECT user, playlist, song_id FROM nd_playlist_songs"):
                in_playlists.setdefault(r["song_id"], []).append(f"{r['playlist']} ({r['user']})")
        by_id = {s["song_id"]: s for s in songs}
        by_mbid, by_name = {}, {}
        for s in songs:
            if s["mbid"]:
                by_mbid.setdefault(s["mbid"].lower(), []).append(s)
            by_name.setdefault((norm(s["title"]), norm(s["artist"])), []).append(s)
        known = self.jobs.song_ids_by_path() if self.jobs else {}

        out, taken = [], set()
        tracks = self.library.loose_tracks()
        for t in tracks:  # the song ID noted at fetch time first: exact
            sid = known.get(t["path"])
            t["song"] = by_id.get(sid) if sid and sid not in taken else None
            if t["song"]:
                taken.add(sid)
        for t in tracks:
            if not t["song"]:
                pool = by_mbid.get(t["mbid"].lower(), []) if t["mbid"] else []
                pool = pool or by_name.get((norm(t["title"]), norm(t["artist"])), [])
                free = [s for s in pool if s["song_id"] not in taken]
                # two copies with the same tags can't be told apart: don't guess
                if len(free) == 1 and len(pool) == 1:
                    t["song"] = free[0]
                    taken.add(free[0]["song_id"])
                elif len(pool) > 1:
                    t["ambiguous"] = True
            sid = t["song"]["song_id"] if t["song"] else None
            out.append(
                {
                    "id": track_id(t["path"]),
                    "path": t["path"],
                    "title": t["title"],
                    "artist": t["artist"],
                    "navidrome_id": sid,
                    "added": t["song"]["created"] if t["song"] else None,
                    "signals": signals.get(sid, []) if sid else [],
                    "playlists": in_playlists.get(sid, []) if sid else [],
                    "matched": bool(sid),
                    "ambiguous": t.get("ambiguous", False),
                }
            )
        return out

    # -- the cleanup report -----------------------------------------------------------
    def proposals(self):
        """Loose tracks nobody seems to want, each with its reasons; plus the tracks
        that couldn't be judged (not matched to a Navidrome song)."""
        lc = self.cfg.lifecycle
        now = self.now()
        synced = [r for r in self.last_syncs() if not r.get("error")]
        proposed, unjudged = [], []
        if not synced:
            return {"proposed": [], "unjudged": [], "note": "no signals read from Navidrome yet"}
        for t in self.loose():
            if not t["matched"]:
                unjudged.append({**t, "why": "two copies with the same tags" if t["ambiguous"] else "not in Navidrome"})
                continue
            liked_by = [s["user"] for s in t["signals"] if s["starred"] or s["rating"] >= lc.like_rating]
            if liked_by:
                continue
            reasons = [
                f"rated {s['rating']} by {s['user']}" for s in t["signals"] if 0 < s["rating"] <= lc.dislike_rating
            ]
            plays = sum(s["play_count"] for s in t["signals"])
            age = (now - t["added"]) / DAY if t["added"] else None
            if not plays and not t["playlists"] and age is not None and age >= lc.unplayed_days:
                reasons.append(f"never played in {int(age)} days, in no playlist")
            if reasons:
                proposed.append({**t, "reasons": reasons, "plays": plays})
        return {"proposed": proposed, "unjudged": unjudged, "signals_read": max(r["at"] for r in synced)}

    def remove(self, ids):
        """Remove proposed loose tracks by ID: out of the loose store, file deleted.
        Returns {"removed": [...], "refused": {id: why}}."""
        current = {t["id"]: t for t in self.proposals()["proposed"]}
        removed, refused = [], {}
        for i in ids:
            t = current.get(i)
            if not t:
                refused[i] = "not a current proposal (run the report again)"
                continue
            try:
                self.library.unregister(t["path"])
            except Exception as e:  # noqa: BLE001
                refused[i] = str(e)
                continue
            with self.lock, self.conn:
                self.conn.execute(
                    "INSERT INTO removed VALUES (?, ?, ?, ?, ?)",
                    (t["path"], t["title"], t["artist"], "; ".join(t["reasons"]), self.now()),
                )
            removed.append({k: t[k] for k in ("id", "path", "title", "artist", "reasons")})
        if removed:
            try:
                self.navidrome.scan()
            except Exception as e:  # noqa: BLE001 - Navidrome catches up at its next scan
                log.info("Navidrome scan after removal failed: %s", e)
        return {"removed": removed, "refused": refused}

    def removed(self, limit=200):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM removed ORDER BY at DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]
