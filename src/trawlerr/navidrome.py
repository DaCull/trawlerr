"""Navidrome (Subsonic API): trigger a scan, find a song's ID, and read one user's
songs (with their plays, rating and star), libraries and playlists."""

import time

from .util import http_json, norm, split_artists, with_query


class Navidrome:
    def __init__(self, cfg):
        self.base = cfg.url.rstrip("/") + "/rest"
        self.key = cfg.api_key
        self.scan_wait_s = cfg.scan_wait_s

    def as_user(self, api_key):
        """The same server, as the user this API key belongs to."""
        other = Navidrome.__new__(Navidrome)
        other.base, other.key, other.scan_wait_s = self.base, api_key, self.scan_wait_s
        return other

    def _call(self, method, _timeout=60, _retries=2, **params):
        url = with_query(f"{self.base}/{method}", apiKey=self.key, v="1.16.1", c="trawlerr", f="json", **params)
        data = (http_json("GET", url, timeout=_timeout, retries=_retries) or {}).get("subsonic-response", {})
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

    def search(self, words, count=50):
        """Songs that fit these words, as Navidrome has them."""
        data = self._call("search3", query=words, songCount=count, artistCount=0, albumCount=0)
        return data.get("searchResult3", {}).get("song", []) or []

    def release_types(self, album_id):
        """What an album is: ["Album", "Live"], say."""
        if not album_id:
            return []
        return self._call("getAlbum", id=album_id).get("album", {}).get("releaseTypes") or []

    # -- one user's view ----------------------------------------------------------
    def username(self):
        return self._call("tokenInfo").get("tokenInfo", {}).get("username", "")

    def libraries(self):
        """[{id, name}] of the libraries this user can see."""
        folders = self._call("getMusicFolders").get("musicFolders", {}).get("musicFolder", []) or []
        return [{"id": f["id"], "name": f.get("name", "")} for f in folders]

    def songs(self, library_id, page=500):
        """Every song in one library, with this user's playCount, played, userRating
        and starred (an empty search returns everything, as sync clients use it)."""
        offset = 0
        while True:
            data = self._call(
                "search3",
                query='""',
                songCount=page,
                songOffset=offset,
                artistCount=0,
                albumCount=0,
                musicFolderId=library_id,
            )
            batch = data.get("searchResult3", {}).get("song", []) or []
            yield from batch
            if len(batch) < page:
                return
            offset += page

    def playlists(self):
        """[{id, name, songs: [song id]}] of the playlists this user can see."""
        out = []
        for p in self._call("getPlaylists").get("playlists", {}).get("playlist", []) or []:
            entries = self._call("getPlaylist", id=p["id"]).get("playlist", {}).get("entry", []) or []
            out.append(
                {
                    "id": p["id"],
                    "name": p.get("name", ""),
                    "owner": p.get("owner", ""),
                    "readonly": bool(p.get("readonly")),  # a smart playlist: its rules fill it
                    "songs": [e["id"] for e in entries],
                    # this user's last play of each entry: is the playlist active?
                    "played": {e["id"]: e["played"] for e in entries if e.get("played")},
                }
            )
        return out

    def marks(self, song_id):
        """This user's favourite and rating for one song: (starred, 0 to 5)."""
        song = self._call("getSong", id=song_id).get("song", {})
        return bool(song.get("starred")), int(song.get("userRating") or 0)

    def mark(self, song_id, starred=False, rating=0):
        """Add a favourite and/or a rating."""
        if starred:
            self._call("star", id=song_id)
        if rating:
            self._call("setRating", id=song_id, rating=rating)

    def replace_playlist(self, playlist_id, song_ids):
        """Set a playlist's songs, in order (only its owner may)."""
        self._call("createPlaylist", playlistId=playlist_id, songId=list(song_ids))
