"""Which file answered a request worded a given way.

A file's own tags often word a track differently from the request that fetched
it ("Song (Single Edit)" for "Song (Single Version)"), so a later request with
the same words wouldn't find it by name. trawlerr remembers the request's words
and the file, and the library check asks here when the name doesn't match."""

import sqlite3
import threading

from .matcher import tidy_title
from .util import norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS fetched_as (
    artist TEXT NOT NULL, title TEXT NOT NULL, path TEXT NOT NULL, created REAL NOT NULL,
    PRIMARY KEY (artist, title, path)
);
"""


def key(artist, title):
    return norm(artist), norm(tidy_title(title or ""))


class Remembered:
    def __init__(self, db_path):
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)

    def remember(self, artist, title, path, now):
        a, t = key(artist, title)
        if not (a and t and path):
            return
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO fetched_as (artist, title, path, created) VALUES (?, ?, ?, ?)",
                (a, t, path, now),
            )
            self.conn.commit()

    def wordings(self, path):
        """[(artist, title)] (normalised) of the requests that fetched this file."""
        with self.lock:
            return [tuple(r) for r in self.conn.execute("SELECT artist, title FROM fetched_as WHERE path = ?", (path,))]

    def lookup(self, artist, title):
        """Files fetched for these words, newest first (some may since be gone)."""
        a, t = key(artist, title)
        if not (a and t):
            return []
        with self.lock:
            rows = self.conn.execute(
                "SELECT path FROM fetched_as WHERE artist = ? AND title = ? ORDER BY created DESC", (a, t)
            ).fetchall()
        return [r[0] for r in rows]
