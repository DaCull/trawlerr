"""A small client for slskd's HTTP API (v0): search, download, watch transfers."""

import os
import time
import urllib.parse
import uuid

from .library import inside
from .util import HttpError, RateLimiter, http_json

DONE_OK = "Completed, Succeeded"


class Slskd:
    def __init__(self, cfg):
        self.base = cfg.url.rstrip("/") + "/api/v0"
        self.headers = {"X-API-Key": cfg.api_key}
        self.downloads_dir = cfg.downloads_dir
        self.search_timeout_s = cfg.search_timeout_s
        self.limit = RateLimiter(cfg.search_interval_s)

    def _call(self, method, path, body=None, **kw):
        return http_json(method, self.base + path, headers=self.headers, body=body, **kw)

    @staticmethod
    def _user(username):
        return urllib.parse.quote(username, safe="")

    def search(self, text):
        """Run one search to completion and return its responses."""
        self.limit.wait()
        sid = str(uuid.uuid4())
        self._call(
            "POST",
            "/searches",
            {
                "id": sid,
                "searchText": text,
                "searchTimeout": self.search_timeout_s * 1000,
                "responseLimit": 100,
                "fileLimit": 10000,
                "filterResponses": True,
                "minimumResponseFileCount": 1,
            },
        )
        try:
            deadline = time.monotonic() + self.search_timeout_s + 20
            while time.monotonic() < deadline:
                state = self._call("GET", f"/searches/{sid}") or {}
                if state.get("isComplete") or "Completed" in str(state.get("state", "")):
                    break
                time.sleep(1)
            return self._call("GET", f"/searches/{sid}/responses") or []
        finally:
            try:
                self._call("DELETE", f"/searches/{sid}")
            except HttpError:
                pass

    def enqueue(self, username, filename, size):
        self._call("POST", f"/transfers/downloads/{self._user(username)}", [{"filename": filename, "size": size}])

    def transfer(self, username, filename):
        """The transfer record for this file (the latest, if it was asked for before), or None."""
        try:
            data = self._call("GET", f"/transfers/downloads/{self._user(username)}") or {}
        except HttpError as e:
            if e.status == 404:
                return None
            raise
        found = [f for d in data.get("directories", []) for f in d.get("files", []) if f.get("filename") == filename]
        # one still going, else the one asked for last: an older try says nothing about this one
        return max(
            found,
            key=lambda f: (not str(f.get("state", "")).startswith("Completed"), str(f.get("requestedAt") or "")),
            default=None,
        )

    def cancel(self, username, transfer_id):
        try:
            self._call("DELETE", f"/transfers/downloads/{self._user(username)}/{transfer_id}?remove=true")
        except HttpError:
            pass

    def _inside(self, path):
        return inside(path, self.downloads_dir)

    def local_path(self, filename, size=None):
        """Where slskd saved a finished download: <downloads>/<remote folder>/<file>.

        Falls back to looking for the file name (and size) anywhere under the
        downloads folder, newest first, in case slskd placed it differently."""
        # the uploader chose this name: never let it point outside the downloads folder
        parts = [p for p in filename.replace("\\", "/").split("/") if p and p not in (".", "..")]
        base = parts[-1] if parts else ""
        if not base:
            return None
        if len(parts) >= 2:
            guess = os.path.join(self.downloads_dir, parts[-2], base)
            if self._inside(guess) and os.path.isfile(guess) and (size is None or os.path.getsize(guess) == size):
                return guess
        found = []
        for root, _dirs, files in os.walk(self.downloads_dir):
            if base in files:
                p = os.path.join(root, base)
                if self._inside(p) and (size is None or os.path.getsize(p) == size):
                    found.append(p)
        return max(found, key=os.path.getmtime) if found else None
