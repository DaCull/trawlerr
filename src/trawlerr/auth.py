"""Signing in to the web UI: one admin account, a password kept only as a salted
hash in trawlerr's database (set with `trawlerr set-password`), and sessions held
in an HttpOnly cookie. API keys keep working for programs."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Callable

from .util import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
);
"""
ITERATIONS = 600_000  # an older hash is redone at the next sign-in
COOKIE = "trawlerr_session"
FAILURES_ALLOWED = 5  # wrong passwords per address before a pause
FAILURE_WINDOW_S = 300.0


def _hash_password(password: str, salt: bytes, iterations: int = ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, db_path: str, session_days: int = 30, now: Callable[[], float] = time.time) -> None:
        self.conn = connect(db_path)
        self.lock = threading.RLock()
        self._login_lock = threading.Lock()  # one guess at a time, so none slips past the limit
        self.session_s = max(1, session_days) * 86400.0
        self.now = now
        self.failures: dict[str, list[float]] = {}
        with self.lock:
            self.conn.executescript(SCHEMA)

    def _get(self, key: str) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT value FROM web_settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: str | None) -> None:
        with self.lock, self.conn:
            if value is None:
                self.conn.execute("DELETE FROM web_settings WHERE key = ?", (key,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO web_settings VALUES (?, ?)", (key, value))

    # -- the password -------------------------------------------------------------------
    def has_password(self) -> bool:
        return self._get("password") is not None

    def username(self) -> str:
        return self._get("username") or "admin"

    def set_password(self, username: str, password: str) -> None:
        if len(password) < 8:
            raise ValueError("use at least 8 characters")
        self._set("username", username.strip() or "admin")
        self._store_password(password)
        with self.lock, self.conn:  # a new password signs everyone out
            self.conn.execute("DELETE FROM web_sessions")

    def _store_password(self, password: str) -> None:
        salt = secrets.token_bytes(16)
        self._set("password", f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${_hash_password(password, salt)}")

    def clear_password(self) -> None:
        self._set("password", None)
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM web_sessions")

    def _password_ok(self, password: str) -> bool:
        stored = self._get("password")
        if not stored:
            return False
        _, iterations, salt, digest = stored.split("$")
        return hmac.compare_digest(_hash_password(password, bytes.fromhex(salt), int(iterations)), digest)

    # -- sessions ---------------------------------------------------------------------------
    def blocked(self, address: str) -> bool:
        """Too many wrong passwords from this address lately."""
        now = self.now()
        recent = [t for t in self.failures.get(address, []) if now - t < FAILURE_WINDOW_S]
        self.failures[address] = recent
        return len(recent) >= FAILURES_ALLOWED

    def login(self, username: str, password: str, address: str = "") -> str | None:
        """A new session token, or None for a wrong name or password."""
        with self._login_lock:
            return self._login(username, password, address)

    def _login(self, username: str, password: str, address: str) -> str | None:
        if self.blocked(address):
            return None
        name, password = username.strip().casefold(), password.encode(errors="replace").decode()
        name_ok = hmac.compare_digest(name.encode(errors="replace"), self.username().casefold().encode())
        if not (self._password_ok(password) and name_ok):
            now = self.now()
            if len(self.failures) > 1000:  # many addresses: forget the ones whose window has passed
                self.failures = {a: ts for a, ts in self.failures.items() if ts and now - ts[-1] < FAILURE_WINDOW_S}
            self.failures.setdefault(address, []).append(now)
            return None
        self.failures.pop(address, None)
        if int((self._get("password") or "").split("$")[1]) < ITERATIONS:
            self._store_password(password)
        token = secrets.token_urlsafe(32)
        now = self.now()
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM web_sessions WHERE expires < ?", (now,))
            self.conn.execute(
                "INSERT INTO web_sessions VALUES (?, ?, ?, ?)",
                (_token_hash(token), self.username(), now, now + self.session_s),
            )
        return token

    def check(self, token: str | None) -> str | None:
        """The signed-in username for a session token, or None."""
        if not token:
            return None
        with self.lock:
            row = self.conn.execute(
                "SELECT username, expires FROM web_sessions WHERE token_hash = ?", (_token_hash(token),)
            ).fetchone()
        return row[0] if row and row[1] > self.now() else None

    def logout(self, token: str | None) -> None:
        if token:
            with self.lock, self.conn:
                self.conn.execute("DELETE FROM web_sessions WHERE token_hash = ?", (_token_hash(token),))
