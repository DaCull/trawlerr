"""Lidarr (API v1): just what album upgrades need. An artist new to Lidarr is added
unmonitored (no new albums, no search), with only the wanted album monitored; then
that album is searched for. Lidarr's own settings (indexers, download client, the
musefs import script) do the rest."""

import socket
import urllib.error

from .util import HttpError, http_json, with_query


def refused(e):
    """Did this error surely mean Lidarr did nothing? It said no, or was never reached.
    A timeout, a dropped connection or a 5xx can come after it did as asked."""
    if isinstance(e, HttpError):
        return e.status < 500
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


class Lidarr:
    def __init__(self, cfg):
        self.base = cfg.url.rstrip("/") + "/api/v1"
        self.headers = {"X-Api-Key": cfg.api_key}
        self.cfg = cfg
        self.changes = 0  # changes Lidarr made, or may have made

    def _get(self, path, _timeout=60, _retries=2, **params):
        return http_json(
            "GET", with_query(self.base + path, **params), headers=self.headers, timeout=_timeout, retries=_retries
        )

    def _send(self, method, path, body):
        """Ask for a change, once: repeated after an unclear answer, a "no, it's there
        already" would hide that the first try worked. The gate tries again later."""
        self.changes += 1
        try:
            return http_json(method, self.base + path, headers=self.headers, body=body)
        except Exception as e:
            if refused(e):
                self.changes -= 1
            raise

    # -- reading ------------------------------------------------------------------------
    def album(self, releasegroup):
        """The album Lidarr has for a MusicBrainz release group, or None."""
        found = self._get("/album", foreignAlbumId=releasegroup) or []
        return found[0] if found else None

    def artist(self, artist_mbid):
        found = self._get("/artist", mbId=artist_mbid) or []
        return found[0] if found else None

    def queued_size(self, album_id):
        """Bytes of the album's download(s) in Lidarr's queue (0 if none)."""
        items = self._get("/queue/details", albumIds=album_id, includeAlbum="false") or []
        return sum(int(i.get("size") or 0) for i in items if i.get("albumId") in (album_id, None))

    @staticmethod
    def complete(album):
        """Every track of the album has a file."""
        st = (album or {}).get("statistics") or {}
        return bool(st.get("trackFileCount")) and st.get("trackFileCount", 0) >= st.get("totalTrackCount", 1)

    def _defaults(self):
        """(root folder path, quality profile ID, metadata profile ID): the configured
        ones (by name or path), else the root folder's defaults."""
        roots = self._get("/rootfolder") or []
        if not roots:
            raise RuntimeError("Lidarr has no root folder")
        root = (
            next((r for r in roots if r.get("path") == self.cfg.root_folder), None)
            if self.cfg.root_folder
            else roots[0]
        )
        if root is None:
            raise RuntimeError(f"Lidarr has no root folder {self.cfg.root_folder}")
        quality, metadata = root.get("defaultQualityProfileId"), root.get("defaultMetadataProfileId")
        if self.cfg.quality_profile:
            quality = self._profile("/qualityprofile", self.cfg.quality_profile)
        if self.cfg.metadata_profile:
            metadata = self._profile("/metadataprofile", self.cfg.metadata_profile)
        return root["path"], quality, metadata

    def _profile(self, path, name):
        for p in self._get(path) or []:
            if p.get("name", "").casefold() == name.casefold():
                return p["id"]
        raise RuntimeError(f"Lidarr has no profile called {name!r} ({path})")

    # -- acting -------------------------------------------------------------------------
    def add_artist(self, artist_mbid, releasegroup):
        """Add an artist unmonitored, with just this album monitored and no search."""
        found = self._get("/artist/lookup", term=f"lidarr:{artist_mbid}") or []
        if not found:
            raise RuntimeError(f"Lidarr can't find the artist {artist_mbid}")
        root, quality, metadata = self._defaults()
        artist = {
            **found[0],
            "rootFolderPath": root,
            "qualityProfileId": quality,
            "metadataProfileId": metadata,
            "monitored": True,
            "monitorNewItems": "none",
            "addOptions": {"monitor": "none", "albumsToMonitor": [releasegroup], "searchForMissingAlbums": False},
        }
        added = self._send("POST", "/artist", artist) or {}
        if added.get("id"):  # list its albums now rather than whenever Lidarr gets to it
            self.refresh_artist(added["id"])
        return added

    def refresh_artist(self, artist_id):
        self._send("POST", "/command", {"name": "RefreshArtist", "artistId": artist_id})

    def add_album(self, releasegroup):
        """Add one album to an artist Lidarr has but doesn't list it for (its metadata
        profile left it out), monitored, without searching."""
        found = self._get("/album/lookup", term=f"lidarr:{releasegroup}") or []
        if not found:
            raise RuntimeError(f"Lidarr can't find the album {releasegroup}")
        album = {**found[0], "monitored": True, "addOptions": {"searchForNewAlbum": False}}
        return self._send("POST", "/album", album)

    def monitor_and_search(self, album_id):
        self._send("PUT", "/album/monitor", {"albumIds": [album_id], "monitored": True})
        self._send("POST", "/command", {"name": "AlbumSearch", "albumIds": [album_id]})
