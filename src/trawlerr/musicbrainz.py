"""MusicBrainz: identify a recording, and the album it first appeared on."""

import difflib
import json
import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

from . import __version__
from .util import HttpError, RateLimiter, bare_title, connect, http_json, norm, split_artists

log = logging.getLogger("trawlerr")

LOOKUP_INC = "artist-credits+releases+release-groups"
VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"  # MusicBrainz's special artist
ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
TYPE_RANK = {"Album": 0, "EP": 1, "Single": 2}


@dataclass
class Recording:
    mbid: str | None
    title: str
    artist: str  # the full credit, e.g. "Ada Lark & Ben Finch"
    artist_mbids: list = field(default_factory=list)
    length_s: float | None = None
    album: str | None = None
    album_mbid: str | None = None  # the release
    releasegroup_mbid: str | None = None
    albumartist: str | None = None
    date: str | None = None
    # each credited artist's name, whole ("Quill & Vellum" is one name), as credited and as listed
    artist_names: list = field(default_factory=list)
    # every release this recording is on, so a studio album called "Live ..." isn't taken for a concert
    album_titles: list = field(default_factory=list)
    disambiguation: str = ""  # MusicBrainz's note, e.g. "live, 1975-12-08: Madison Square Garden"
    identified_by: str = ""  # "mbid", "isrc" or "name": how this recording was found

    @property
    def version(self):
        """'Live', 'Demo', 'Radio Edit' ... when MusicBrainz marks this as another version."""
        return version_label(self.disambiguation)

    @property
    def display_title(self):
        """The title for the loose library: marked "(Live)" etc. when it's another
        version and the title doesn't already say so, so a live copy can't pass for
        the studio one."""
        v = self.version
        if v and not set(norm(v).split()) <= set(norm(self.title).split()):
            return f"{self.title} ({v})"
        return self.title

    def tags(self):
        """(key, value) pairs for the musefs store, in musefs/Picard key names."""
        pairs = [("title", self.display_title), ("artist", self.artist)]
        if self.album:
            pairs.append(("album", self.album))
        if self.albumartist:
            pairs.append(("albumartist", self.albumartist))
        if self.date:
            pairs.append(("date", self.date))
        if self.mbid:
            pairs.append(("musicbrainz_trackid", self.mbid))
        pairs += [("musicbrainz_artistid", a) for a in self.artist_mbids]
        if self.album_mbid:
            pairs.append(("musicbrainz_albumid", self.album_mbid))
        if self.releasegroup_mbid:
            pairs.append(("musicbrainz_releasegroupid", self.releasegroup_mbid))
        return pairs


def credit_phrase(credit):
    return "".join(
        (c.get("name") or c.get("artist", {}).get("name", "")) + (c.get("joinphrase") or "") for c in credit or []
    ).strip()


def credited_names(credit):
    names = []
    for c in credit or []:
        for n in (c.get("name"), (c.get("artist") or {}).get("name")):
            if n and n not in names:
                names.append(n)
    return names


def lucene(s):
    return re.sub(r'[+\-!(){}\[\]^"~*?:\\/&|]', " ", s or "").strip()


VARIANT_WORDS = {
    "live",
    "remix",
    "rmx",
    "instrumental",
    "karaoke",
    "acoustic",
    "demo",
    "cover",
    "rehearsal",
    "reprise",
    "acapella",
    "edit",
    "mix",
    "version",
    "session",
    "sessions",
    "unplugged",
}


# disambiguation words marking a recording other than the original studio one
DISAMBIGUATION_WORDS = {
    "live", "demo", "remix", "edit", "acoustic", "instrumental", "rehearsal", "outtake",
    "alternate", "take", "session", "unplugged", "karaoke", "cover", "mono", "single", "radio",
}  # fmt: skip


VERSION_LABELS = [  # most specific first
    ("radio edit", "Radio Edit"), ("live", "Live"), ("unplugged", "Unplugged"), ("demo", "Demo"),
    ("acoustic", "Acoustic"), ("instrumental", "Instrumental"), ("remix", "Remix"), ("edit", "Edit"),
    ("rehearsal", "Rehearsal"), ("outtake", "Outtake"), ("alternate", "Alternate Take"),
]  # fmt: skip


def version_label(disambiguation):
    text = f" {norm(disambiguation)} "
    return next((label for word, label in VERSION_LABELS if f" {word} " in text), None)


def same_title(asked, found):
    """The same recording title: equal, or equal once bracketed notes are dropped,
    as long as the dropped notes don't mark a different version (Live, Remix ...)."""
    if norm(asked) == norm(found):
        return True
    if bare_title(asked) != bare_title(found):
        return False
    extra = set(norm(found).split()) ^ set(norm(asked).split())
    return not (extra & VARIANT_WORDS)


def near_title(asked, found):
    """Nearly the same title, for typos ("Mapel Leaf Rag"): close once bracketed notes
    are dropped, and no word marking a different version on either side."""
    a, f = bare_title(asked), bare_title(found)
    if not a or not f or difflib.SequenceMatcher(None, a, f).ratio() < 0.85:
        return False
    return not ((set(norm(found).split()) ^ set(norm(asked).split())) & VARIANT_WORDS)


def fuzzy_terms(title):
    """Lucene terms allowing a typo or two in each word of 4+ letters."""
    return " ".join(f"{w}~" if len(w) >= 4 else w for w in bare_title(title).split())


def first_album(releases):
    """The release a recording first appeared on, preferring official albums."""

    def key(rel):
        rg = rel.get("release-group") or {}
        secondary = rg.get("secondary-types") or []
        return (
            0 if rel.get("status") in (None, "Official") else 1,
            TYPE_RANK.get(rg.get("primary-type"), 3),
            1 if ("Compilation" in secondary or "Live" in secondary) else 0,
            rel.get("date") or "9999",
        )

    return min(releases, key=key) if releases else None


class Cache:
    """MusicBrainz answers kept for a while (in trawlerr's own database): MusicBrainz
    allows about one request a second, and a plan followed by its apply, or a
    re-import, asks the same things again."""

    SCHEMA = "CREATE TABLE IF NOT EXISTS mb_cache (key TEXT PRIMARY KEY, body TEXT NOT NULL, fetched REAL NOT NULL)"

    def __init__(self, path, ttl_s=30 * 86400, empty_ttl_s=3 * 86400, now=time.time):
        self.conn = connect(path)
        self.lock = threading.Lock()
        self.ttl_s, self.empty_ttl_s, self.now = ttl_s, empty_ttl_s, now
        with self.lock:
            self.conn.execute(self.SCHEMA)
            self.conn.commit()

    def get(self, key):
        with self.lock:
            row = self.conn.execute("SELECT body, fetched FROM mb_cache WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        body = json.loads(row[0])
        empty = isinstance(body, dict) and body.get("recordings") == []
        return body if self.now() - row[1] <= (self.empty_ttl_s if empty else self.ttl_s) else None

    def prune(self):
        """Forget answers past their time (they'd be asked again anyway). Returns how many."""
        with self.lock:
            cur = self.conn.execute("DELETE FROM mb_cache WHERE fetched < ?", (self.now() - self.ttl_s,))
            self.conn.commit()
        return cur.rowcount

    def put(self, key, body):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO mb_cache (key, body, fetched) VALUES (?, ?, ?)",
                (key, json.dumps(body), self.now()),
            )
            self.conn.commit()


class MusicBrainz:
    def __init__(self, cfg, cache=None):
        self.base = cfg.url.rstrip("/")
        contact = cfg.contact or "unknown"
        self.headers = {"User-Agent": f"trawlerr/{__version__} ( {contact} )"}
        self.limit = RateLimiter(cfg.interval_s)
        self.cache = cache
        self.last = None  # how the last request that wasn't cached went

    def _get(self, path, params):
        query = urllib.parse.urlencode(sorted({**params, "fmt": "json"}.items()))
        key = f"{path}?{query}"
        if self.cache and (hit := self.cache.get(key)) is not None:
            return hit
        self.limit.wait()
        # MusicBrainz answers 503 when this IP goes over ~1 request/s. nuLMD shares the IP,
        # so pause at least 2 s to leave room for its calls: 2, 3, 4 ... s, ~27 s in all.
        started = time.monotonic()
        try:
            body = http_json(
                "GET", f"{self.base}{key}", headers=self.headers, retries=6, backoff=lambda n: n + 2, min_pause=2.0
            )
        except Exception as e:
            self.last = {"at": time.time(), "ok": False, "error": str(e)[:200]}
            raise
        self.last = {"at": time.time(), "ok": True, "seconds": round(time.monotonic() - started, 1)}
        if self.cache and body is not None:
            self.cache.put(key, body)
            for rec in (body.get("recordings") or []) if isinstance(body, dict) else []:
                if rec.get("id") and rec.get("releases"):  # so a later lookup by ID costs nothing
                    self.cache.put(self._lookup_key(rec["id"]), rec)
        return body

    @staticmethod
    def _lookup_key(mbid):
        inc = urllib.parse.urlencode(sorted({"inc": LOOKUP_INC, "fmt": "json"}.items()))
        return f"/ws/2/recording/{mbid}?{inc}"

    def _to_recording(self, rec):
        credit = rec.get("artist-credit") or []
        rel = first_album(rec.get("releases") or [])
        rg = (rel or {}).get("release-group") or {}
        albumartist = credit_phrase(rel.get("artist-credit")) if rel and rel.get("artist-credit") else None
        return Recording(
            mbid=rec["id"],
            title=rec.get("title", ""),
            artist=credit_phrase(credit),
            artist_mbids=[c["artist"]["id"] for c in credit if c.get("artist", {}).get("id")],
            length_s=(rec["length"] / 1000.0) if rec.get("length") else None,
            album=(rel or {}).get("title"),
            album_mbid=(rel or {}).get("id"),
            releasegroup_mbid=rg.get("id"),
            albumartist=albumartist or credit_phrase(credit),
            date=(rel or {}).get("date") or rg.get("first-release-date"),
            artist_names=credited_names(credit),
            album_titles=sorted({r.get("title") for r in rec.get("releases") or [] if r.get("title")}),
            disambiguation=rec.get("disambiguation") or "",
        )

    def lookup(self, mbid):
        rec = self._get(f"/ws/2/recording/{mbid}", {"inc": LOOKUP_INC})
        return self._to_recording(rec) if rec else None

    def album_for(self, mbid):
        """The album worth fetching for a recording: the one this exact recording is on,
        preferring the artist's own releases, studio albums, then any other release
        that isn't live or a compilation, then live albums, and compilations only when
        nothing else has the recording. A live or compilation pick is flagged, with the
        artist's studio album the song first appears on as an alternative, if there's
        one. {"releasegroup", "title", "artist", "artist_mbid", "type", "flag",
        "alternatives": [{... "why"}]}, or None."""
        rec = self._get(f"/ws/2/recording/{mbid}", {"inc": LOOKUP_INC})
        best = self._album_of(rec)
        if not best:
            return None
        best.pop("class")
        best["alternatives"] = []
        if best["flag"]:
            studio = self._studio_album(rec, mbid)
            if studio and studio["releasegroup"] != best["releasegroup"]:
                best["alternatives"].append({**studio, "why": "the studio album the song first appears on"})
        return best

    def _studio_album(self, rec, mbid):
        """The artist's studio recording of the same song, and its album."""
        title = re.sub(r"\s*[\(\[\{][^)\]\}]*[\)\]\}]", "", rec.get("title") or "").strip()  # "Song (live)" -> "Song"
        artist = credit_phrase(rec.get("artist-credit"))
        if not (title and artist):
            return None
        try:
            found = self.find(artist, title)
        except Exception as e:  # noqa: BLE001 - an alternative is a nicety
            log.info("finding the studio recording of %s failed: %s", title, e)
            return None
        if not found or not found.mbid or found.mbid == mbid:
            return None
        album = self._album_of(self._get(f"/ws/2/recording/{found.mbid}", {"inc": LOOKUP_INC}))
        if album and album.pop("class") == "studio":
            album.pop("flag", None)
            return album
        return None

    @staticmethod
    def _album_of(rec):
        rels = [r for r in (rec or {}).get("releases") or [] if (r.get("release-group") or {}).get("id")]
        if not rels:
            return None
        own = {c["artist"]["id"] for c in rec.get("artist-credit") or [] if (c.get("artist") or {}).get("id")}

        def ids(r):
            return {c["artist"]["id"] for c in r.get("artist-credit") or [] if (c.get("artist") or {}).get("id")}

        def kind(r):
            rg = r.get("release-group") or {}
            secondary = rg.get("secondary-types") or []
            if "Compilation" in secondary or VARIOUS_ARTISTS in ids(r):
                return "compilation"
            if "Live" in secondary:
                return "live"
            if rg.get("primary-type") in ("Album", "EP") and not secondary:
                return "studio"
            return "other"  # a single, a soundtrack, a remix album ...

        order = {"studio": 0, "other": 1, "live": 2, "compilation": 3}
        official = [r for r in rels if r.get("status") in (None, "Official")] or rels
        best = min(
            official,
            key=lambda r: (
                0 if ids(r) & own else 1,
                order[kind(r)],
                TYPE_RANK.get((r.get("release-group") or {}).get("primary-type"), 3),
                r.get("date") or "9999",
            ),
        )
        credit = best.get("artist-credit") or rec.get("artist-credit") or []
        artist = next((c.get("artist") or {} for c in credit if c.get("artist")), {})
        rg = best["release-group"]
        cls = kind(best)
        return {
            "releasegroup": rg["id"],
            "title": rg.get("title") or best.get("title", ""),
            "artist": credit_phrase(credit) or artist.get("name", ""),
            "artist_mbid": artist.get("id", ""),
            "type": ", ".join([rg.get("primary-type") or "?", *(rg.get("secondary-types") or [])]),
            "flag": cls if cls in ("live", "compilation") else "",
            "class": cls,
        }

    def find(self, artist, title, length_s=None, album=None):
        """Best recording for artist + title, or None if nothing clearly matches.

        Tries the exact title first, then (if that finds nothing) a search that
        tolerates typos, accepting only a nearly identical title by a credited artist."""
        # Popular songs have dozens of live recordings with the same title; MusicBrainz
        # marks them in the disambiguation ("live, 1975-11-19: ..."). Unless a version
        # was asked for, leave those out of the search, and only fall back to them.
        plain = not (set(norm(title).split()) & VARIANT_WORDS)
        found = []
        if album:  # "the one from that album": the surest way to pick among many
            found = self._find(artist, title, length_s, fuzzy=False, album=album)
        if not found:
            found = self._find(artist, title, length_s, fuzzy=False, studio=plain)
        if not found and plain:
            found = self._find(artist, title, length_s, fuzzy=False)
        if not found and fuzzy_terms(title):
            found = self._find(artist, title, length_s, fuzzy=True, studio=plain)
        if not found:
            return None
        rec = found[0]
        if not rec.get("releases"):
            return self.lookup(rec["id"])
        return self._to_recording(rec)

    def _find(self, artist, title, length_s, fuzzy, studio=False, album=None):
        # the whole credit as typed, or any one of its names, in any order
        names = [artist, *[n for n in split_artists(artist) if n != artist]]
        if fuzzy:  # typos in the artist too ("Scot Joplin")
            who = " OR ".join(f"artist:({fuzzy_terms(n)}) OR artistname:({fuzzy_terms(n)})" for n in names if lucene(n))
        else:
            who = " OR ".join(f'artist:"{lucene(n)}" OR artistname:"{lucene(n)}"' for n in names if lucene(n))
        what = f"recording:({fuzzy_terms(title)})" if fuzzy else f'recording:"{lucene(title)}"'
        query = f"{what} AND ({who})"
        if album:
            query += f' AND release:"{lucene(album)}"'
        if studio:
            # Many live recordings carry no note at all (a band's hundreds of official
            # bootlegs), so also leave out recordings on live releases; and look further
            # down the list, since the studio recording is easily outranked.
            query += " AND NOT comment:(" + " OR ".join(sorted(DISAMBIGUATION_WORDS)) + ")"
            query += " AND NOT secondarytype:live"
        data = self._get("/ws/2/recording", {"query": query, "limit": 25 if studio else 10})
        want_a = norm(artist)
        good = []
        for rec in data.get("recordings", []):
            found = rec.get("title")
            if not (near_title(title, found) if fuzzy else same_title(title, found)):
                continue
            credit = rec.get("artist-credit") or []
            names_ = {norm(c.get("name")) for c in credit} | {norm(c.get("artist", {}).get("name")) for c in credit}
            phrase = norm(credit_phrase(credit))
            where = f" {want_a} "
            credited = phrase == want_a or any(n and f" {n} " in where for n in names_) or want_a in phrase
            if not credited and fuzzy:
                credited = any(difflib.SequenceMatcher(None, want_a, n).ratio() >= 0.85 for n in {phrase, *names_} if n)
            if not credited:
                continue
            if length_s and rec.get("length") and abs(rec["length"] / 1000.0 - length_s) > 10:
                continue
            good.append(rec)
        if not good:
            return []
        asked = set(norm(title).split())

        def rank(rec):
            rels = rec.get("releases") or []
            has_album = any(
                (r.get("release-group") or {}).get("primary-type") == "Album" and r.get("status") in (None, "Official")
                for r in rels
            )
            studio_album = any(
                (r.get("release-group") or {}).get("primary-type") == "Album"
                and not (r.get("release-group") or {}).get("secondary-types")
                and r.get("status") in (None, "Official")
                for r in rels
            )
            closeness = difflib.SequenceMatcher(None, bare_title(title), bare_title(rec.get("title"))).ratio()
            live_only = bool(rels) and all(
                "Live" in ((r.get("release-group") or {}).get("secondary-types") or []) for r in rels
            )
            other_version = (
                bool(rec.get("video"))
                or bool(set(norm(rec.get("disambiguation")).split()) & DISAMBIGUATION_WORDS - asked)
                or (live_only and "live" not in asked)
            )
            return (
                -round(closeness, 2),
                other_version,  # a live/demo/edit recording only when nothing else fits
                0 if studio_album else 1,
                0 if has_album else 1,
                -int(rec.get("score", 0)),
                0 if rec.get("length") else 1,
            )

        return sorted(good, key=rank)

    def alternatives(self, artist, title, length_s=None, limit=6, album=None):
        """Recordings that fit, best first, with about a third of the list kept for
        live and other versions: what a requester picks from when trawlerr's choice
        isn't the one they meant. `album` narrows it to that release."""
        if album:
            found = self._find(artist, title, length_s, fuzzy=False, album=album)
            return [self._to_recording(r) for r in found[:limit]]
        studio = self._find(artist, title, length_s, fuzzy=False, studio=True)
        seen = {r["id"] for r in studio}
        other = [r for r in self._find(artist, title, length_s, fuzzy=False) if r["id"] not in seen]
        keep = max(1, limit // 3) if other else 0
        found = studio[: limit - min(keep, len(other))] + other
        if not found and fuzzy_terms(title):
            found = self._find(artist, title, length_s, fuzzy=True)
        return [self._to_recording(r) for r in found[:limit]]

    def by_isrc(self, isrc, length_s=None):
        """The recording an ISRC belongs to (exports from streaming services carry them).
        An ISRC can be attached to more than one recording; the original version with
        the closest length wins."""
        isrc = re.sub(r"[\s-]", "", isrc or "").upper()
        if not ISRC.fullmatch(isrc):
            return None
        try:
            data = self._get(f"/ws/2/isrc/{isrc}", {"inc": "artist-credits+releases+release-groups"})
        except HttpError as e:
            if e.status in (400, 404):
                return None
            raise
        recs = (data or {}).get("recordings") or []
        if not recs:
            return None

        def rank(rec):
            rels = rec.get("releases") or []
            other = bool(rec.get("video")) or bool(set(norm(rec.get("disambiguation")).split()) & DISAMBIGUATION_WORDS)
            off = abs(rec["length"] / 1000.0 - length_s) if length_s and rec.get("length") else 0.0
            return (other, round(off), 0 if rels else 1)

        best = min(recs, key=rank)
        return self._to_recording(best) if best.get("releases") else self.lookup(best["id"])

    def identify(self, artist=None, title=None, mbid=None, length_s=None, album=None, isrc=None):
        rec = None
        if mbid and UUID.fullmatch(mbid):
            rec, how = self.lookup(mbid.lower()), "mbid"
        if rec is None and isrc:
            rec, how = self.by_isrc(isrc, length_s), "isrc"
        if rec is None and artist and title:
            rec, how = self.find(artist, title, length_s, album), "name"
        if rec is not None:
            rec.identified_by = how
        return rec
