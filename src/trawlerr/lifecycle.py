"""The library lifecycle: what users think of tracks, and what to do about it.

Signals come from Navidrome, read as each user (their own API key): every song
with that user's play count, last play, rating and star, per library, plus the
songs in their playlists and which libraries they can see. They're stored in
trawlerr's database and refreshed every `signals_every_s`.

Tracks in the judged libraries get a verdict from each user who can see them, by
the policy's rules (policy.py), and the verdicts are combined: tracks to upgrade
(their albums go to the gate, gate.py), to purge, and blocks per user (which every
request for that user is checked against). Only loose-store tracks can actually be removed, only
when proposed, and only when asked for by ID. Loose tracks are matched to their
Navidrome songs by the song ID noted when trawlerr fetched them, else MusicBrainz
ID, else title and artist; same-tagged copies aren't guessed."""

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime

from .matcher import tidy_title
from .policy import DEFAULT_COMBINE, DEFAULT_RULES, Policy, View, combine, describe
from .util import connect, norm, split_artists

log = logging.getLogger("trawlerr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS nd_songs (
    song_id TEXT PRIMARY KEY, library TEXT NOT NULL, title TEXT, artist TEXT, mbid TEXT,
    created REAL, synced REAL NOT NULL, album TEXT
);
CREATE TABLE IF NOT EXISTS nd_user_songs (
    user TEXT NOT NULL, song_id TEXT NOT NULL, play_count INTEGER NOT NULL DEFAULT 0,
    last_played REAL, rating INTEGER NOT NULL DEFAULT 0, starred REAL,
    PRIMARY KEY (user, song_id)
);
CREATE TABLE IF NOT EXISTS nd_playlist_songs (
    user TEXT NOT NULL, playlist_id TEXT NOT NULL, playlist TEXT, song_id TEXT NOT NULL, played REAL
);
CREATE INDEX IF NOT EXISTS nd_playlist_song ON nd_playlist_songs (song_id);
CREATE INDEX IF NOT EXISTS nd_song_library ON nd_songs (library);
CREATE INDEX IF NOT EXISTS nd_user_song ON nd_user_songs (song_id);
CREATE TABLE IF NOT EXISTS nd_sync (
    user TEXT PRIMARY KEY, at REAL NOT NULL, songs INTEGER, playlists INTEGER, libraries TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS removed (
    path TEXT NOT NULL, title TEXT, artist TEXT, reason TEXT, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    user TEXT NOT NULL, artist TEXT NOT NULL, title TEXT NOT NULL, mbid TEXT, rule TEXT, at REAL NOT NULL,
    song_id TEXT, aliases TEXT, PRIMARY KEY (user, artist, title)
);
CREATE INDEX IF NOT EXISTS block_title ON blocks (user, title);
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


def lib_key(name):
    return " ".join((name or "").casefold().split())


def resolve(name, available):
    """The library a configured name means: the one spelt exactly so, else the only
    one that differs just in capitals or spacing ("Loose tracks" -> "Loose Tracks").
    None if there's none, or several ("music" and "MUSIC"): see ambiguous()."""
    if name in available:
        return name
    folded = [a for a in available if lib_key(a) == lib_key(name)]
    return folded[0] if len(folded) == 1 else None


def ambiguous(name, available):
    return name not in available and sum(lib_key(a) == lib_key(name) for a in available) > 1


def track_id(key):
    """A short stable ID for a judged track (its file path, or song ID), for removing."""
    return hashlib.sha1(key.encode()).hexdigest()[:10]


class Lifecycle:
    def __init__(self, cfg, navidrome, library, jobs, db_path, now=time.time):
        self.cfg, self.navidrome, self.library, self.jobs, self.now = cfg, navidrome, library, jobs, now
        self.remembered = None  # set by App: the request wordings that fetched each loose file
        self.gate = None  # set by App: album upgrades
        self.last_run = None
        self.conn = connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._sync_lock = threading.Lock()  # one reading at a time (the timer, and "read now")
        with self.lock:
            self.conn.executescript(SCHEMA)
            if "aliases" not in {r[1] for r in self.conn.execute("PRAGMA table_info(blocks)")}:  # 0.4.x
                self.conn.execute("ALTER TABLE blocks ADD COLUMN aliases TEXT")
            if "played" not in {r[1] for r in self.conn.execute("PRAGMA table_info(nd_playlist_songs)")}:  # < 0.15
                self.conn.execute("ALTER TABLE nd_playlist_songs ADD COLUMN played REAL")
            if "album" not in {r[1] for r in self.conn.execute("PRAGMA table_info(nd_songs)")}:  # < 0.16
                self.conn.execute("ALTER TABLE nd_songs ADD COLUMN album TEXT")
            self.conn.commit()

    # -- policy ---------------------------------------------------------------------
    def policy(self, user=None):
        """The policy for one user: their own rules if they have some."""
        lc = self.cfg.lifecycle
        own = next((u.rules for u in self.cfg.users if u.name == user and u.rules), None)
        return Policy(
            rules=own or lc.rules or list(DEFAULT_RULES),
            combine={**DEFAULT_COMBINE, **lc.combine},
            playlist_active_days=lc.playlist_active_days,
        )

    def describe(self):
        """The policy as data (for a settings page, or to check the config)."""
        out = {"default": describe(self.policy())}
        out["users"] = {u.name: describe(self.policy(u.name))["rules"] for u in self.cfg.users if u.rules}
        out["libraries"] = {
            "read": self.cfg.lifecycle.read_libraries or "all",
            "judged": self.cfg.lifecycle.judge_libraries,
            "removable": [self.cfg.lifecycle.loose_library],
        }
        return out

    # -- reading signals ------------------------------------------------------------
    def users(self):
        """[(name, Navidrome client as that user)]."""
        if self.cfg.users:
            return [(u.name, self.navidrome.as_user(u.navidrome_api_key)) for u in self.cfg.users]
        return [(None, self.navidrome)]  # the owner of [navidrome].api_key; named at sync

    def sync(self):
        """Read every user's signals now, then judge (keeping blocks current).
        Returns {user: summary or error}."""
        with self._sync_lock:
            return self._sync()

    def _sync(self):
        out = {}
        lc = self.cfg.lifecycle
        # what's judged is all that needs reading (a playlist's activity comes from its own
        # entries), unless read_libraries names more
        wanted = lc.read_libraries or [*lc.judge_libraries, lc.loose_library]
        # the other libraries' songs (not anyone's signals for them) are only needed to
        # find an upgraded album's copy of a loose track: read once, by the first user
        reference_needed = self.gate is not None
        for name, nav in self.users():
            started = self.now()
            try:
                name = name or nav.username() or "owner"
                songs, user_rows = [], []
                libs = nav.libraries()
                seen = [lib["name"] for lib in libs]
                read = {resolve(n, seen) for n in wanted}
                reference = []
                for lib in libs:
                    if lib["name"] not in read:
                        if reference_needed:
                            reference += [(s, lib["name"]) for s in nav.songs(lib["id"])]
                        continue
                    for s in nav.songs(lib["id"]):
                        songs.append((s, lib["name"]))
                        plays, rating, starred = s.get("playCount") or 0, s.get("userRating") or 0, s.get("starred")
                        if plays or rating or starred:
                            user_rows.append((name, s["id"], plays, when(s.get("played")), rating, when(starred)))
                playlists = nav.playlists()
                whole = read | ({*seen} if reference_needed else set())  # libraries read from end to end
                self._store(name, started, songs + reference, user_rows, playlists, seen, whole)
                reference_needed = False  # read; the next users skip it
                out[name] = {"songs": len(songs), "with_signals": len(user_rows), "playlists": len(playlists)}
            except Exception as e:  # noqa: BLE001 - one user's failure doesn't stop the others
                log.warning("reading %s's Navidrome signals failed: %s", name or "the owner", e)
                name = name or self._owner_before()  # couldn't be named this time
                with self.lock, self.conn:
                    self.conn.execute(
                        "INSERT INTO nd_sync (user, at, error) VALUES (?, ?, ?) "
                        "ON CONFLICT (user) DO UPDATE SET at = excluded.at, error = excluded.error",
                        (name or "owner", started, str(e)),
                    )
                out[name or "owner"] = {"error": str(e)}
        self._forget_others(out)
        try:
            report = self.decide()  # keeps the block list current
            if self.gate and "upgrade" in report:
                self.gate.run(report["upgrade"])
                if self.cfg.gate.loose_after_upgrade == "remove":
                    ids = [t["id"] for t in self.decide().get("superseded", [])]
                    if ids:
                        log.info("removing %d loose copies superseded by album upgrades", len(ids))
                        self.remove(ids)
        except Exception:
            log.exception("judging tracks after the signals sync failed")
        return out

    def _owner_before(self):
        """The one user's name as an earlier reading gave it (none are configured)."""
        rows = [r for r in self.last_syncs() if r["user"] != "owner"]
        return rows[0]["user"] if len(rows) == 1 else None

    def _forget_others(self, users):
        """Users no longer in the config (or an owner who couldn't be named once) have no
        say: their old signals, or an old error, would hold up judging for ever."""
        marks = ", ".join("?" * len(users)) or "NULL"
        with self.lock, self.conn:
            for table in ("nd_sync", "nd_user_songs", "nd_playlist_songs"):
                self.conn.execute(f"DELETE FROM {table} WHERE user NOT IN ({marks})", (*users,))

    def _store(self, user, started, songs, user_rows, playlists, libraries, whole=()):
        with self.lock, self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO nd_songs (song_id, library, title, artist, mbid, created, synced, album) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        s["id"],
                        lib,
                        s.get("title", ""),
                        s.get("displayArtist") or s.get("artist", ""),
                        s.get("musicBrainzId") or "",
                        when(s.get("created")),
                        started,
                        s.get("album") or "",
                    )
                    for s, lib in songs
                ],
            )
            self.conn.execute("DELETE FROM nd_user_songs WHERE user = ?", (user,))
            self.conn.executemany("INSERT INTO nd_user_songs VALUES (?, ?, ?, ?, ?, ?)", user_rows)
            self.conn.execute("DELETE FROM nd_playlist_songs WHERE user = ?", (user,))
            self.conn.executemany(
                "INSERT INTO nd_playlist_songs VALUES (?, ?, ?, ?, ?)",
                [
                    (user, p["id"], p["name"], sid, when((p.get("played") or {}).get(sid)))
                    for p in playlists
                    for sid in p["songs"]
                ],
            )
            # songs gone from a library just read in full: judged under an old ID, one would
            # look never played
            for library in whole:
                self.conn.execute("DELETE FROM nd_songs WHERE library = ? AND synced < ?", (library, started))
            # and from libraries nobody reads any more (not seen in two rounds)
            self.conn.execute(
                "DELETE FROM nd_songs WHERE synced < ?", (started - 2 * max(self.cfg.lifecycle.signals_every_s, 60),)
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO nd_sync (user, at, songs, playlists, libraries, error) "
                "VALUES (?, ?, ?, ?, ?, NULL)",
                (user, started, len(songs), len(playlists), json.dumps(libraries)),
            )

    def library_counts(self):
        """[(library, songs)] as last read from Navidrome."""
        with self.lock:
            return [tuple(r) for r in self.conn.execute("SELECT library, count(*) FROM nd_songs GROUP BY library")]

    def last_syncs(self):
        with self.lock:
            rows = [dict(r) for r in self.conn.execute("SELECT * FROM nd_sync ORDER BY user")]
        for r in rows:
            r["libraries"] = json.loads(r["libraries"]) if r.get("libraries") else []
        return rows

    def start(self):
        """Read signals now and then every signals_every_s, in the background."""

        def loop():
            while True:
                try:
                    self.sync()
                except Exception:
                    log.exception("signals sync failed")
                self.last_run = time.time()
                if self._stop.wait(max(self.cfg.lifecycle.signals_every_s, 300)):
                    return

        threading.Thread(target=loop, name="signals", daemon=True).start()

    def stop(self):
        self._stop.set()

    # -- the tracks being judged ---------------------------------------------------
    def _judged_libraries(self):
        """(loose library, {judged libraries}) as Navidrome spells them."""
        lc = self.cfg.lifecycle
        with self.lock:
            available = {r[0] for r in self.conn.execute("SELECT DISTINCT library FROM nd_songs")}
        available |= {n for r in self.last_syncs() for n in r["libraries"]}
        loose = resolve(lc.loose_library, available)
        return loose, {resolve(n, available) for n in lc.judge_libraries} - {None}

    def _snapshot(self):
        """What judging needs: the judged libraries' songs, the signals for them and for
        songs in playlists, and the playlists (each entry with when it was last played)."""
        _, judged = self._judged_libraries()
        marks = ", ".join("?" * len(judged)) or "NULL"
        with self.lock:
            songs = [
                dict(r) for r in self.conn.execute(f"SELECT * FROM nd_songs WHERE library IN ({marks})", (*judged,))
            ]
            signals = {}
            rows = self.conn.execute(
                f"SELECT * FROM nd_user_songs WHERE song_id IN (SELECT song_id FROM nd_songs WHERE library IN ({marks}))"
                " OR song_id IN (SELECT song_id FROM nd_playlist_songs)",
                (*judged,),
            )
            for r in rows:
                signals.setdefault(r["song_id"], {})[r["user"]] = dict(r)
            playlists = {}  # (user, playlist_id) -> {"name", "songs", "played": {song: when}}
            for r in self.conn.execute("SELECT * FROM nd_playlist_songs"):
                p = playlists.setdefault(
                    (r["user"], r["playlist_id"]), {"name": r["playlist"], "songs": [], "played": {}}
                )
                p["songs"].append(r["song_id"])
                if r["played"]:
                    p["played"][r["song_id"]] = r["played"]
        return songs, signals, playlists

    def judged(self, songs=None):
        """Every track in the judged libraries: [{id, path (loose only), library, title,
        artist, mbid, navidrome_id, added, matched, ambiguous}]."""
        if songs is None:  # (a caller that has read them already hands them over)
            songs, _, _ = self._snapshot()
        out = []
        loose, judged = self._judged_libraries()
        if loose and loose in judged:
            out += self._loose_tracks([s for s in songs if s["library"] == loose])
        for s in songs:
            if s["library"] in judged and s["library"] != loose:
                out.append(
                    {
                        "id": track_id(s["song_id"]),
                        "path": None,
                        "library": s["library"],
                        "title": s["title"],
                        "artist": s["artist"],
                        "mbid": s["mbid"],
                        "navidrome_id": s["song_id"],
                        "added": s["created"],
                        "matched": True,
                        "ambiguous": False,
                    }
                )
        return out

    def _loose_tracks(self, songs):
        name = songs[0]["library"] if songs else self.cfg.lifecycle.loose_library  # as Navidrome spells it
        by_id = {s["song_id"]: s for s in songs}
        by_mbid, by_name = {}, {}
        for s in songs:
            if s["mbid"]:
                by_mbid.setdefault(s["mbid"].lower(), []).append(s)
            by_name.setdefault((norm(s["title"]), norm(s["artist"])), []).append(s)
        known = self.jobs.song_ids_by_path() if self.jobs else {}
        tracks, taken = self.library.loose_tracks(), set()
        for t in tracks:  # the song ID noted at fetch time first: exact
            sid = known.get(t["path"])
            t["song"] = by_id.get(sid) if sid and sid not in taken else None
            if t["song"]:
                taken.add(sid)
        out = []
        for t in tracks:
            if not t["song"]:
                pool = by_mbid.get(t["mbid"].lower(), []) if t["mbid"] else []
                pool = pool or by_name.get((norm(t["title"]), norm(t["artist"])), [])
                free = [s for s in pool if s["song_id"] not in taken]
                # the only song left (its twins claimed by their fetch-time IDs) is this
                # one's; two copies with the same tags and no such ID can't be told apart
                if len(free) == 1:
                    t["song"] = free[0]
                    taken.add(free[0]["song_id"])
                elif len(free) > 1:
                    t["ambiguous"] = True
                    t["candidates"] = sorted(s["song_id"] for s in free)
            song = t["song"]
            out.append(
                {
                    "id": track_id(t["path"]),
                    "path": t["path"],
                    "library": name,
                    "title": t["title"],
                    "artist": t["artist"],
                    "mbid": t["mbid"],
                    "navidrome_id": song["song_id"] if song else None,
                    "added": song["created"] if song else None,
                    "matched": bool(song),
                    "ambiguous": t.get("ambiguous", False),
                    "candidates": t.get("candidates", []),
                }
            )
        return out

    # -- deciding -----------------------------------------------------------------------
    def decide(self, every=False):
        """Judge every track: each user's verdict and what they add up to. Also keeps
        the per-user block list current. Returns the report; with every=True it also
        lists each track with its status and signals ("tracks")."""
        now = self.now()
        syncs = self.last_syncs()
        if not any(not r.get("error") for r in syncs):
            return {"note": "no signals read from Navidrome yet"}
        songs_now, signals, playlists = self._snapshot()
        order = {u.name: i for i, u in enumerate(self.cfg.users)}  # reports list users as configured
        syncs.sort(key=lambda r: (order.get(r["user"], len(order)), r["user"]))
        good = {r["user"]: set(r["libraries"]) for r in syncs if not r.get("error")}
        seen = set().union(*good.values())
        failed = [r["user"] for r in syncs if r.get("error")]
        active_days = self.cfg.lifecycle.playlist_active_days
        active, member = {}, {}  # (user, playlist) -> bool; (user, song) -> [playlist keys]
        for key, p in playlists.items():
            user = key[0]
            last = max(
                (p["played"].get(s) or signals.get(s, {}).get(user, {}).get("last_played") or 0 for s in p["songs"]),
                default=0,
            )
            active[key] = bool(last) and now - last <= active_days * DAY
            for s in p["songs"]:
                member.setdefault((user, s), []).append(key)
        policies = {u: self.policy(u) for u in good}

        report = {
            "purge": [],
            "upgrade": [],
            "blocked": [],
            "duplicates": [],
            "unjudged": [],
            "kept": 0,
            "undecided": 0,
        }
        report["signals_read"] = max(r["at"] for r in syncs if not r.get("error"))
        if failed:
            report["waiting_for"] = failed  # their signals failed: nothing is purged meanwhile
        lc = self.cfg.lifecycle
        named = {*lc.judge_libraries, *lc.read_libraries, lc.loose_library}
        unclear = sorted(n for n in named if ambiguous(n, seen))
        missing = sorted(n for n in named if resolve(n, seen) is None and n not in unclear)
        if missing:  # a misspelt library name would otherwise just judge nothing
            report["missing_libraries"] = missing
        if unclear:  # "music" and "MUSIC" both exist: spell it exactly
            report["ambiguous_libraries"] = unclear
        blocks, cleared = [], set()  # only the song that caused a block lifts it
        twins = {}  # same-tagged copies, grouped by the songs they could be
        tracks = []  # with every=True: each track, its status and signals
        judged = self.judged(songs_now)
        for t in judged:
            if t["ambiguous"]:
                twins.setdefault(tuple(t["candidates"]), []).append(t)
                tracks.append({**t, "status": "duplicate"})
                continue
            if not t["matched"]:
                report["unjudged"].append({**t, "why": "not in Navidrome (yet)"})
                tracks.append({**t, "status": "unjudged", "why": "not in Navidrome (yet)"})
                continue
            sid = t["navidrome_id"]
            verdicts = {}
            for user, libs in good.items():
                if t["library"] not in libs:
                    continue  # can't see it: no say
                sig = signals.get(sid, {}).get(user, {})
                keys = member.get((user, sid), [])
                view = View(
                    rating=sig.get("rating", 0),
                    starred=bool(sig.get("starred")),
                    plays=sig.get("play_count", 0),
                    last_played=sig.get("last_played"),
                    added=t["added"],
                    playlists=len(keys),
                    active_playlists=sum(active[k] for k in keys),
                )
                v, rule = policies[user].verdict(view, now)
                verdicts[user] = {"verdict": v, "rule": rule}
            decision = combine(self.policy(), {u: v["verdict"] for u, v in verdicts.items()})
            if decision["purge"] and failed:
                decision["purge"] = False  # someone's signals are missing: they might want it
            item = {**t, "verdicts": verdicts, "decision": decision}
            item["playlists"] = sorted(
                {f"{playlists[k]['name']} ({k[0]})" for u in verdicts for k in member.get((u, sid), [])}
            )
            if decision["purge"]:
                report["purge"].append(item)
                status = "purge"
            elif decision["upgrade"]:
                report["upgrade"].append(item)
                status = "upgrade"
            elif decision["keep"]:
                report["kept"] += 1
                status = "kept"
            else:
                report["undecided"] += 1
                status = "undecided"
            if every:
                sig = {
                    u: {
                        "plays": signals.get(sid, {}).get(u, {}).get("play_count", 0),
                        "rating": signals.get(sid, {}).get(u, {}).get("rating", 0),
                        "starred": bool(signals.get(sid, {}).get(u, {}).get("starred")),
                    }
                    for u in verdicts
                }
                tracks.append({**item, "status": status, "signals": sig})
            if decision["blocked_for"]:
                report["blocked"].append(item)
                blocks += [(u, t, verdicts[u]["rule"]) for u in decision["blocked_for"]]
            cleared |= {(u, sid) for u in verdicts if u not in decision["blocked_for"]}
        self._block(blocks, now)
        self._unblock(cleared)
        for songs, copies in twins.items():
            report["duplicates"] += self._duplicates(songs, copies, signals, member, failed)
        if self.gate:
            self._album_view(report, judged)
        if every:
            report["tracks"] = tracks
        return report

    def unblock(self, user, artist, title):
        """Lift one block by hand. True if there was one. A song still rated into a
        block is blocked again at the next judging."""
        with self.lock, self.conn:
            cur = self.conn.execute(
                "DELETE FROM blocks WHERE user = ? AND artist = ? AND title = ?", (user, artist, title)
            )
        return cur.rowcount > 0

    def _album_view(self, report, judged):
        """Each upgrade's album request, and loose copies superseded by an album."""
        by_path = {t["path"]: r for r in self.gate.requests() for t in r["tracks"]}
        for t in report["upgrade"]:
            r = by_path.get(t.get("path"))
            if r:
                t["album"] = {"id": r["id"], "title": f"{r['artist']} - {r['title']}", "state": r["state"]}
            elif t.get("path") and not t.get("mbid"):
                t["album"] = {"state": "unknown", "why": "not identified on MusicBrainz"}
        loose, _ = self._judged_libraries()
        here = {t["path"] for t in judged if t.get("path")}
        with self.lock:
            outside = [dict(r) for r in self.conn.execute("SELECT * FROM nd_songs WHERE library != ?", (loose or "",))]
        report["superseded"] = [t for t in self.gate.superseded(outside) if t["path"] in here]

    @staticmethod
    def _duplicates(songs, copies, signals, member, failed=()):
        """Copies of one song with the same tags. Which file is which Navidrome song
        can't be told, so extra copies are proposed only when none of the songs has
        any plays, rating, star or playlist entry: then it doesn't matter which goes.
        The oldest file stays."""
        used = bool(failed) or any(signals.get(s) for s in songs) or any(sid in songs for _, sid in member)
        used_why = "played, rated or in a playlist: which file is which can't be told"
        if failed:
            used_why = f"{', '.join(failed)}'s signals couldn't be read"

        def age(t):
            try:
                return os.path.getmtime(t["path"])
            except OSError:
                return float("inf")

        keep, *extra = sorted(copies, key=lambda t: (age(t), t["path"]))
        out = [{**keep, "duplicate": "kept", "keep": keep["path"]}]
        for t in extra:
            out.append(
                {
                    **t,
                    "duplicate": "check by hand" if used else "removable",
                    "keep": keep["path"],
                    "why": used_why if used else f"same tags as {os.path.basename(keep['path'])}, which stays",
                }
            )
        return out

    def _block(self, blocks, now):
        rows = []
        for user, t, rule in blocks:
            # the words requests used for this file too ("Song (Single Version)" for a
            # file tagged "Song (Single Edit)"), so the same words are blocked
            words = self.remembered.wordings(t["path"]) if self.remembered and t.get("path") else []
            key = (norm(t["artist"]), norm(t["title"]))
            aliases = json.dumps(sorted({tuple(w) for w in words} - {key}))
            rows.append((user, *key, t.get("mbid") or "", rule, now, t["navidrome_id"], aliases))
        with self.lock, self.conn:
            self.conn.executemany(
                "INSERT INTO blocks VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user, artist, title) "
                "DO UPDATE SET mbid = excluded.mbid, rule = excluded.rule, song_id = excluded.song_id, "
                "aliases = excluded.aliases",
                rows,
            )

    def blocked(self, user, artist=None, title=None, mbid=None):
        """The block that keeps this track from `user`, or None: by MusicBrainz ID, or
        by title and an artist (any one credited name), as tagged or as requested."""
        if not user:
            return None
        want_t = norm(tidy_title(title or ""))
        want_names = {norm(a) for a in split_artists(artist or "")} | {norm(artist or "")}
        # only blocks that could match: this recording, this title, or an alias with it
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM blocks WHERE user = ? AND ((mbid != '' AND lower(mbid) = ?) OR title = ? "
                "OR instr(aliases, ?) > 0)",
                (user, (mbid or "").lower() or "\x00", want_t or "\x00", json.dumps(want_t) if want_t else "\x00"),
            )
            candidates = [dict(r) for r in rows]
        for b in candidates:
            if mbid and b["mbid"] and mbid.lower() == b["mbid"].lower():
                return b
            if not want_t:
                continue
            for a, t in [(b["artist"], b["title"]), *json.loads(b.get("aliases") or "[]")]:
                names = {norm(x) for x in split_artists(a)} | {a}
                if t == want_t and want_names & names:
                    return b
        return None

    def liked_by(self, song_id):
        """The users who starred this song or rated it 4 or 5."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT user FROM nd_user_songs WHERE song_id = ? AND (starred IS NOT NULL OR rating >= 4) ORDER BY user",
                (song_id or "",),
            )
            return [r["user"] for r in rows]

    def _unblock(self, keys):
        """Songs still here that a user no longer blocks (they changed their rating).
        Another copy of the same song being kept doesn't lift a block."""
        with self.lock, self.conn:
            self.conn.executemany("DELETE FROM blocks WHERE user = ? AND song_id = ?", sorted(keys))

    def blocks(self, user=None):
        with self.lock:
            q, args = "SELECT * FROM blocks", ()
            if user:
                q, args = q + " WHERE user = ?", (user,)
            return [dict(r) for r in self.conn.execute(q + " ORDER BY at DESC", args)]

    # -- removing -----------------------------------------------------------------------
    def remove(self, ids):
        """Remove tracks the report proposes purging, by ID: out of the loose store,
        file deleted. Returns {"removed": [...], "refused": {id: why}}."""
        report = self.decide()
        current = {t["id"]: t for t in report.get("purge", [])}
        current |= {t["id"]: {**t, "sup": True} for t in report.get("superseded", [])}
        current |= {t["id"]: {**t, "dup": True} for t in report.get("duplicates", []) if t["duplicate"] == "removable"}
        removed, refused = [], {}
        for i in dict.fromkeys(ids):
            t = current.get(i)
            if not t:
                refused[i] = "not proposed for purging now (run the report again)"
                continue
            if not t["path"]:
                refused[i] = f"only loose tracks can be removed ({t['library']} is reported only)"
                continue
            if t.get("sup"):  # playlists, favourites and ratings move to the album copy first
                stuck = self._repoint(t["old_song"], t["new_song"])
                if stuck:  # deleting it now would lose those entries
                    refused[i] = (
                        f"couldn't move {', '.join(stuck)}'s playlists, favourites or ratings to the album copy (see the log)"
                    )
                    continue
            try:
                self.library.unregister(t["path"])
            except Exception as e:  # noqa: BLE001
                refused[i] = str(e)
                continue
            if self.jobs:
                self.jobs.forget_path(t["path"])
            if t.get("sup"):
                reason = f"superseded by the album {t['album']}"
            elif t.get("dup"):
                reason = f"duplicate of {t['keep']}"
            else:
                reason = "; ".join(f"{u}: {v['rule'] or v['verdict']}" for u, v in t["verdicts"].items())
            with self.lock, self.conn:
                self.conn.execute(
                    "INSERT INTO removed VALUES (?, ?, ?, ?, ?)",
                    (t["path"], t["title"], t["artist"], reason, self.now()),
                )
            removed.append({"id": i, "path": t["path"], "title": t["title"], "artist": t["artist"], "reason": reason})
        if removed:
            try:
                self.navidrome.scan()
            except Exception as e:  # noqa: BLE001 - Navidrome catches up at its next scan
                log.info("Navidrome scan after removal failed: %s", e)
        return {"removed": removed, "refused": refused}

    def _repoint(self, old, new):
        """The album copy takes the loose one's place for every user: in their own
        playlists, and with their favourite and rating (one it already has stays).
        Returns the users this couldn't be done for."""
        stuck = []
        if not old:
            return stuck
        for name, nav in self.users():
            try:
                starred, rating = nav.marks(old)
                if starred or rating:
                    has_star, has_rating = nav.marks(new)
                    nav.mark(new, starred and not has_star, 0 if has_rating else rating)
                me = name or nav.username()
                for p in nav.playlists():
                    if old not in p["songs"] or (p.get("owner") and p["owner"] != me) or p.get("readonly"):
                        continue
                    songs = [new if s == old else s for s in p["songs"]]
                    songs = [s for i, s in enumerate(songs) if s != new or songs.index(new) == i]  # once
                    nav.replace_playlist(p["id"], songs)
                    log.info("playlist %s (%s): %s now points at the album copy", p["name"], me, old)
            except Exception as e:  # noqa: BLE001 - the loose copy stays, and it's proposed again
                log.warning("moving %s's playlists, favourites and ratings failed: %s", name or "the owner", e)
                stuck.append(name or "the owner")
        return stuck

    def removed(self, limit=200):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM removed ORDER BY at DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]
