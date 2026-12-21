"""Named API keys: one per client (a bot, an app), each with a scope and optionally
the users it may act for. Kept hashed in trawlerr's database and shown once, when
made; revoked one by one. The two keys in the config ([server] api_key and
fetch_api_key) keep working beside them."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from .util import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, scope TEXT NOT NULL, users TEXT,
    hash TEXT UNIQUE NOT NULL, created REAL NOT NULL, last_used REAL, revoked REAL
);
"""
SCOPES = ("fetch", "admin")
PREFIX = "trw_"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
USED_EVERY_S = 60.0  # last_used is written at most this often per key


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Keys:
    def __init__(self, db_path: str, now: Callable[[], float] = time.time) -> None:
        self.conn = connect(db_path)
        self.lock = threading.RLock()
        self.now = now
        with self.lock, self.conn:
            self.conn.executescript(SCHEMA)

    def create(self, name: str, scope: str = "fetch", users: list[str] | None = None) -> tuple[dict[str, Any], str]:
        """A new key: (its record, the key itself, shown this once)."""
        name = (name or "").strip()
        if not NAME.fullmatch(name):
            raise ValueError("name: 1-40 letters, digits, spaces or . _ - (starting with a letter or digit)")
        if scope not in SCOPES:
            raise ValueError(f"scope must be {' or '.join(SCOPES)}")
        if users is not None and (not isinstance(users, list) or not all(isinstance(u, str) and u for u in users)):
            raise ValueError("users must be a list of user names (or left out for any user)")
        if users and scope == "admin":  # an admin key can do everything; a user list would only look like a limit
            raise ValueError("only fetch keys can be limited to users: an admin key acts for everyone")
        key = PREFIX + secrets.token_urlsafe(30)
        kid = secrets.token_hex(4)
        with self.lock, self.conn:
            if self.conn.execute("SELECT 1 FROM api_keys WHERE name = ?", (name,)).fetchone():
                raise ValueError(f"there's already a key called {name!r} (revoke it first, or pick another name)")
            self.conn.execute(
                "INSERT INTO api_keys (id, name, scope, users, hash, created) VALUES (?, ?, ?, ?, ?, ?)",
                (kid, name, scope, json.dumps(sorted(set(users))) if users else None, _hash(key), self.now()),
            )
        return self.get(kid) or {}, key

    def _row(self, r: tuple[Any, ...]) -> dict[str, Any]:
        kid, name, scope, users, _h, created, last_used, revoked = r
        return {
            "id": kid,
            "name": name,
            "scope": scope,
            "users": json.loads(users) if users else None,
            "created": created,
            "last_used": last_used,
            "revoked": revoked,
        }

    def get(self, kid: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.conn.execute("SELECT * FROM api_keys WHERE id = ?", (kid,)).fetchone()
        return self._row(r) if r else None

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM api_keys ORDER BY revoked IS NOT NULL, created").fetchall()
        return [self._row(r) for r in rows]

    def revoke(self, kid: str) -> bool:
        with self.lock, self.conn:
            cur = self.conn.execute(
                "UPDATE api_keys SET revoked = ? WHERE id = ? AND revoked IS NULL", (self.now(), kid)
            )
        return cur.rowcount > 0

    def check(self, key: str) -> dict[str, Any] | None:
        """The live key record for a presented key, or None. Notes when it was used."""
        if not key or not key.startswith(PREFIX):
            return None
        with self.lock:
            r = self.conn.execute("SELECT * FROM api_keys WHERE hash = ? AND revoked IS NULL", (_hash(key),)).fetchone()
            if not r:
                return None
            rec = self._row(r)
            now = self.now()
            if not rec["last_used"] or now - rec["last_used"] >= USED_EVERY_S:
                with self.conn:
                    self.conn.execute("UPDATE api_keys SET last_used = ? WHERE id = ?", (now, rec["id"]))
                rec["last_used"] = now
        return rec


def may_act_for(rec: dict[str, Any] | None, user: str | None) -> bool:
    """A key limited to some users must name one of them; others may name anyone."""
    if not rec or not rec.get("users"):
        return True
    return bool(user) and user in rec["users"]
