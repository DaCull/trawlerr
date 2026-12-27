"""Jobs: requested tracks, worked through by a small thread pool, kept in SQLite.

Unfinished tracks are picked up again after a restart. A track asked for with
review stops at awaiting_review until the requester decides, or until its review
window passes (an hour unless the request says otherwise): then, as the request
asked, it expires, trawlerr's pick is accepted, or the track is skipped.

When the only file left is held in its uploader's queue, the track is set aside as
waiting_for_uploader (for the request's queue_wait, 48 hours unless it says), and
checked every minute until the file arrives, fails, or the wait runs out."""

import json
import logging
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .acquire import ON_TIMEOUT, PARKED, QUEUE_WAIT_S, REVIEW_WINDOW_S, Stopping, human_span, in_words
from .util import StoredStateError, connect

log = logging.getLogger("trawlerr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, created REAL NOT NULL, client TEXT, owner TEXT
);
CREATE TABLE IF NOT EXISTS jobs_meta (key TEXT PRIMARY KEY, value TEXT);
-- each fetched file and the Navidrome song it became: looked up on every judging pass
CREATE TABLE IF NOT EXISTS fetched_paths (path TEXT PRIMARY KEY, navidrome_id TEXT, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
    position INTEGER NOT NULL, request TEXT NOT NULL,
    state TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '',
    result TEXT, updated REAL NOT NULL, ctx TEXT
);
CREATE INDEX IF NOT EXISTS items_job ON items(job_id);
CREATE INDEX IF NOT EXISTS items_state ON items(state, updated);
"""
FINAL = ("in_library", "fetched", "not_found", "failed", "expired", "cancelled", "blocked")
WAITING = "awaiting_review"
MAX_TRACKS_PER_JOB = 500
ACTIONS = ("accept", "pick", "another", "retry", "cancel", "reject")
REQUEST_KEYS = ("artist", "title", "album", "mbid", "isrc", "length")
STATE_VERSION = 1  # the shape of saved proposals and parked downloads
SWEEP_S = 60  # how often reviews past their window and downloads set aside are looked at


class Conflict(Exception):
    """The decision doesn't fit the track's state (409)."""


class Jobs:
    def __init__(
        self,
        db_path,
        acquirer,
        workers=3,
        now=time.time,
        *,
        review_window_s=REVIEW_WINDOW_S,
        review_window_max_s=7 * 86400,
        queue_wait_s=QUEUE_WAIT_S,
        queue_wait_max_s=7 * 86400,
        remembered=None,
    ):
        self.conn = connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "ctx" not in cols:  # a database from 0.1
                self.conn.execute("ALTER TABLE items ADD COLUMN ctx TEXT")
            if "owner" not in {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}:  # before 0.14
                self.conn.execute("ALTER TABLE jobs ADD COLUMN owner TEXT")
            # after the columns exist (an older database gets them just above)
            self.conn.execute("CREATE INDEX IF NOT EXISTS items_state_updated ON items (state, updated)")
            self.conn.commit()
        self.acquirer = acquirer
        self.now = now
        self.review_window_s, self.review_window_max_s = review_window_s, review_window_max_s
        self.queue_wait_s, self.queue_wait_max_s = queue_wait_s, queue_wait_max_s
        self.remembered = remembered
        self.last_sweep, self.sweep_every = None, SWEEP_S
        self.keep_history_days, self.housekeeping, self.last_prune = 180, [], 0.0
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="acquire")
        self._stop = threading.Event()
        if not self._meta("filled_fetched_paths"):  # once, from the history kept before 0.15
            self._fill_fetched_paths()
            self._set_meta("filled_fetched_paths", "1")
        if remembered is not None and not self._meta("backfilled_remembered"):
            self._backfill_remembered()
            self._set_meta("backfilled_remembered", "1")  # once is enough: it's for databases before 0.3.5

    def _fill_fetched_paths(self):
        rows = []
        for r in self._query("SELECT result, updated FROM items WHERE state = 'fetched' ORDER BY updated"):
            res = load_ctx(r["result"])
            if res.get("path"):
                rows.append((res["path"], res.get("navidrome_id"), r["updated"]))
        with self.lock, self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO fetched_paths VALUES (?, ?, ?)", rows)  # newest wins

    def _meta(self, key):
        rows = self._query("SELECT value FROM jobs_meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def _set_meta(self, key, value):
        self._exec("INSERT OR REPLACE INTO jobs_meta VALUES (?, ?)", (key, value))

    def _backfill_remembered(self):
        """Tracks fetched before trawlerr remembered request wordings (0.3.5)."""
        for r in self._query("SELECT request, result, updated FROM items WHERE state = 'fetched' ORDER BY updated"):
            req, res = load_ctx(r["request"]), load_ctx(r["result"])
            if req.get("artist") and req.get("title") and res.get("path"):
                self.remembered.remember(req["artist"], req["title"], res["path"], r["updated"])

    def _exec(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # -- writing -------------------------------------------------------------
    def _review_settings(self, src, base):
        """review_window (seconds) and on_timeout from a request or one of its tracks."""
        out = dict(base)
        if src.get("user") is not None:  # whom it's fetched for: their blocks apply
            if not isinstance(src["user"], str) or not src["user"].strip():
                raise ValueError("user must be a name")
            out["user"] = src["user"].strip()
        if src.get("review_window") is not None:
            w = src["review_window"]
            if not isinstance(w, int) or isinstance(w, bool) or w < 60:
                raise ValueError("review_window must be a whole number of seconds, at least 60")
            if w > self.review_window_max_s:
                raise ValueError(
                    f"review_window can be at most {self.review_window_max_s} ({human_span(self.review_window_max_s)})"
                )
            out["review_window"] = w
        if src.get("queue_wait") is not None:
            w = src["queue_wait"]
            if not isinstance(w, int) or isinstance(w, bool) or w < 0:
                raise ValueError(
                    "queue_wait must be a whole number of seconds (0: don't wait beyond a couple of minutes)"
                )
            if w > self.queue_wait_max_s:
                raise ValueError(
                    f"queue_wait can be at most {self.queue_wait_max_s} ({human_span(self.queue_wait_max_s)})"
                )
            out["queue_wait"] = w
        if src.get("on_timeout") is not None:
            if src["on_timeout"] not in ON_TIMEOUT:
                raise ValueError(f"on_timeout must be one of {', '.join(ON_TIMEOUT)}")
            out["on_timeout"] = src["on_timeout"]
        return out

    def _window(self, ctx):
        return ctx.get("review_window") or self.review_window_s

    def submit(self, tracks, client=None, review=False, settings=None, owner=None):
        """settings: the request's own review_window, on_timeout and queue_wait, if any.
        owner: the key that made it ("fetch" for the config's fetch key, "key:<id>" for
        a named one), so a fetch key can be held to answering only its own requests."""
        if not isinstance(tracks, list) or not tracks:
            raise ValueError("no tracks given (tracks is a list)")
        if client is not None and not isinstance(client, str):
            raise ValueError("client must be a name")
        if len(tracks) > MAX_TRACKS_PER_JOB:
            raise ValueError(f"at most {MAX_TRACKS_PER_JOB} tracks per job")
        base = self._review_settings(settings or {}, {})
        per_track = []
        for t in tracks:
            check_words(t)
            if not (t.get("mbid") or t.get("isrc") or (t.get("artist") and t.get("title"))):
                raise ValueError("each track needs an mbid, an isrc, or an artist and a title")
            per_track.append(self._review_settings(t, base))
        job_id = uuid.uuid4().hex[:12]
        now = self.now()
        rows = []
        for pos, t in enumerate(tracks):
            req = {k: t.get(k) for k in REQUEST_KEYS if t.get(k) is not None}
            ctx = {"review": bool(t.get("review", review)), "queue_wait": self.queue_wait_s, **per_track[pos]}
            rows.append((job_id, pos, json.dumps(req), now, json.dumps(ctx)))
        with self.lock, self.conn:  # all of it or nothing: a stop halfway can't leave half a request
            self.conn.execute(
                "INSERT INTO jobs (id, created, client, owner) VALUES (?, ?, ?, ?)", (job_id, now, client, owner)
            )
            ids = [
                self.conn.execute(
                    "INSERT INTO items (job_id, position, request, state, updated, ctx) "
                    "VALUES (?, ?, ?, 'queued', ?, ?)",
                    row,
                ).lastrowid
                for row in rows
            ]
        for item_id in ids:
            self.pool.submit(self._work, item_id)
        return job_id

    def resume(self):
        """Requeue tracks a previous run left unfinished (reviews keep waiting)."""
        rows = self._query("SELECT id FROM items WHERE state IN ('queued', 'working') ORDER BY id")
        for r in rows:
            self._exec("UPDATE items SET state = 'queued', progress = 'resumed after restart' WHERE id = ?", (r["id"],))
            self.pool.submit(self._work, r["id"])
        return len(rows)

    def _work(self, item_id):
        """Run one track. Whatever goes wrong, it ends in a state: never left 'working'
        (a requester waiting for the request to settle would wait forever)."""
        try:
            self._run(item_id)
        except Exception as e:
            log.exception("track %s couldn't be finished", item_id)
            result = json.dumps({"state": "failed", "reason": f"{type(e).__name__}: {e}"})
            for wait in (0, 5, 30):  # the store may be briefly locked
                time.sleep(wait)
                try:
                    self._exec(
                        "UPDATE items SET state = 'failed', result = ?, progress = '', updated = ? WHERE id = ?",
                        (result, self.now(), item_id),
                    )
                    return
                except Exception:  # noqa: BLE001 - try again; a restart requeues it anyway
                    log.warning("marking track %s failed didn't work yet", item_id)

    def _run(self, item_id):
        (row,) = self._query("SELECT request, ctx FROM items WHERE id = ?", (item_id,))
        req, ctx = json.loads(row["request"]), load_ctx(row["ctx"])

        def progress(msg):
            self._exec("UPDATE items SET progress = ?, updated = ? WHERE id = ?", (msg, self.now(), item_id))

        self._exec("UPDATE items SET state = 'working', updated = ? WHERE id = ?", (self.now(), item_id))
        try:
            result = self.acquirer.acquire(req, progress, ctx)
            state, payload = result.state, result.as_dict()
            proposal, parked = payload.pop("proposal", None), payload.pop("parked", None)
            if state == WAITING:
                ctx["proposal"] = proposal
            if state == PARKED:
                ctx["parked"] = parked
            if state in (WAITING, PARKED):
                ctx["v"] = STATE_VERSION  # the shape of what's saved, for later versions
            if state == "fetched" and self.remembered is not None and req.get("artist") and req.get("title"):
                self.remembered.remember(req["artist"], req["title"], payload.get("path"), self.now())
        except Stopping:
            return  # still "working": resume() takes it up at the next start
        except Exception as e:
            log.exception("track %s failed", item_id)
            state, payload = "failed", {"state": "failed", "reason": in_words(e)}
        self._exec(
            "UPDATE items SET state = ?, result = ?, ctx = ?, progress = '', updated = ? WHERE id = ?",
            (state, json.dumps(payload), json.dumps(ctx), self.now(), item_id),
        )
        if state == "fetched" and payload.get("path"):
            self._exec(
                "INSERT OR REPLACE INTO fetched_paths VALUES (?, ?, ?)",
                (payload["path"], payload.get("navidrome_id"), self.now()),
            )

    def decide(self, job_id, position, body):
        """The requester's answer for one track. Raises KeyError (no such track),
        ValueError (a bad answer) or Conflict (doesn't fit the track's state)."""
        action = body.get("action")
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        rows = self._query("SELECT * FROM items WHERE job_id = ? AND position = ?", (job_id, position))
        if not rows:
            raise KeyError("no such track")
        row = rows[0]
        state, ctx = self._state(row), load_ctx(row["ctx"])
        req = load_ctx(row["request"])

        parked = ctx.pop("parked", None) if state == PARKED and action in ("cancel", "retry") else None
        if parked and action == "cancel":  # stop waiting for the uploader
            self._update(row, state, "cancelled", ctx, result={"state": "cancelled", "reason": "cancelled"})
            self._stop_waiting(parked)
            return
        if action in ("accept", "pick", "another", "cancel"):
            if state == "expired":
                self._set_expired(row)
                raise Conflict(
                    f"the review expired after {human_span(self._window(ctx))}; start over with retry or a new request"
                )
            if state != WAITING:
                raise Conflict(f"the track is {state}, not awaiting_review")
            if action == "pick":
                n = body.get("candidate")
                count = len((ctx.get("proposal") or {}).get("candidates") or [])
                if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n < count:
                    raise ValueError(f"candidate must be a number from 0 to {count - 1}")
            if action == "cancel":
                ctx.pop("proposal", None)
                self._update(row, state, "cancelled", ctx, result={"state": "cancelled", "reason": "cancelled"})
                return
            ctx["decision"] = {"action": action, "candidate": body.get("candidate")}
        elif action == "reject":
            if state != "fetched":
                raise Conflict(f"only a fetched track can be rejected; this one is {state}")
            result = load_ctx(row["result"])
            try:
                self.acquirer.reject(result.get("path"), result.get("source") or {}, ctx)
            except RuntimeError as e:  # gone already (cleaned up), or not trawlerr's to delete
                raise Conflict(str(e)) from None
            self.forget_path(result.get("path"))
        elif action == "retry":
            if state in ("queued", "working"):
                raise Conflict(f"the track is {state}; wait for it to finish")
            check_words(body)
            new = {k: body[k] for k in REQUEST_KEYS if body.get(k) is not None}
            if not new:
                raise ValueError("retry needs new wording (artist, title, album) or an mbid")
            req = new if new.get("mbid") else {**{k: v for k, v in req.items() if k not in ("mbid", "isrc")}, **new}
            if not (req.get("mbid") or req.get("isrc") or (req.get("artist") and req.get("title"))):
                raise ValueError("retry needs an mbid, an isrc, or an artist and a title")
            ctx.pop("proposal", None)
            if "review" in body:
                ctx["review"] = bool(body["review"])
        self._update(row, state, "queued", ctx, req=req, progress=f"{action}: queued")
        if parked:  # retried with other words: the old download isn't wanted any more
            self._stop_waiting(parked)
        self.pool.submit(self._work, row["id"])

    def _stop_waiting(self, parked):
        try:
            self.acquirer.cancel_parked(parked)
        except StoredStateError as e:  # nothing readable to cancel
            log.info("not cancelled in slskd: %s", e)

    def forget_path(self, path):
        """A fetched file is gone: its Navidrome song isn't looked up any more."""
        self._exec("DELETE FROM fetched_paths WHERE path = ?", (path,))

    def _update(self, row, expected, state, ctx, req=None, result=None, progress=""):
        with self.lock:
            cur = self.conn.execute(
                "UPDATE items SET state = ?, ctx = ?, request = ?, result = COALESCE(?, result), progress = ?, "
                "updated = ? WHERE id = ? AND state = ?",
                (
                    state,
                    json.dumps(ctx),
                    json.dumps(req) if req is not None else row["request"],
                    json.dumps(result) if result is not None else None,
                    progress,
                    self.now(),
                    row["id"],
                    row["state"],  # unchanged since it was read: no race with a worker
                ),
            )
            self.conn.commit()
        if cur.rowcount != 1:
            raise Conflict("the track changed meanwhile; read it again")

    def _set_expired(self, row):
        ctx = load_ctx(row["ctx"])
        ctx.pop("proposal", None)
        res = {"state": "expired", "reason": f"the review wasn't answered within {human_span(self._window(ctx))}"}
        try:
            self._update(row, WAITING, "expired", ctx, result=res)
        except Conflict:
            pass

    def sweep(self):
        """Act on unanswered reviews past their window, as each request asked:
        expire, accept trawlerr's pick, or skip the track. Returns how many."""
        acted = self._sweep_parked()
        for row in self._query("SELECT * FROM items WHERE state = ?", (WAITING,)):
            ctx = load_ctx(row["ctx"])
            proposal = ctx.get("proposal") or {}
            window = self._window(ctx)
            if not readable(proposal):  # damaged, or another version's: it can only be asked again
                self._set_expired(row)
                acted += 1
                continue
            if self.now() - proposal["searched_at"] <= window:
                continue
            how = ctx.get("on_timeout", "expire")
            try:
                if how == "accept":
                    ctx["decision"] = {"action": "accept", "timeout": True}
                    self._update(row, WAITING, "queued", ctx, progress=f"no answer in {human_span(window)}: accepting")
                    self.pool.submit(self._work, row["id"])
                elif how == "skip":
                    ctx.pop("proposal", None)
                    why = f"no answer within {human_span(window)}; skipped"
                    self._update(row, WAITING, "cancelled", ctx, result={"state": "cancelled", "reason": why})
                else:
                    self._set_expired(row)
                acted += 1
            except Conflict:
                pass  # answered meanwhile
        return acted

    def _sweep_parked(self):
        """Downloads set aside in an uploader's queue: carry on with any that arrived,
        end those that failed or ran out of time. Returns how many moved on."""
        moved = 0
        for row in self._query("SELECT * FROM items WHERE state = ?", (PARKED,)):
            ctx = load_ctx(row["ctx"])
            parked = ctx.get("parked") or {}
            try:
                how, detail = self.acquirer.poll_parked(parked)
            except StoredStateError:
                how, detail = "failed", "saved by another trawlerr version: ask again (retry)"
                ctx["parked"] = {}
            except Exception as e:  # noqa: BLE001 - slskd briefly unreachable: look again later
                log.info("checking a queued download failed: %s", e)
                continue
            try:
                if how == "done":
                    self._update(row, PARKED, "queued", ctx, progress="arrived; registering")
                    self.pool.submit(self._work, row["id"])
                elif how == "failed":
                    ctx.pop("parked", None)
                    try:
                        result = self.acquirer.parked_failed(parked, detail).as_dict()
                    except StoredStateError:
                        result = {"state": "not_found", "reason": detail}
                    result.pop("proposal", None), result.pop("parked", None)
                    self._update(row, PARKED, "not_found", ctx, result=result)
                else:
                    if detail != row["progress"]:
                        self._update(row, PARKED, PARKED, ctx, progress=detail)
                    continue
                moved += 1
            except Conflict:
                pass  # cancelled meanwhile
        return moved

    def start_sweeper(self, every=SWEEP_S):
        self.sweep_every = every

        def loop():
            while not self._stop.wait(every):
                try:
                    self.sweep()
                    if time.time() - self.last_prune > 86400:  # once a day
                        self.last_prune = time.time()
                        self.prune()
                except Exception:
                    log.exception("sweep failed")
                self.last_sweep = time.time()

        threading.Thread(target=loop, name="sweep", daemon=True).start()

    def prune(self):
        """Forget old finished tracks that brought nothing, and requests left empty; run
        the other housekeeping (the MusicBrainz cache). Fetched tracks stay: they are
        the record of what's in the loose library. Returns how many tracks went."""
        gone = 0
        if self.keep_history_days:
            cutoff = self.now() - self.keep_history_days * 86400
            idle = [s for s in FINAL if s != "fetched"]
            with self.lock, self.conn:
                cur = self.conn.execute(
                    f"DELETE FROM items WHERE state IN ({', '.join('?' * len(idle))}) AND updated < ?", (*idle, cutoff)
                )
                gone = cur.rowcount
                self.conn.execute("DELETE FROM jobs WHERE id NOT IN (SELECT DISTINCT job_id FROM items)")
        for job in self.housekeeping:
            try:
                job()
            except Exception:
                log.exception("housekeeping failed")
        if gone:
            log.info("forgot %d old finished tracks", gone)
        return gone

    # -- reading -------------------------------------------------------------
    def _state(self, r):
        """awaiting_review past its window reads as expired (a final state) when the
        request said so; accept and skip are carried out by the sweeper. So does a
        review saved in a shape this version can't read."""
        if r["state"] == WAITING:
            ctx = load_ctx(r["ctx"])
            proposal = ctx.get("proposal") or {}
            if not readable(proposal):
                return "expired"
            past = self.now() - proposal.get("searched_at", 0) > self._window(ctx)
            if past and ctx.get("on_timeout", "expire") == "expire":
                return "expired"
        return r["state"]

    def _item(self, r):
        state = self._state(r)
        out = {"n": r["position"], "request": load_ctx(r["request"]), "state": state}
        if r["progress"]:
            out["progress"] = r["progress"]
        if r["result"]:
            res = load_ctx(r["result"])
            out.update(
                {k: res.get(k) for k in ("reason", "navidrome_id", "recording", "source", "timings") if res.get(k)}
            )
        ctx = load_ctx(r["ctx"])
        if state == "expired" and r["state"] == WAITING:
            if not readable(ctx.get("proposal") or {}):
                out["reason"] = "the review was saved by another trawlerr version: ask again (retry)"
            else:
                out["reason"] = f"the review wasn't answered within {human_span(self._window(ctx))}"
        if state == WAITING:
            out["review"] = review_view(ctx["proposal"], self._window(ctx), ctx.get("on_timeout", "expire"))
        if state == PARKED and ctx.get("parked"):
            out["waiting_until"] = ctx["parked"].get("until")
        return out

    def get(self, job_id):
        jobs = self._query("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not jobs:
            return None
        items = self._query("SELECT * FROM items WHERE job_id = ? ORDER BY position", (job_id,))
        tracks = [self._item(r) for r in items]
        done = sum(1 for t in tracks if t["state"] in FINAL)
        waiting = [t["n"] for t in tracks if t["state"] == WAITING]
        parked = [t["n"] for t in tracks if t["state"] == PARKED]
        return {
            "id": job_id,
            "created": jobs[0]["created"],
            "client": jobs[0]["client"],
            "owner": jobs[0]["owner"],
            "done": done == len(tracks),
            "needs_review": waiting,
            "waiting_for_uploader": parked,
            # nothing for trawlerr to do now: the rest waits on the requester or uploaders
            "settled": done + len(waiting) + len(parked) == len(tracks),
            "progress": f"{done}/{len(tracks)}",
            "tracks": tracks,
        }

    def fetched_since(self, since=0.0, limit=500):
        rows = self._query(
            "SELECT * FROM items WHERE state = 'fetched' AND updated >= ? ORDER BY updated LIMIT ?", (since, limit)
        )
        return [{"fetched_at": r["updated"], **self._item(r)} for r in rows]

    def active(self, limit=500):
        """Tracks not finished yet, oldest first: [{job, client, user, updated, ...}]."""
        rows = self._query(
            "SELECT i.*, j.client FROM items i JOIN jobs j ON j.id = i.job_id "
            f"WHERE i.state NOT IN ({', '.join('?' * len(FINAL))}) ORDER BY i.updated LIMIT ?",
            (*FINAL, limit),
        )
        return [self._listed(r) for r in rows if self._state(r) not in FINAL]

    def history(self, limit=100, before=None):
        """Finished tracks, newest first; `before` (the last one's `cursor`, or a time)
        pages back. The cursor tells apart tracks that finished at the same moment."""
        at, _, item = str(before or "inf").partition(":")
        at, item = float(at), int(item or 0)
        rows = self._query(
            "SELECT i.*, j.client FROM items i JOIN jobs j ON j.id = i.job_id "
            f"WHERE i.state IN ({', '.join('?' * len(FINAL))}) AND (i.updated < ? OR (i.updated = ? AND i.id < ?)) "
            "ORDER BY i.updated DESC, i.id DESC LIMIT ?",
            (*FINAL, at, at, item, limit),
        )
        return [{**self._listed(r), "cursor": f"{r['updated']!r}:{r['id']}"} for r in rows]

    def _listed(self, r):
        ctx = load_ctx(r["ctx"])
        return {
            "job": r["job_id"],
            "client": r["client"],
            "user": ctx.get("user"),
            "updated": r["updated"],
            **self._item(r),
        }

    def song_ids_by_path(self):
        """{file path: Navidrome song ID} for tracks trawlerr fetched (newest wins)."""
        rows = self._query("SELECT path, navidrome_id FROM fetched_paths WHERE navidrome_id IS NOT NULL")
        return {r["path"]: r["navidrome_id"] for r in rows}

    def shutdown(self):
        stopping = getattr(self.acquirer, "stopping", None)
        if stopping is not None:  # whoever waits for slskd to come back stops waiting
            stopping.set()
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)


def check_words(t):
    """A track's wording as it should be: texts, and a length in seconds (ValueError)."""
    if not isinstance(t, dict):
        raise ValueError("each track must be an object")  # noqa: TRY004 - a 400, not a bug
    for k in REQUEST_KEYS:
        v = t.get(k)
        if v is None:
            continue
        if k == "length":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
                raise ValueError("length must be a number of seconds")
        elif not isinstance(v, str) or len(v) > 1000:
            raise ValueError(f"{k} must be a text of at most 1000 characters")


def load_ctx(text):
    """A track's saved JSON object (context, request, result); unreadable (damaged, or
    from who knows where) counts as empty, for showing it."""
    try:
        ctx = json.loads(text or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return ctx if isinstance(ctx, dict) else {}


def readable(proposal):
    """Can this version show (and act on) a saved review proposal?"""
    try:
        review_view(proposal)
        return True
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def review_view(proposal, window=REVIEW_WINDOW_S, on_timeout="expire"):
    """What the requester sees of a proposal."""
    rec = proposal["rec"]
    length = rec.get("length_s")
    cands = []
    for i, c in enumerate(proposal["candidates"]):
        tolerance = proposal.get("tolerance", 3.0)
        ok = None if not length or c.get("length") is None else abs(c["length"] - length) <= tolerance
        cands.append(
            {
                "candidate": i,
                "user": c["username"],
                "file": c["filename"],
                "format": {"flac": "FLAC", "v0": "MP3 V0", "320": "MP3 320", "mp3": "MP3"}.get(
                    c.get("fmt"), c.get("fmt")
                ),
                "length": c.get("length"),
                "length_matches": ok,
                "free_slot": c.get("free_slot"),
                "queue": c.get("queue_length"),
                "speed": c.get("upload_speed"),
            }
        )
    return {
        "expires_at": proposal["searched_at"] + window,
        "on_timeout": on_timeout,
        "note": proposal.get("note") or "",
        "candidates": cands,
        "alternatives": proposal.get("alternatives") or [],
    }
