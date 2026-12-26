"""Wiring: build the backends from the config and hold them together."""

import logging

from .acquire import Acquirer
from .auth import Auth
from .gate import Gate
from .jobs import Jobs
from .keys import Keys
from .library import make_library
from .lidarr import Lidarr
from .lifecycle import Lifecycle
from .musicbrainz import Cache, MusicBrainz
from .navidrome import Navidrome
from .overrides import Overrides
from .remembered import Remembered
from .slskd import Slskd


class App:
    def __init__(self, cfg, *, mb=None, slskd=None, library=None, navidrome=None, lidarr=None, **acquirer_kw):
        self.cfg = cfg
        self.api_key = cfg.server.api_key
        self.mb = mb or MusicBrainz(cfg.musicbrainz, Cache(cfg.server.database))
        self.slskd = slskd or Slskd(cfg.slskd)
        self.library = library or make_library(cfg.library)
        if library is None:
            self.library.downloads_dir = cfg.slskd.downloads_dir
        self.navidrome = navidrome or Navidrome(cfg.navidrome)
        if hasattr(self.library, "navidrome"):  # the folder library asks it what else there is
            self.library.navidrome = self.navidrome
        self.acquirer = Acquirer(cfg, self.mb, self.slskd, self.library, self.navidrome, **acquirer_kw)
        self.remembered = self.acquirer.remembered = Remembered(cfg.server.database)
        self.jobs = Jobs(
            cfg.server.database,
            self.acquirer,
            cfg.acquire.max_parallel,
            review_window_s=cfg.acquire.review_window_s,
            review_window_max_s=cfg.acquire.review_window_max_s,
            queue_wait_s=cfg.acquire.queue_wait_s,
            queue_wait_max_s=cfg.acquire.queue_wait_max_s,
            remembered=self.remembered,
            **({"now": acquirer_kw["now"]} if "now" in acquirer_kw else {}),
        )
        self.jobs.keep_history_days = cfg.acquire.keep_history_days
        if getattr(self.mb, "cache", None) is not None:
            self.jobs.housekeeping.append(self.mb.cache.prune)
        self.lifecycle = Lifecycle(
            cfg,
            self.navidrome,
            self.library,
            self.jobs,
            cfg.server.database,
            **({"now": acquirer_kw["now"]} if "now" in acquirer_kw else {}),
        )
        self.lifecycle.remembered = self.remembered
        if lidarr is None and cfg.lidarr.url and cfg.lidarr.api_key:
            lidarr = Lidarr(cfg.lidarr)
        self.gate = Gate(
            cfg, self.mb, lidarr, cfg.server.database, **({"now": acquirer_kw["now"]} if "now" in acquirer_kw else {})
        )
        self.gate.lifecycle, self.lifecycle.gate = self.lifecycle, self.gate
        self.auth = Auth(cfg.server.database, cfg.web.session_days)
        self.keys = Keys(cfg.server.database)
        self.overrides = Overrides(cfg.server.database, cfg)
        self.overrides.apply()  # settings changed in the web UI, over the file's
        for problem in self.overrides.problems:
            logging.getLogger(__name__).warning("setting changed in the web UI not used: %s", problem)
        self.acquirer.blocked = self.lifecycle.blocked

    def recordings(self, artist, title, limit=10, album=None):
        """MusicBrainz recordings that fit, best first, live and other versions
        included: for a requester to pick an mbid from."""
        return [
            {
                "mbid": r.mbid,
                "artist": r.artist,
                "title": r.title,
                "disambiguation": r.disambiguation,
                "version": r.version,
                "album": r.album,
                "albums": r.album_titles,
                "date": r.date,
                "length": r.length_s,
            }
            for r in self.mb.alternatives(artist, title, limit=limit, album=album)
        ]

    def check(self, artist=None, title=None, mbid=None, isrc=None, length=None, album=None, user=None):
        """Is this recording already playable, and which recording is it? Downloads
        nothing: what a requester uses to plan before fetching. With a user, also
        whether they've blocked it (then it's left out of their playlists)."""
        out = self._check(artist, title, mbid, isrc, length, album)
        if user:
            rec = out.get("recording") or {}
            b = self.lifecycle.blocked(user, artist, title, mbid) or (
                rec.get("mbid") and self.lifecycle.blocked(user, rec.get("artist"), rec.get("title"), rec["mbid"])
            )
            if b:
                out["blocked"] = True
                out["blocked_reason"] = f"blocked for {user} ({b.get('rule') or 'their rating'})"
        return out

    def _check(self, artist=None, title=None, mbid=None, isrc=None, length=None, album=None):
        from .acquire import info_of
        from .matcher import tidy_title
        from .musicbrainz import Recording

        title = tidy_title(title) if title else title
        if artist and title and not mbid:
            # owned under the name as given? Then MusicBrainz isn't needed (fast re-imports)
            owned = self.acquirer.find_owned(artist, title)
            song = owned and self.acquirer._song_id(Recording(None, title, artist), owned.title, owned.artist)
            if song:  # without a song ID, go on: MusicBrainz's ID can still find it
                return {"in_library": True, "matched_by": owned.how, "navidrome_id": song}
        rec = self.mb.identify(artist, title, mbid, length, album, isrc)
        a, t, m = (rec.artist, rec.display_title, rec.mbid) if rec else (artist, title, None)
        owned = self.library.find(a or "", t or "", m)
        if owned is None and rec and artist and title:
            owned = self.acquirer.find_owned(artist, title)
        out = {"in_library": bool(owned)}
        if rec:
            out["recording"] = info_of(rec)
        if owned:
            out["matched_by"] = owned.how
            out["navidrome_id"] = self.acquirer._song_id(
                rec or Recording(None, title or "", artist or ""), owned.title, owned.artist
            )
        return out

    # -- for the web UI -------------------------------------------------------------
    def settings(self):
        """The settings in effect, as data, with every key left out (only whether it's set)."""
        import dataclasses

        out = {}
        for f in dataclasses.fields(self.cfg):
            section = getattr(self.cfg, f.name)
            if f.name == "users":
                out["users"] = [
                    {"name": u.name, "navidrome_api_key": bool(u.navidrome_api_key), "own_rules": bool(u.rules)}
                    for u in section
                ]
                continue
            values = {}
            for g in dataclasses.fields(section):
                v = getattr(section, g.name)
                if g.name.endswith("api_key"):
                    v = bool(v)  # set or not; never the key
                elif g.name == "rules":
                    continue  # the policy, described below
                values[g.name] = v
            out[f.name] = values
        out["policy"] = self.lifecycle.describe()
        out["admin"] = self.gate.admin()
        return out

    def identify(self, track_id, mbid):
        """Attach a MusicBrainz recording to a loose track nobody could identify (or a
        wrong one): only its recording ID is written. The next judging places it on an
        album. Returns {"track", "recording"}; raises KeyError or ValueError."""
        from .acquire import info_of
        from .lifecycle import track_id as id_of
        from .musicbrainz import UUID

        mbid = (mbid or "").strip().lower() if isinstance(mbid, str) else ""
        if not UUID.fullmatch(mbid):
            raise ValueError("mbid must be a MusicBrainz recording ID")
        track = next((t for t in self.library.loose_tracks() if id_of(t["path"]) == track_id), None)
        if not track:
            raise KeyError("no such loose track")
        rec = self.mb.lookup(mbid)
        if not rec:
            raise ValueError("MusicBrainz doesn't know that recording")
        self.library.set_mbid(track["path"], rec.mbid)
        try:
            self.navidrome.scan()
        except Exception as e:  # noqa: BLE001 - Navidrome picks it up at its next scan anyway
            logging.getLogger(__name__).info("Navidrome scan after identifying failed: %s", e)
        return {"track": {**track, "mbid": rec.mbid, "id": track_id}, "recording": info_of(rec)}
