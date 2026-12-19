"""Jobs: requested tracks, worked through by a small thread pool, kept in SQLite.

Unfinished tracks are picked up again after a restart. A track asked for with
review stops at awaiting_review until the requester decides (or an hour passes)."""

import json
import logging
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .acquire import REVIEW_WINDOW_S

log = logging.getLogger("trawlerr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, created REAL NOT NULL, client TEXT
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
    position INTEGER NOT NULL, request TEXT NOT NULL,
    state TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '',
    result TEXT, updated REAL NOT NULL, ctx TEXT
);
CREATE INDEX IF NOT EXISTS items_job ON items(job_id);
CREATE INDEX IF NOT EXISTS items_state ON items(state, updated);
"""
FINAL = ("in_library", "fetched", "not_found", "failed", "expired", "cancelled")
WAITING = "awaiting_review"
MAX_TRACKS_PER_JOB = 500
ACTIONS = ("accept", "pick", "another", "retry", "cancel", "reject")
REQUEST_KEYS = ("artist", "title", "album", "mbid", "isrc", "length")


class Conflict(Exception):
    """The decision doesn't fit the track's state (409)."""


class Jobs:
    def __init__(self, db_path, acquirer, workers=3, now=time.time):
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
            if "ctx" not in cols:  # a database from 0.1
                self.conn.execute("ALTER TABLE items ADD COLUMN ctx TEXT")
                self.conn.commit()
        self.acquirer = acquirer
        self.now = now
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="acquire")

    def _exec(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # -- writing -------------------------------------------------------------
    def submit(self, tracks, client=None, review=False):
        if not tracks:
            raise ValueError("no tracks given")
        if len(tracks) > MAX_TRACKS_PER_JOB:
            raise ValueError(f"at most {MAX_TRACKS_PER_JOB} tracks per job")
        for t in tracks:
            if not (t.get("mbid") or t.get("isrc") or (t.get("artist") and t.get("title"))):
                raise ValueError("each track needs an mbid, an isrc, or an artist and a title")
        job_id = uuid.uuid4().hex[:12]
        now = self.now()
        self._exec("INSERT INTO jobs (id, created, client) VALUES (?, ?, ?)", (job_id, now, client))
        ids = []
        for pos, t in enumerate(tracks):
            req = {k: t.get(k) for k in REQUEST_KEYS if t.get(k) is not None}
            ctx = {"review": bool(t.get("review", review))}
            cur = self._exec(
                "INSERT INTO items (job_id, position, request, state, updated, ctx) VALUES (?, ?, ?, 'queued', ?, ?)",
                (job_id, pos, json.dumps(req), now, json.dumps(ctx)),
            )
            ids.append(cur.lastrowid)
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
        (row,) = self._query("SELECT request, ctx FROM items WHERE id = ?", (item_id,))
        req, ctx = json.loads(row["request"]), json.loads(row["ctx"] or "{}")

        def progress(msg):
            self._exec("UPDATE items SET progress = ?, updated = ? WHERE id = ?", (msg, self.now(), item_id))

        self._exec("UPDATE items SET state = 'working', updated = ? WHERE id = ?", (self.now(), item_id))
        try:
            result = self.acquirer.acquire(req, progress, ctx)
            state, payload = result.state, result.as_dict()
            proposal = payload.pop("proposal", None)
            if state == WAITING:
                ctx["proposal"] = proposal
        except Exception as e:
            log.exception("track %s failed", item_id)
            state, payload = "failed", {"state": "failed", "reason": f"{type(e).__name__}: {e}"}
        self._exec(
            "UPDATE items SET state = ?, result = ?, ctx = ?, progress = '', updated = ? WHERE id = ?",
            (state, json.dumps(payload), json.dumps(ctx), self.now(), item_id),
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
        state, ctx = self._state(row), json.loads(row["ctx"] or "{}")
        req = json.loads(row["request"])

        if action in ("accept", "pick", "another", "cancel"):
            if state == "expired":
                self._set_expired(row)
                raise Conflict("the review expired after an hour; start over with retry or a new request")
            if state != WAITING:
                raise Conflict(f"the track is {state}, not awaiting_review")
            if action == "pick":
                n = body.get("candidate")
                count = len((ctx.get("proposal") or {}).get("candidates") or [])
                if not isinstance(n, int) or not 0 <= n < count:
                    raise ValueError(f"candidate must be a number from 0 to {count - 1}")
            if action == "cancel":
                ctx.pop("proposal", None)
                self._update(row, state, "cancelled", ctx, result={"state": "cancelled", "reason": "cancelled"})
                return
            ctx["decision"] = {"action": action, "candidate": body.get("candidate")}
        elif action == "reject":
            if state != "fetched":
                raise Conflict(f"only a fetched track can be rejected; this one is {state}")
            result = json.loads(row["result"] or "{}")
            self.acquirer.reject(result.get("path"), result.get("source") or {}, ctx)
        elif action == "retry":
            if state in ("queued", "working"):
                raise Conflict(f"the track is {state}; wait for it to finish")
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
        self.pool.submit(self._work, row["id"])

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
        ctx = json.loads(row["ctx"] or "{}")
        ctx.pop("proposal", None)
        res = {"state": "expired", "reason": "the review wasn't answered within an hour"}
        try:
            self._update(row, WAITING, "expired", ctx, result=res)
        except Conflict:
            pass

    # -- reading -------------------------------------------------------------
    def _state(self, r):
        """awaiting_review past its hour reads as expired (a final state)."""
        if r["state"] == WAITING:
            proposal = json.loads(r["ctx"] or "{}").get("proposal") or {}
            if self.now() - proposal.get("searched_at", 0) > REVIEW_WINDOW_S:
                return "expired"
        return r["state"]

    def _item(self, r):
        state = self._state(r)
        out = {"n": r["position"], "request": json.loads(r["request"]), "state": state}
        if r["progress"]:
            out["progress"] = r["progress"]
        if r["result"]:
            res = json.loads(r["result"])
            out.update(
                {k: res.get(k) for k in ("reason", "navidrome_id", "recording", "source", "timings") if res.get(k)}
            )
        if state == "expired" and r["state"] == WAITING:
            out["reason"] = "the review wasn't answered within an hour"
        if state == WAITING:
            out["review"] = review_view(json.loads(r["ctx"])["proposal"])
        return out

    def get(self, job_id):
        jobs = self._query("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not jobs:
            return None
        items = self._query("SELECT * FROM items WHERE job_id = ? ORDER BY position", (job_id,))
        tracks = [self._item(r) for r in items]
        done = sum(1 for t in tracks if t["state"] in FINAL)
        waiting = [t["n"] for t in tracks if t["state"] == WAITING]
        return {
            "id": job_id,
            "created": jobs[0]["created"],
            "client": jobs[0]["client"],
            "done": done == len(tracks),
            "needs_review": waiting,
            "settled": done + len(waiting) == len(tracks),  # nothing left for trawlerr to do
            "progress": f"{done}/{len(tracks)}",
            "tracks": tracks,
        }

    def fetched_since(self, since=0.0, limit=500):
        rows = self._query(
            "SELECT * FROM items WHERE state = 'fetched' AND updated >= ? ORDER BY updated LIMIT ?", (since, limit)
        )
        return [{"fetched_at": r["updated"], **self._item(r)} for r in rows]

    def shutdown(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


def review_view(proposal):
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
                "format": {"flac": "FLAC", "v0": "MP3 V0", "320": "MP3 320", "mp3": "MP3"}[c["fmt"]],
                "length": c.get("length"),
                "length_matches": ok,
                "free_slot": c.get("free_slot"),
                "queue": c.get("queue_length"),
                "speed": c.get("upload_speed"),
            }
        )
    return {
        "expires_at": proposal["searched_at"] + REVIEW_WINDOW_S,
        "note": proposal.get("note") or "",
        "candidates": cands,
        "alternatives": proposal.get("alternatives") or [],
    }
