"""Small shared helpers: name normalisation, rate limiting, JSON over HTTP."""

import json
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request


class StoredStateError(ValueError):
    """Something trawlerr saved earlier (a review's proposal, a parked download) that
    this version can't read back: the track is ended, never left hanging."""


def revive(cls, data):
    """A dataclass from what was saved: unknown fields (a newer or older shape) are
    left out; a missing required one is a StoredStateError."""
    import dataclasses

    if not isinstance(data, dict):
        raise StoredStateError(f"{cls.__name__}: not a saved record")
    names = {f.name for f in dataclasses.fields(cls)}
    try:
        return cls(**{k: v for k, v in data.items() if k in names})
    except TypeError as e:
        raise StoredStateError(f"{cls.__name__}: {e}") from None


def connect(path: str) -> sqlite3.Connection:
    """A connection to trawlerr's own database, shared by several threads and parts
    (jobs, lifecycle, gate, cache, auth): WAL lets readers and the one writer go
    side by side, and a writer waits for a lock instead of failing."""
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def norm(text):
    """Lower-case, accent-free, punctuation-free, single-spaced; '&' reads as 'and'."""
    s = unicodedata.normalize("NFKD", text or "").casefold()
    s = "".join(c for c in s if not unicodedata.combining(c)).replace("&", " and ")
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def bare_title(title):
    """A title without bracketed notes such as (Remastered 2011) or [Live]."""
    return norm(re.sub(r"[\(\[\{][^)\]\}]*[\)\]\}]", " ", title or ""))


ARTIST_SPLIT = re.compile(r"\s*(?:&|,|;|•|\band\b|\bfeat\.?|\bft\.?|\bwith\b|\bx\b|\bvs\.?)\s*", re.IGNORECASE)


def split_artists(artist):
    """'A & B feat. C' -> ['A', 'B', 'C'], as written."""
    return [p.strip() for p in ARTIST_SPLIT.split(artist or "") if norm(p)]


def words(text):
    return set(norm(text).split())


class RateLimiter:
    """At most one call per `interval` seconds, shared across threads."""

    def __init__(self, interval):
        self.interval = interval
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            delay = self.interval - (time.monotonic() - self._last)
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


class HttpError(Exception):
    def __init__(self, status, url, body=""):
        url = url.split("?")[0]  # the query can hold a key (Navidrome's), and errors get logged and shown
        super().__init__(f"HTTP {status} for {url}: {body[:200]}")
        self.status, self.url, self.body = status, url, body


class _SameServerRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same server: the key in the header (or the
    query) would go along to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            where = newurl.split("?")[0]
            raise urllib.error.HTTPError(req.full_url, code, f"redirect to {where} refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SameServerRedirects)


def http_json(
    method,
    url,
    *,
    headers=None,
    body=None,
    timeout=60,
    retries=0,
    retry_on=(429, 500, 502, 503, 504),
    backoff=None,
    min_pause=0.0,
):
    """Send a request and decode a JSON answer (None for an empty body).

    Retries the given statuses `retries` times, pausing as the server's Retry-After
    says, else backoff(attempt) seconds (default 5, 10, 15 ... up to 60), never under min_pause."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, method=method, data=data, headers=hdrs)
        try:
            with _opener.open(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace") or str(e.reason)
            if e.code in retry_on and attempt < retries:
                time.sleep(max(min_pause, retry_pause(e.headers.get("Retry-After"), attempt, backoff)))
                continue
            raise HttpError(e.code, url, text) from None


def retry_pause(retry_after, attempt, backoff=None):
    try:
        if retry_after is not None:
            return min(60.0, max(0.0, float(retry_after)))
    except ValueError:
        pass
    return backoff(attempt) if backoff else min(60, 5 * (attempt + 1))


def with_query(url, **params):
    params = {k: v for k, v in params.items() if v is not None}
    # lists become repeated parameters (songId=a&songId=b), as the Subsonic API wants
    return url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True) if params else url
