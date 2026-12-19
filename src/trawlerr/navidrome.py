"""Navidrome (Subsonic API): trigger a scan, find a song's ID."""

import time

from .util import http_json, norm, split_artists, with_query


class Navidrome:
    def __init__(self, cfg):
        self.base = cfg.url.rstrip("/") + "/rest"
        self.key = cfg.api_key
        self.scan_wait_s = cfg.scan_wait_s

    def _call(self, method, **params):
        url = with_query(f"{self.base}/{method}", apiKey=self.key, v="1.16.1", c="trawlerr", f="json", **params)
        data = (http_json("GET", url, retries=2) or {}).get("subsonic-response", {})
        if data.get("status") != "ok":
            raise RuntimeError(f"Navidrome {method} failed: {data.get('error')}")
        return data

    def scan(self):
        """Start a scan and wait (up to scan_wait_s) for it to finish."""
        self._call("startScan")
        deadline = time.monotonic() + self.scan_wait_s
        time.sleep(2)
        while time.monotonic() < deadline:
            if not self._call("getScanStatus").get("scanStatus", {}).get("scanning"):
                return True
            time.sleep(3)
        return False

    def find_song(self, title, artist, mbid=None):
        """The Navidrome song ID for this recording, or None."""
        data = self._call("search3", query=title, songCount=50, artistCount=0, albumCount=0)
        songs = data.get("searchResult3", {}).get("song", []) or []
        if mbid:
            for s in songs:
                if (s.get("musicBrainzId") or "").lower() == mbid.lower():
                    return s["id"]
        want_t, want_a = norm(title), norm(artist)
        want_names = {norm(a) for a in split_artists(artist)}
        title_hits = [s for s in songs if norm(s.get("title")) == want_t]
        for s in title_hits:
            if want_a in (norm(s.get("artist")), norm(s.get("displayArtist"))):
                return s["id"]
        for s in title_hits:  # "A & B" asked, Navidrome shows "A • B", or the reverse
            names = {norm(a) for f in ("artist", "displayArtist") for a in split_artists(s.get(f))}
            names |= {norm(a.get("name")) for a in s.get("artists") or [] if isinstance(a, dict)}
            if want_names & names:
                return s["id"]
        return None
