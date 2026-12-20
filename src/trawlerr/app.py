"""Wiring: build the backends from the config and hold them together."""

from .acquire import Acquirer
from .jobs import Jobs
from .library import make_library
from .lifecycle import Lifecycle
from .musicbrainz import Cache, MusicBrainz
from .navidrome import Navidrome
from .remembered import Remembered
from .slskd import Slskd


class App:
    def __init__(self, cfg, *, mb=None, slskd=None, library=None, navidrome=None, **acquirer_kw):
        self.cfg = cfg
        self.api_key = cfg.server.api_key
        self.mb = mb or MusicBrainz(cfg.musicbrainz, Cache(cfg.server.database))
        self.slskd = slskd or Slskd(cfg.slskd)
        self.library = library or make_library(cfg.library)
        self.navidrome = navidrome or Navidrome(cfg.navidrome)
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
        self.lifecycle = Lifecycle(
            cfg,
            self.navidrome,
            self.library,
            self.jobs,
            cfg.server.database,
            **({"now": acquirer_kw["now"]} if "now" in acquirer_kw else {}),
        )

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

    def check(self, artist=None, title=None, mbid=None, isrc=None, length=None, album=None):
        """Is this recording already playable, and which recording is it? Downloads
        nothing: what a requester uses to plan before fetching."""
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
