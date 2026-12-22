"""The tracker gate: album upgrades, held for the admin.

Loose tracks the lifecycle policy marks `upgrade` become album requests: the album
worth fetching for the recording (its studio album, per MusicBrainz), one request
per album however many tracks or users want it. Whether a request waits for the
admin is a setting ([gate] hold): "all" (the default: private trackers forbid
sharing an account, so the account holder decides what's downloaded on it, and a
runaway bot can't hurt their ratio), "others" (only requests the admin's own
signals didn't trigger), or "none". Approved requests go to Lidarr within the caps
(per_day, per_week), are followed until the album is imported (or nothing is found
in search_timeout_days), and then the loose copy is superseded: proposed for
removal (the default), removed, or kept ([gate] loose_after_upgrade). Removing it
re-points every user's own playlists to the album copy first.

A live or compilation pick (the only album with that exact recording) is flagged,
offered with the artist's studio album as an alternative when there is one, and
waits for the admin whatever `hold` says ([gate] hold_flagged); approving
"<id>/1" takes the alternative instead.

States: held -> approved -> adding (artist being added) -> searching -> imported;
or rejected, not_found, failed, merged (an alternative another request already
had); "owned" when Lidarr already has the album."""

import hashlib
import json
import logging
import sqlite3
import threading
import time

from .util import bare_title, connect, norm

log = logging.getLogger("trawlerr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS album_requests (
    id TEXT PRIMARY KEY, releasegroup TEXT UNIQUE NOT NULL, title TEXT, artist TEXT, artist_mbid TEXT,
    type TEXT, requested_by TEXT NOT NULL, tracks TEXT NOT NULL, state TEXT NOT NULL, note TEXT,
    created REAL NOT NULL, decided REAL, decided_by TEXT, sent REAL, lidarr_album_id INTEGER,
    imported REAL, flag TEXT, options TEXT, size INTEGER
);
"""
ALBUM_KEYS = ("releasegroup", "title", "artist", "artist_mbid", "type")
DAY = 86400
OPEN = ("held", "approved", "adding", "searching")
APPROVABLE = ("held", "rejected", "not_found", "failed")  # the last two: try again
ADD_WAIT_S = DAY  # an added artist's album should show up in Lidarr within this
ADD_NUDGE_S = 600  # not listed after this: add just the album (the artist's refresh may have failed)


def request_id(releasegroup):
    return hashlib.sha1(releasegroup.encode()).hexdigest()[:8]


def same_album(found, wanted):
    """The same album by name, whatever the edition: "Album (Deluxe Edition)" is "Album"."""
    a, b = bare_title(found or ""), bare_title(wanted or "")
    return bool(a and b) and (a == b or a.startswith(b + " ") or b.startswith(a + " "))


class Gate:
    def __init__(self, cfg, mb, lidarr, db_path, now=time.time):
        self.cfg, self.mb, self.lidarr, self.now = cfg, mb, lidarr, now
        self.lifecycle = None  # set by App
        self._stop = threading.Event()
        self.last_run = None
        self.conn = connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        # held while a request is read, acted on and written back: the timer, a judging
        # round and the admin's click can come at the same moment, and none may undo
        # another's decision or go past a cap
        self.deciding = threading.RLock()
        self.clicks = 0  # decisions waiting for that lock: they go before the next send
        with self.lock:
            self.conn.executescript(SCHEMA)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(album_requests)")}
            for col, kind in (
                ("flag", "TEXT"),
                ("options", "TEXT"),
                ("size", "INTEGER"),
                ("unsure", "INTEGER"),
            ):  # older databases
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE album_requests ADD COLUMN {col} {kind}")

    # -- the queue ------------------------------------------------------------------------
    def requests(self, states=None):
        with self.lock:
            only = f" WHERE state IN ({', '.join('?' * len(states))})" if states else ""
            rows = self.conn.execute(f"SELECT * FROM album_requests{only} ORDER BY created", (*(states or ()),))
            rows = [dict(r) for r in rows]
        return [self._row(r) for r in rows]

    def _row(self, r):
        r["requested_by"], r["tracks"] = json.loads(r["requested_by"]), json.loads(r["tracks"])
        r["options"] = json.loads(r["options"]) if r.get("options") is not None else None
        r["flag"] = r.get("flag") or ""
        return r

    def get(self, rid):
        with self.lock:
            r = self.conn.execute("SELECT * FROM album_requests WHERE id = ?", (rid,)).fetchone()
        return self._row(dict(r)) if r else None

    def _save(self, r):
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO album_requests VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    r["id"],
                    r["releasegroup"],
                    r["title"],
                    r["artist"],
                    r["artist_mbid"],
                    r["type"],
                    json.dumps(r["requested_by"]),
                    json.dumps(r["tracks"]),
                    r["state"],
                    r.get("note"),
                    r["created"],
                    r.get("decided"),
                    r.get("decided_by"),
                    r.get("sent"),
                    r.get("lidarr_album_id"),
                    r.get("imported"),
                    r.get("flag") or "",
                    json.dumps(r["options"]) if r.get("options") is not None else None,
                    r.get("size"),
                    r.get("unsure"),
                ),
            )

    def admin(self):
        """The tracker account holder: [gate] admin, else the first user."""
        if self.cfg.gate.admin:
            return self.cfg.gate.admin
        if self.cfg.users:
            return self.cfg.users[0].name
        syncs = self.lifecycle.last_syncs() if self.lifecycle else []
        return syncs[0]["user"] if syncs else ""

    def _held(self, users, flag=""):
        hold = self.cfg.gate.hold
        if flag and self.cfg.gate.hold_flagged:
            return True
        return hold == "all" or (hold == "others" and self.admin() not in users)

    @staticmethod
    def _options(album):
        return [{k: a.get(k, "") for k in (*ALBUM_KEYS, "why")} for a in album.get("alternatives") or []]

    def consider(self, upgrades):
        """Album requests for the loose tracks the policy says to upgrade. Returns the
        tracks that can't be placed on an album (not identified on MusicBrainz)."""
        unplaced, settled = [], {}
        for r in self.requests():
            if r["state"] != "merged" and r.get("options") is not None:
                settled.update({x["path"]: set(r["requested_by"]) for x in r["tracks"]})
        for t in upgrades:
            if not t.get("path"):
                continue  # only loose tracks are upgraded
            users = sorted(u for u, v in t["verdicts"].items() if v["verdict"] == "upgrade")
            if t["path"] in settled and set(users) <= settled[t["path"]]:
                continue  # in a request already, and nobody new wants it: the usual case
            album = None
            # asking MusicBrainz takes a while, so it's done before taking the lock
            if t["path"] not in settled and t.get("mbid"):
                try:
                    album = self.mb.album_for(t["mbid"])
                except Exception as e:  # noqa: BLE001 - MusicBrainz busy: try again next round
                    log.info("finding the album for %s failed: %s", t["title"], e)
                    continue
            with self.deciding:
                if not self._place(t, users, album):
                    unplaced.append({**t, "why": "not identified on MusicBrainz, so its album isn't known"})
        return unplaced

    def _request_for(self, path):
        """The request a loose track is in already, if any (a decided one first)."""
        # A track already in a request stays with it: after "approve <id>/1" the request
        # holds another album than the track's own pick, and asking for the pick again
        # would overwrite it (the ID comes from the pick), undoing the approval.
        found = None
        for r in sorted(self.requests(), key=lambda r: r["state"] != "held"):  # decided ones win
            if r["state"] != "merged" and path in {x["path"] for x in r["tracks"]}:
                found = r
        return found

    def _place(self, t, users, album):
        """Put a track on its album's request, as the requests stand right now. False if
        its album isn't known."""
        r = self._request_for(t["path"])
        if r and r.get("options") is not None:  # older requests go on below, to get their options
            if self._also_wanted_by(r, users):
                self._save(r)
            return True
        if not album:
            return False
        track = {k: t.get(k) for k in ("path", "mbid", "title", "artist", "navidrome_id")}
        r = next((x for x in self.requests() if x["releasegroup"] == album["releasegroup"]), None)
        if r:
            changed = False
            if r.get("options") is None:  # made before alternatives were offered
                r["flag"], r["options"] = album.get("flag", ""), self._options(album)
                changed = True
            if track["path"] not in {x["path"] for x in r["tracks"]}:
                r["tracks"].append(track)
                changed = True
            if self._also_wanted_by(r, users) or changed:
                self._save(r)
            return True
        r = {
            "id": request_id(album["releasegroup"]),
            **{k: album[k] for k in ALBUM_KEYS},
            "requested_by": users,
            "tracks": [track],
            "state": "held",
            "created": self.now(),
            "flag": album.get("flag", ""),
            "options": self._options(album),
        }
        if self.get(r["id"]):  # that request took an alternative: its ID is taken
            r["id"] = request_id(album["releasegroup"] + t["path"])
        if not self._held(users, r["flag"]):
            r.update(state="approved", decided=self.now(), decided_by="(policy)")
        self._save(r)
        log.info("album request %s: %s - %s (%s)", r["id"], r["artist"], r["title"], r["state"])
        return True

    def _also_wanted_by(self, r, users):
        """More users want this album (that may release it from the hold). True if so."""
        if not set(users) - set(r["requested_by"]):
            return False
        r["requested_by"] = sorted(set(r["requested_by"]) | set(users))
        if r["state"] == "held" and not self._held(r["requested_by"], r["flag"]):
            r.update(state="approved", decided=self.now(), decided_by="(policy)")
        return True

    def decide(self, ids, action, by="admin", note=None):
        """approve or reject requests; "<id>/<n>" approves alternative n instead;
        send_now sends an approved request to Lidarr past the caps (an admin's call:
        the caller checks who may). Returns {"done": [...], "refused": {id: why}}."""
        with self.lock:
            self.clicks += 1
        with self.deciding:
            with self.lock:
                self.clicks -= 1
            out = self._decide(ids, action, by, note)
        if out["done"] and action == "approve":
            self.dispatch()
        return out

    def _decide(self, ids, action, by, note):
        done, refused = [], {}
        for ref in ids:
            rid, _, option = str(ref).partition("/")
            r = self.get(rid)
            if r and option:
                if action != "approve" or r["state"] not in APPROVABLE:
                    refused[ref] = f"this request can't switch album any more (it's {r['state']})"
                    continue
                try:
                    chosen = (r.get("options") or [])[int(option) - 1]
                    assert int(option) >= 1
                except (ValueError, IndexError, AssertionError):
                    refused[ref] = f"no alternative {option}"
                    continue
                done.append(self._switch(r, chosen, by, note))
                continue
            if not r:
                refused[rid] = "no such album request"
            elif action == "approve" and r["state"] in APPROVABLE:
                r.update(state="approved", decided=self.now(), decided_by=by, note=note)
                self._save(r)
                done.append(rid)
            elif action == "send_now" and r["state"] == "approved":
                # past the caps, by the admin's say-so; it still counts toward them
                if not self.lidarr:
                    refused[rid] = "no Lidarr configured"
                    continue
                try:
                    if not self._taken(r):
                        self._send(r)
                except Exception as e:  # noqa: BLE001
                    refused[rid] = f"Lidarr: {e}"
                    continue
                r = self.get(rid) or r
                r.update(decided_by=by, note=f"sent past the caps by {by}")
                self._save(r)
                done.append(rid)
            elif action == "reject" and r["state"] in ("held", "approved"):
                r.update(state="rejected", decided=self.now(), decided_by=by, note=note)
                self._save(r)
                done.append(rid)
            else:
                refused[rid] = f"it's {r['state']}"
        return {"done": done, "refused": refused}

    def _switch(self, r, chosen, by, note):
        """Approve an alternative album instead of the pick; merged into the request
        for that album if there already is one. Returns the approved request's ID."""
        other = next((x for x in self.requests() if x["releasegroup"] == chosen["releasegroup"]), None)
        now = self.now()
        if other and other["id"] != r["id"]:
            other["tracks"] += [t for t in r["tracks"] if t["path"] not in {x["path"] for x in other["tracks"]}]
            other["requested_by"] = sorted(set(other["requested_by"]) | set(r["requested_by"]))
            if other["state"] in (*APPROVABLE, "merged"):
                other.update(state="approved", decided=now, decided_by=by, note=note)
            self._save(other)
            r.update(state="merged", decided=now, decided_by=by, note=f"its alternative is request {other['id']}")
            self._save(r)
            return other["id"]
        was = {**{k: r[k] for k in ALBUM_KEYS}, "why": "the album this recording is on"}
        r.update({k: chosen[k] for k in ALBUM_KEYS})
        r.update(unsure=None, flag="", options=[was], state="approved", decided=now, decided_by=by, note=note)
        self._save(r)
        return r["id"]

    # -- caps and Lidarr ----------------------------------------------------------------
    def usage(self, but=None):
        """Albums sent (or maybe sent: Lidarr's answer never came) and their sizes (as far as Lidarr has told) in the last day and
        week, against the caps: {"day": {...}, "week": {...}}; sizes in bytes."""
        g, now = self.cfg.gate, self.now()
        with self.lock:
            rows = self.conn.execute(
                "SELECT sent, size FROM album_requests WHERE sent > ? AND id != ?", (now - 7 * DAY, but or "")
            ).fetchall()
        sent = [(r["sent"], r["size"] or 0) for r in rows]
        out = {}
        for name, span, count_cap, gb_cap in (
            ("day", DAY, g.per_day, g.size_per_day_gb),
            ("week", 7 * DAY, g.per_week, g.size_per_week_gb),
        ):
            recent = [size for at, size in sent if now - at < span]
            out[name] = {
                "albums": len(recent),
                "unknown_size": sum(1 for size in recent if not size),  # not counted in bytes yet
                "albums_cap": count_cap or None,
                "bytes": sum(recent),
                "bytes_cap": int(gb_cap * 1e9) if gb_cap else None,
            }
        return out

    def risks(self):
        """Settings that leave the tracker account less protected than the defaults:
        shown on the Albums and Gate pages and logged at startup."""
        g, out = self.cfg.gate, []
        if g.hold == "none":
            out.append(
                {"key": "hold", "text": "Approvals are off: album requests go to Lidarr without waiting for the admin."}
            )
        if not g.hold_flagged and g.hold != "all":
            out.append({"key": "hold_flagged", "text": "Live and compilation picks don't wait for the admin."})
        if not g.per_day and not g.per_week:
            out.append({"key": "per_day", "text": "There's no cap on the number of albums."})
        if not g.size_per_day_gb and not g.size_per_week_gb:
            out.append({"key": "size_per_day_gb", "text": "There's no size budget."})
        return out

    def room(self, but=None):
        """How many more albums may go to Lidarr now (None: no cap), leaving request `but`
        out of the count. The size budget
        is counted from what Lidarr has grabbed: once a day's or week's total reaches
        it, nothing more goes until older albums leave the window."""
        left = []
        for u in self.usage(but).values():
            if u["albums_cap"]:
                left.append(u["albums_cap"] - u["albums"])
            if u["bytes_cap"] and u["bytes"] >= u["bytes_cap"]:
                left.append(0)
        return max(0, min(left)) if left else None

    def dispatch(self):
        """Send approved requests to Lidarr, oldest first, within the caps."""
        if not self.lidarr:
            return 0
        sent = 0
        for rid in [r["id"] for r in self.requests(("approved",)) if r.get("unsure")]:
            with self.deciding:
                r = self.get(rid)
                try:  # first of all, whatever room there is: did it get there?
                    sent += bool(r and r["state"] == "approved" and self._taken(r))
                except Exception as e:  # noqa: BLE001 - it keeps counting until Lidarr says
                    log.info("asking Lidarr about album request %s failed: %s", rid, e)
        for rid in [r["id"] for r in self.requests(("approved",))]:
            for _ in range(500):  # someone is deciding: let them first (5 s at most)
                if not self.clicks:
                    break
                time.sleep(0.01)
            with self.deciding:
                r = self.get(rid)  # as it is now: the admin may have rejected it meanwhile
                if not r or r["state"] != "approved":
                    continue
                room = self.room(but=rid if r.get("unsure") else None)  # that one has its place
                if room is not None and room <= 0:
                    self._waiting_for_room()
                    break
                try:
                    self._send(r)
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("sending album request %s to Lidarr failed: %s", rid, e)
                    r = self.get(rid) or r
                    maybe = " (it may have the album, so it counts toward the caps)" if r.get("unsure") else ""
                    self._save({**r, "note": f"Lidarr: {e}{maybe}"})
        return sent

    def _waiting_for_room(self):
        full = []  # only the caps that are reached now
        for span, u in zip(("a day", "a week"), self.usage().values(), strict=True):
            if u["albums_cap"] and u["albums"] >= u["albums_cap"]:
                n = u["albums_cap"]
                full.append(f"{n} album{'' if n == 1 else 's'} {span}")
            if u["bytes_cap"] and u["bytes"] >= u["bytes_cap"]:
                full.append(f"{u['bytes_cap'] / 1e9:g} GB {span}")
        note = f"waiting for room under the caps ({' and '.join(full) or 'caps'})"
        for r in self.requests(("approved",)):
            if r.get("note") != note:
                r["note"] = note
                self._save(r)

    def _taken(self, r):
        """A send whose answer never came: did Lidarr start on the album after all? Then
        it's followed like any other."""
        if not r.get("unsure"):
            return False
        album = self.lidarr.album(r["releasegroup"])
        if not album or not (self.lidarr.complete(album) or self.lidarr.queued_size(album["id"])):
            return False
        r.update(state="searching", lidarr_album_id=album["id"], note=None, unsure=None)
        self._note_size(r, album)
        self._save(r)
        return True

    def _send(self, r):
        """Hand an album to Lidarr. It's written down as sent beforehand, so a lost answer
        (or a stop of trawlerr) halfway can't hide a download from the caps; taken back
        only when Lidarr surely changed nothing."""
        before, changes = {k: r.get(k) for k in ("sent", "unsure")}, self.lidarr.changes
        try:
            self._hand_over(r)
        except Exception:
            if self.lidarr.changes == changes:
                self._save({**r, **before})
            raise

    def _hand_over(self, r):
        album = self.lidarr.album(r["releasegroup"])
        if album and self.lidarr.complete(album):
            r.update(state="owned", note="Lidarr already has every track", lidarr_album_id=album["id"])
            self._save(r)
            return
        r.update(sent=self.now(), unsure=1)
        self._save(r)
        if album:
            self.lidarr.monitor_and_search(album["id"])
            r.update(state="searching", lidarr_album_id=album["id"], note=None)
        elif self.lidarr.artist(r["artist_mbid"]):
            added = self.lidarr.add_album(r["releasegroup"])
            self.lidarr.monitor_and_search(added["id"])
            r.update(state="searching", lidarr_album_id=added["id"], note=None)
        else:
            self.lidarr.add_artist(r["artist_mbid"], r["releasegroup"])
            r.update(state="adding", note="artist added to Lidarr (unmonitored); the album is searched once listed")
        r["unsure"] = None
        self._save(r)

    def poll(self):
        """Follow requests in Lidarr: search once an added artist's album is listed,
        note imports, give up on ones nothing was found for."""
        if not self.lidarr:
            return
        timeout = self.cfg.gate.search_timeout_days * DAY
        for rid in [r["id"] for r in self.requests(("imported", "adding", "searching"))]:
            with self.deciding:
                r = self.get(rid)
                if r and r["state"] in ("imported", "adding", "searching"):
                    self._follow(r, self.now(), timeout)

    def _follow(self, r, now, timeout):
        # imported lately with no size known yet (Lidarr didn't say): keep asking, so the
        # size budget counts it
        if r["state"] == "imported":
            if r.get("size") or not r.get("sent") or now - r["sent"] > 7 * DAY:
                return
            try:
                album = self.lidarr.album(r["releasegroup"])
                if album:
                    self._note_size(r, album)
                    if r.get("size"):
                        self._save(r)
            except Exception as e:  # noqa: BLE001 - next round
                log.info("reading the size of album request %s failed: %s", r["id"], e)
        else:
            try:
                album = self.lidarr.album(r["releasegroup"])
                if album and r["state"] == "searching":
                    self._note_size(r, album)
                if r["state"] == "adding":
                    if not album and now - r["sent"] > ADD_NUDGE_S:
                        album = self._nudge(r)
                    if album:
                        self.lidarr.monitor_and_search(album["id"])
                        r.update(state="searching", lidarr_album_id=album["id"], note=None)
                    elif now - r["sent"] > ADD_WAIT_S:
                        r.update(state="failed", note="Lidarr never listed the album (its metadata profile?)")
                elif album and self.lidarr.complete(album):
                    r.update(state="imported", imported=now, note=None)
                elif now - r["sent"] > timeout:
                    r.update(state="not_found", note=f"nothing found in {self.cfg.gate.search_timeout_days} days")
                self._save(r)
            except Exception as e:  # noqa: BLE001 - Lidarr briefly unreachable: look again later
                log.info("checking album request %s in Lidarr failed: %s", r["id"], e)

    def _note_size(self, r, album):
        """What the album costs on the tracker: the grabbed release's size while it
        downloads, then the size on disk. Kept as the largest seen."""
        size = (album.get("statistics") or {}).get("sizeOnDisk") or 0
        try:
            size = max(size, self.lidarr.queued_size(album["id"]))
        except Exception as e:  # noqa: BLE001 - the size can wait for the next round
            log.info("reading Lidarr's queue for album request %s failed: %s", r["id"], e)
        if size > (r.get("size") or 0):
            r["size"] = size

    def _nudge(self, r):
        """An added artist's album still isn't listed (a big discography's refresh can fail
        or take ages): add just that album; failing that, ask for another refresh."""
        try:
            return self.lidarr.add_album(r["releasegroup"])
        except Exception as e:  # noqa: BLE001
            log.info("adding album %s to Lidarr directly failed (%s); refreshing the artist again", r["id"], e)
            artist = self.lidarr.artist(r["artist_mbid"])
            if artist:
                self.lidarr.refresh_artist(artist["id"])
            r["note"] = f"waiting for Lidarr to list the album ({e})"
            return None

    def start(self):
        """Send approved requests and follow sent ones every poll_minutes (Lidarr takes
        a while to list an added artist's albums), in the background."""

        for risk in self.risks():
            log.warning("tracker gate: %s", risk["text"])

        def loop():
            while not self._stop.wait(max(self.cfg.gate.poll_minutes, 1) * 60):
                try:
                    self.dispatch()
                    self.poll()
                except Exception:
                    log.exception("following album requests failed")
                self.last_run = time.time()

        if self.lidarr:
            threading.Thread(target=loop, name="gate", daemon=True).start()

    def stop(self):
        self._stop.set()

    def run(self, upgrades):
        """One round, after the signals are read: new requests, sends, progress."""
        unplaced = self.consider(upgrades)
        self.dispatch()
        self.poll()
        return unplaced

    # -- the loose copy after an upgrade ----------------------------------------------------
    def superseded(self, songs_outside_loose):
        """Loose copies whose album is now imported and in Navidrome: [{id, path,
        title, artist, album, new_song}]. songs_outside_loose: Navidrome songs of the
        other libraries, [{song_id, title, artist, mbid}]."""
        from .lifecycle import track_id

        if self.cfg.gate.loose_after_upgrade == "keep":
            return []
        by_mbid = {s["mbid"].lower(): s for s in songs_outside_loose if s.get("mbid")}
        by_name = {}  # copies on other albums too: the name alone could be a live version
        for s in songs_outside_loose:
            by_name.setdefault((norm(s["title"]), norm(s["artist"])), []).append(s)
        out = []
        for r in self.requests(("imported", "owned")):
            for t in r["tracks"]:
                new = t.get("mbid") and by_mbid.get(t["mbid"].lower())
                if not new:
                    same = by_name.get((norm(t["title"]), norm(t["artist"])), [])
                    new = next((s for s in same if same_album(s.get("album"), r["title"])), None)
                if new and new["song_id"] != t.get("navidrome_id"):
                    out.append(
                        {
                            "id": track_id(t["path"]),
                            "path": t["path"],
                            "title": t["title"],
                            "artist": t["artist"],
                            "album": f"{r['artist']} - {r['title']}",
                            "old_song": t.get("navidrome_id"),
                            "new_song": new["song_id"],
                        }
                    )
        return out
