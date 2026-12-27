"""Choosing a file from Soulseek search results.

A file must be the right track (duration within tolerance, title and artist in
its path, no unrequested live/remix/... variant), in an accepted format, and not
locked. Survivors are ranked by format with only a weak preference for FLAC,
plus how soon the uploader can start: a free slot or short queue and a good
upload speed can outweigh one quality step."""

import math
import re
from collections import Counter
from dataclasses import dataclass

from .util import bare_title, norm, split_artists

CBR_RATES = {128, 160, 192, 224, 256, 320}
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
    "nightcore",
    "slowed",
    "sped",
    "edit",  # radio edit, single edit
    "extended",
    "unplugged",
    "dub",
    "bootleg",
    "rework",
    "refix",
    "flip",
    "mashup",
    "vip",
    "alternate",
    "alternative",
}

# filename words that say nothing about which recording it is
NOISE_WORDS = {
    "remaster", "remastered", "remasters", "mono", "stereo", "bonus", "track", "explicit",
    "clean", "deluxe", "edition", "album", "lp", "cd", "disc", "hd", "hq", "hi", "res", "bit", "khz",
    "flac", "mp3", "web", "original", "digital",
}  # fmt: skip


REMASTER_WORDS = {"remaster", "remastered", "digital", "digitally", "version", "edition", "mono", "stereo"}
VERSION_HINTS = VARIANT_WORDS | {"mix", "version", "edit", "feat", "ft", "featuring", "with", "take", "recorded"}


def tidy_title(title):
    """Streaming services name versions with a dash: 'Song - Someone Remix',
    'Song - Alternative Version', 'Song - 2011 Remaster'. Files use brackets, so
    'Song (Someone Remix)'; a remaster note is dropped (same recording). A dash
    followed by anything else is left alone: it may be part of the title."""
    head, sep, tail = (title or "").rpartition(" - ")
    if not sep or not head.strip():
        return title
    ws = norm(tail).split()
    if any(w in ("remaster", "remastered") for w in ws) and all(w.isdigit() or w in REMASTER_WORDS for w in ws):
        return head.strip()
    if set(ws) & VERSION_HINTS:
        return f"{head.strip()} ({tail.strip()})"
    return title


def title_segment(base):
    """The part of a filename that names the track: the last ' - ' segment, skipping
    trailing segments that are only track numbers, years or words like 'Remastered'.
    '... - Station Clock - The Best Of - 12 - (Only) Embers' -> '(Only) Embers'."""
    parts = [p for p in re.split(r"\s+-\s+|_-_", base.replace("_", " ")) if p.strip()]
    for part in reversed(parts):
        ws = bare_title(part).split()
        if ws and not all(w.isdigit() or w in NOISE_WORDS for w in ws):
            return part
    return base


@dataclass
class Candidate:
    username: str
    filename: str
    size: int
    fmt: str  # "flac" | "v0" | "320" | "mp3"
    length: float | None
    free_slot: bool
    queue_length: int
    upload_speed: int
    score: float = 0.0

    @property
    def label(self):
        return {"flac": "FLAC", "v0": "MP3 V0", "320": "MP3 320", "mp3": "MP3"}[self.fmt]


TIER = {"flac": 4.0, "v0": 3.0, "320": 2.5, "mp3": 1.0}


def file_format(f):
    ext = (f.get("extension") or f.get("filename", "").rsplit(".", 1)[-1]).lower().lstrip(".")
    if ext == "flac":
        return "flac"
    if ext != "mp3":
        return None
    br = f.get("bitRate") or 0
    vbr = f.get("isVariableBitRate")
    if br >= 315 and not vbr:
        return "320"
    if (vbr and br >= 220) or (220 <= br < 315 and br not in CBR_RATES):
        return "v0"
    if br >= 128 or br == 0:
        return "mp3"
    return None


# Some people share silence under the names of songs, with their exact lengths. It packs far
# smaller than music does, so a file needs at least this many bits for each second.
LEAST_BITS = {"flac": 48_000}
LEAST_BITS_LOSSY = 12_000


def hollow(fmt, size, length):
    """Is this file too small to hold music of its length? (Not if either isn't known.)"""
    return bool(size and length) and size * 8 / length < LEAST_BITS.get(fmt, LEAST_BITS_LOSSY)


def artist_names(artist):
    """'A & B feat. C' -> ['a', 'b', 'c'] (normalised)."""
    return [norm(p) for p in split_artists(artist)]


def name_list(artist):
    """The artist names a matching file's path may carry, normalised.

    A list (MusicBrainz's credited names) is used as given: "Quill & Vellum" stays
    one name. Free text is tried whole first, then split, since without MusicBrainz
    there's no telling a duo's name from a collaboration."""
    raw = [norm(a) for a in artist] if isinstance(artist, (list, tuple)) else [norm(artist), *artist_names(artist)]
    out = []
    for n in raw:
        if n and n not in out:
            out.append(n)
    return out


# Words anywhere in a path (folders included) that mark a live or otherwise different
# recording, unless they're part of the artist, title or one of the recording's albums
# (a studio album called "Live Without Fear" is still a studio album).
LIVE_WORDS = {"live", "unplugged", "concert", "bootleg", "soundboard", "sbd", "broadcast"}
OTHER_VERSION_WORDS = {"remixes", "remixed", "demos", "karaoke", "instrumentals", "acoustic", "rehearsals"}
SHOW_DATE = re.compile(r"(?<!\d)(?:19|20)\d\d[-.]\d\d[-.]\d\d(?!\d)")  # bootleg folders: 1975-12-08


def is_live_path(filename, known=()):
    """Does the path mark a live recording? `known`: phrases whose words don't count."""
    words_ = set(norm(filename.replace("\\", "/")).split())
    for phrase in known:
        words_ -= set(norm(phrase).split())
    return bool(words_ & LIVE_WORDS) or bool(SHOW_DATE.search(filename))


def is_match(rec_title, rec_artist, filename, albums=()):
    return not mismatch(rec_title, rec_artist, filename, albums)


def mismatch(rec_title, rec_artist, filename, albums=()):
    """Why a file isn't the recording: "song" (another one), "version" (another version of
    it), or "" if it is."""
    path = " " + norm(filename.replace("\\", "/")) + " "
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = base.rsplit(".", 1)[0]
    want = bare_title(rec_title)
    # the title has to be in the part of the name that names the track, outside brackets:
    # not just in an album name earlier on, or in "Full Main Theme (Undertow)"
    named = " " + bare_title(title_segment(base)) + " "
    if not want or not all(f" {w} " in named for w in want.split()):
        return "song"
    names = name_list(rec_artist)
    if names and not any(f" {n} " in path for n in names):
        return "song"
    asked = set(norm(rec_title).split())
    extra = set(norm(base).split()) - asked
    if extra & VARIANT_WORDS:
        return "version"
    # "... Mix" is someone's remix, except "Original Mix" / "Album Mix" (dance music's
    # name for the original version)
    if "mix" in extra and not extra & {"original", "album"}:
        return "version"
    known = [rec_title, *names, *albums]
    if asked & LIVE_WORDS:  # a live version was asked for: the path has to say so
        return "" if is_live_path(filename, [*names, *albums, bare_title(rec_title)]) else "version"
    wanted = asked & VARIANT_WORDS  # likewise a remix, an alternate take ...
    if wanted and not wanted <= set(path.split()):
        return "version"
    if is_live_path(filename, known):
        return "version"
    words_ = set(path.split())
    for phrase in known:
        words_ -= set(norm(phrase).split())
    return "version" if words_ & OTHER_VERSION_WORDS else ""


def availability(free_slot, queue_length, upload_speed):
    score = 2.0 if free_slot else 0.0
    score -= min(2.0, (queue_length or 0) / 10.0)
    score += min(1.5, math.log10((upload_speed or 0) / 50_000 + 1))
    return score


def candidates(responses, title, artist, length_s, tolerance_s=3.0, limit=8, albums=()):
    """Ranked candidates, at most one (the best) per uploader. When the recording's
    length is known, files whose length can't be checked come after every file
    whose length was confirmed."""
    best_by_user = {}
    for resp in responses or []:
        user = resp.get("username")
        for f in resp.get("files") or []:
            if f.get("isLocked"):
                continue
            fmt = file_format(f)
            if not fmt:
                continue
            length = f.get("length")
            if length_s and length is not None and abs(length - length_s) > tolerance_s:
                continue
            if hollow(fmt, f.get("size"), length):
                continue
            if not is_match(title, artist, f.get("filename", ""), albums):
                continue
            c = Candidate(
                user,
                f["filename"],
                int(f.get("size") or 0),
                fmt,
                length,
                bool(resp.get("hasFreeUploadSlot")),
                int(resp.get("queueLength") or 0),
                int(resp.get("uploadSpeed") or 0),
            )
            c.score = TIER[fmt] + availability(c.free_slot, c.queue_length, c.upload_speed)
            if length_s and length is None:
                c.score -= 1.0  # can't confirm the duration
            if user not in best_by_user or c.score > best_by_user[user].score:
                best_by_user[user] = c
    unconfirmed = bool(length_s)
    return sorted(best_by_user.values(), key=lambda c: (unconfirmed and c.length is None, -c.score))[:limit]


def survey(responses, title, artist, length_s, tolerance_s=3.0, albums=(), rejected=frozenset()):
    """What became of every file in some search results: {"files": all of them, "song": not
    this song, "version", "format", "length", "hollow", "locked", "rejected": the song, but not usable,
    "lengths": {seconds: files} of those with another length}. Each file counts once, for the
    first thing that's wrong with it."""
    out, seen = Counter(), set()
    lengths = Counter()
    for resp in responses or []:
        for f in resp.get("files") or []:
            which = (resp.get("username"), f.get("filename", ""))
            if which in seen:
                continue
            seen.add(which)
            wrong = mismatch(title, artist, which[1], albums)
            length = f.get("length")
            if not wrong and which in rejected:
                wrong = "rejected"
            if not wrong and length_s and length is not None and abs(length - length_s) > tolerance_s:
                wrong = "length"
                lengths[round(length)] += 1
            if not wrong and not file_format(f):
                wrong = "format"
            if not wrong and hollow(file_format(f), f.get("size"), length):
                wrong = "hollow"
            if not wrong and f.get("isLocked"):
                wrong = "locked"
            out[wrong or "fits"] += 1
    return {"files": len(seen), **out, "lengths": dict(lengths.most_common(3))}


def search_text(name, title):
    """A Soulseek query: one artist name plus the bare title, no punctuation.

    "and" is left out: Soulseek matches query words against path words, and a path
    reading "Quill & Vellum" has no word "and" in it."""
    words_ = [w for w in norm(name).split() if w != "and"]
    return " ".join([*words_, bare_title(title)]).strip()


def lead_name(artist):
    """Free text without its featured artists: 'A & B feat. C' -> 'A & B'."""
    return re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", artist or "", maxsplit=1, flags=re.IGNORECASE)[0].strip()


def first_name(artist):
    """The first name in free text, split as a collaboration: 'A & B feat. C' -> 'a'."""
    names = artist_names(artist)
    return names[0] if names else norm(artist)
