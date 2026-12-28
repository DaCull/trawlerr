"""The per-track pipeline: identify, check the library, search, download, tag, hand over."""

import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

from . import matcher
from .library import inside
from .musicbrainz import Recording
from .util import HttpError, StoredStateError, bare_title, norm, revive

log = logging.getLogger("trawlerr")

QUEUED_STATES = ("Requested", "Queued", "Initializing")
REVIEW_WINDOW_S = 3600  # default wait for a review answer (config: acquire.review_window_s)
QUEUE_WAIT_S = 48 * 3600  # default wait in the last uploader's queue (config: acquire.queue_wait_s)
OFFLINE_POLL_S = 30  # how often slskd is tried while it has no connection to Soulseek
PARKED = "waiting_for_uploader"  # set aside in an uploader's queue; checked every minute
ON_TIMEOUT = ("expire", "accept", "skip")  # what an unanswered review turns into


def human_span(seconds):
    """3600 -> 'an hour', 172800 -> '2 days'."""
    seconds = int(seconds)
    for size, one, many in ((86400, "a day", "days"), (3600, "an hour", "hours"), (60, "a minute", "minutes")):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return one if n == 1 else f"{n} {many}"
    return f"{seconds} seconds"


LENGTH_SLACK_S = 10  # a download may be this much longer or shorter than the recording: editions differ a little
STALE_S = 900  # an accepted list older than this is searched again before downloading


@dataclass
class Result:
    state: str  # in_library | fetched | not_found | failed | awaiting_review | expired | waiting_for_uploader
    reason: str = ""
    navidrome_id: str | None = None
    path: str | None = None
    recording: dict = field(default_factory=dict)
    source: dict = field(default_factory=dict)
    timings: dict = field(default_factory=dict)  # seconds per step, rounded
    proposal: dict | None = None  # awaiting_review: what to show the requester
    parked: dict | None = None  # waiting_for_uploader: the download to come back for
    misses: dict = field(default_factory=dict)  # not_found: what was wrong with the files there were (counts)

    def as_dict(self):
        return asdict(self)


def unidentified_tags(rec, own):
    """Tags for a track MusicBrainz doesn't know. If the file's own title and artist
    agree with the request (ignoring case, accents and bracketed notes), keep the
    file's tags, which are usually tidier than typed or scraped text; otherwise
    write the request as given."""
    title = (own.get("title") or [""])[0]
    artists = matcher.name_list(" & ".join(own.get("artist") or []))
    same_title = bare_title(title) and bare_title(title) == bare_title(rec.title)
    if same_title and set(artists) & set(matcher.name_list(rec.artist)):
        # but a version asked for ("Song (Live)") stays in the title, so the live copy
        # can't later pass for the studio one
        # (other wording differences are fine: trawlerr remembers which request
        # fetched the file, so the same words find it again)
        asked = set(norm(rec.title).split()) & matcher.VARIANT_WORDS
        return [("title", rec.title)] if asked - set(norm(title).split()) else []
    return rec.tags()


def mmss(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else "?:??"


FAULTS = (  # what can be wrong with a file of the right song, the most telling first
    ("length", "another length"),
    ("version", "another version (live, a remix ...)"),
    ("format", "not FLAC or MP3 (128 kbps or more)"),
    ("hollow", "too small to hold a song (silence, or cut short)"),
    ("locked", "kept for the uploader's friends"),
    ("rejected", "turned down before"),
)


def why_none(found, rec):
    """matcher.survey's counts in words."""
    unknown = "" if rec.mbid else "; MusicBrainz doesn't know the song either, so check how it's written"
    files = found.get("files", 0)
    if not files:
        return f"the searches found nothing at all, so nobody online shares it right now{unknown}"
    about = f"{files} file{'' if files == 1 else 's'}"
    faults = [(found[k], k, text) for k, text in FAULTS if found.get(k)]
    if not faults:
        return f"the searches found {about}, but none is this song{unknown}"
    said = []
    for n, k, text in faults:
        if k == "length":
            lengths = ", ".join(mmss(s) for s in found.get("lengths") or {})
            text += f" ({lengths}; it should be {mmss(rec.length_s)})"
        said.append(text if len(faults) == 1 else f"{n} {text}")
    right = sum(n for n, _, _ in faults)
    which = (
        "the one file found is" if files == 1 else f"{right} of the {files} files found {'is' if right == 1 else 'are'}"
    )
    can = "it can't" if right == 1 else "none can"
    return f"{which} this song, but {can} be used: {', '.join(said)}{unknown}"


def in_words(e):
    """An error as the reason a song failed, plainly if it's one people meet."""
    text = f"{type(e).__name__}: {e}"
    if isinstance(e, HttpError) and "/api/v0/" in e.url:  # slskd's
        if logged_out(e):
            return f"slskd isn't logged in to Soulseek ({text})"
        if e.status in (401, 403):
            return f"slskd turned down trawlerr's key ({text})"
    if isinstance(e, OSError) and "refused" in str(e).lower():
        return f"slskd, or another service trawlerr needs, isn't running ({text})"
    return text


# slskd's words for how a download ended, in plainer ones
ENDINGS = {
    "rejected": "the uploader refused",
    "timedout": "the uploader stopped answering",
    "errored": "the transfer broke off",
    "cancelled": "the transfer was cancelled",
    "aborted": "the transfer broke off",
}


def ending(state):
    """'Completed, Rejected' -> 'the uploader refused'."""
    last = state.lower().rpartition(",")[2].strip()
    return ENDINGS.get(last, state.lower())


def info_of(rec):
    return {
        "mbid": rec.mbid,
        "identified": bool(rec.mbid),
        "artist": rec.artist,
        "title": rec.title,
        "album": rec.album,
        "length": rec.length_s,
        "version": rec.version,
        "identified_by": rec.identified_by or None,
    }


def key_of(rec):
    return rec.mbid or f"{norm(rec.artist)}|{norm(rec.title)}"


def rejected_of(ctx):
    return {tuple(x) for x in ctx.get("rejected", [])}


def bare_title_keep_case(title):
    """The title without bracketed notes, as typed: 'Song (feat. X)' -> 'Song'."""
    return re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title).strip() or title


class Stopping(Exception):
    """trawlerr is shutting down: the track is taken up again at the next start."""


def logged_out(e):
    """Is this slskd saying it has no connection to Soulseek?"""
    return isinstance(e, HttpError) and bool(re.search(r"logged in|must be connected", e.body or "", re.IGNORECASE))


def fault_in(path, rec, chosen=False):
    """What's wrong with a downloaded file, or None: uploaders' listings can say anything, so
    its own length and size are looked at. chosen: someone picked this very file, so its
    length is their business."""
    try:
        import mutagen

        audio = mutagen.File(path)
        length, size = float(audio.info.length), os.path.getsize(path)
    except Exception as e:  # noqa: BLE001 - registering it says whether it's audio at all
        log.info("measuring a download failed: %s", type(e).__name__)
        return None
    if matcher.hollow(path.rsplit(".", 1)[-1].lower(), size, length):
        return "the file is silent or cut short (deleted)"
    if rec.length_s and not chosen and abs(length - rec.length_s) > LENGTH_SLACK_S:
        return f"the file is {mmss(length)} long, not {mmss(rec.length_s)} (deleted)"
    return None


class Acquirer:
    def __init__(self, cfg, mb, slskd, library, navidrome, clock=time.monotonic, sleep=time.sleep, now=time.time):
        self.cfg = cfg.acquire
        self.mb, self.slskd, self.library, self.navidrome = mb, slskd, library, navidrome
        self.clock, self.sleep, self.now = clock, sleep, now
        self.remembered = None  # set by App: which file answered which request wording
        self.blocked = None  # set by App: (user, artist, title, mbid) -> the block, or None
        self._scan_lock = threading.Lock()
        self.stopping = threading.Event()  # set when trawlerr shuts down
        self._keys_lock = threading.Lock()
        self._key_locks = {}
        # early Soulseek searches, run while MusicBrainz is asked; one per running track
        self._pool = ThreadPoolExecutor(max_workers=max(2, cfg.acquire.max_parallel), thread_name_prefix="search")

    @contextmanager
    def _timed(self, timings, step):
        start = self.clock()
        try:
            yield
        finally:
            timings[step] = round(timings.get(step, 0) + self.clock() - start, 1)

    def _lock_for(self, key):
        with self._keys_lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def _online(self, ask, progress=lambda msg: None):
        """ask() of slskd; while that has no connection to Soulseek (it restarts, or the server
        turned it away for a while), wait and try again."""
        until = self.clock() + self.cfg.offline_wait_s
        while True:
            try:
                return ask()
            except HttpError as e:
                if not logged_out(e) or self.clock() >= until:
                    raise
                progress("waiting for slskd to log in to Soulseek")
                log.info("slskd isn't logged in to Soulseek; waiting")
            for _ in range(OFFLINE_POLL_S):
                if self.stopping.is_set():
                    raise Stopping
                self.sleep(1)

    # -- entry point ---------------------------------------------------------
    def acquire(self, req, progress=lambda msg: None, ctx=None):
        """req: {"artist", "title", optional "mbid", "album", "length"}.

        ctx (kept by the caller between runs of the same track) holds the review
        state: "review" (stop for the requester before downloading), "proposal" (what
        was shown), "decision" (the requester's answer, consumed here) and "rejected"
        ([user, file] pairs never to offer again)."""
        ctx = {} if ctx is None else ctx
        artist, title = (req.get("artist") or "").strip(), matcher.tidy_title((req.get("title") or "").strip())
        timings, began = {}, self.clock()
        decision, proposal = ctx.pop("decision", None), ctx.pop("proposal", None)
        if decision and not proposal:
            raise ValueError("nothing to decide on: no review for this track")
        window = ctx.get("review_window") or getattr(self.cfg, "review_window_s", REVIEW_WINDOW_S)
        late = decision and not decision.get("timeout") and self.now() - proposal["searched_at"] > window
        if late:
            # the requester starts over (a new request, or retry); trawlerr doesn't guess
            result = Result("expired", f"the review wasn't answered within {human_span(window)}")
        elif decision:
            result = self._decide(decision, proposal, artist, title, progress, timings, ctx)
        elif ctx.get("parked"):  # the uploader finished sending it
            result = self._finish_parked(ctx.pop("parked"), progress, timings)
        else:
            result = self._acquire_timed(req, artist, title, progress, timings, ctx)
        result.timings = {**timings, "total": round(self.clock() - began, 1)}
        log.info(
            "%s - %s: %s %s",
            artist or req.get("mbid"),
            title,
            result.state,
            " ".join(f"{k}={v}s" for k, v in result.timings.items()),
        )
        return result

    def _block_for(self, ctx, artist, title, mbid=None):
        user = ctx.get("user")
        if not (user and self.blocked):
            return None
        b = self.blocked(user, artist, title, mbid)
        if b:
            return Result("blocked", f"blocked for {user} ({b.get('rule') or 'their rating'})")
        return None

    def _acquire_timed(self, req, artist, title, progress, timings, ctx):
        # Blocked for the user it's fetched for? Then nothing else matters.
        blocked = self._block_for(ctx, artist, title, req.get("mbid"))
        if blocked:
            return blocked
        # Owned under the name as typed? Then MusicBrainz isn't needed at all. The title
        # must match in full, so "Song (Live)" still doesn't count as "Song".
        if artist and title and not req.get("mbid"):
            with self._timed(timings, "library"):
                owned = self.find_owned(artist, title)
            if owned:
                rec = Recording(None, title, artist)
                song = self._song_id(rec, owned.title, owned.artist)
                if song:  # without a song ID, go on: MusicBrainz's ID can still find it
                    return Result("in_library", f"matched by {owned.how}", song, owned.path, info_of(rec))

        # Start searching Soulseek with the request's own words while MusicBrainz is asked:
        # a search takes ~15 s anyway, so the lookup mostly costs nothing.
        early = None
        if artist and title:
            q = matcher.search_text(matcher.lead_name(artist), title)
            early = (q, self._pool.submit(self._online, lambda: self.slskd.search(q), progress))
            progress(f"searching Soulseek for '{q}'; identifying on MusicBrainz")
        try:
            with self._timed(timings, "musicbrainz"):
                rec = self.mb.identify(
                    artist or None, title or None, req.get("mbid"), req.get("length"), req.get("album"), req.get("isrc")
                )
        except HttpError as e:
            log.warning("MusicBrainz lookup failed: %s", e)
            rec = None
        if rec is None:
            if not (artist and title):
                return Result("not_found", "no such recording on MusicBrainz (and no artist and title to search by)")
            rec = Recording(
                mbid=None,
                title=title,
                artist=artist,
                length_s=req.get("length"),
                album=req.get("album"),
                albumartist=artist,
            )
            progress("not on MusicBrainz; using the request as given")
        blocked = rec.mbid and self._block_for(ctx, rec.artist, rec.display_title, rec.mbid)
        if blocked:
            blocked.recording = info_of(rec)
            return blocked
        with self._lock_for(key_of(rec)):  # the same track asked for twice at once is fetched once
            owned = self._owned(rec, timings)
            if owned:
                return owned
            memo = {}  # Soulseek results by query, reused when trying other recordings
            cands = self._search(rec, artist, title, progress, timings, early, rejected_of(ctx), memo)
            if not cands and rec.mbid and not req.get("mbid"):
                # MusicBrainz's pick may be the wrong one of many same-titled recordings (a
                # radio edit, an unmarked bootleg), so its length rules out the right files:
                # try the next likely recordings with a different length.
                for alt in self._other_recordings(rec, title, timings):
                    progress(f"no files fit that recording; trying the {mmss(alt.length_s)} one [{alt.album}]")
                    owned = self._owned(alt, timings)
                    if owned:
                        return owned
                    cands = self._search(alt, artist, title, progress, timings, None, rejected_of(ctx), memo)
                    if cands:
                        rec = alt
                        break
            if not cands:
                return self._nothing_fits("no matching file on Soulseek", rec, artist, memo, rejected_of(ctx))
            if ctx.get("review"):
                return self._propose(rec, artist, title, cands, timings)
            return self._fetch(rec, cands, progress, timings, ctx)

    def _other_recordings(self, rec, title, timings, limit=2):
        """Up to `limit` more recordings worth a try: same title, not another version
        (unless one was asked for), and a length that rules in different files."""
        try:
            with self._timed(timings, "musicbrainz"):
                alts = self.mb.alternatives(rec.artist, rec.title, limit=10)
        except HttpError as e:
            log.info("MusicBrainz alternatives failed: %s", e)
            return []
        asked = set(norm(title).split()) & matcher.VARIANT_WORDS
        lengths, out = [rec.length_s], []
        tol = self.cfg.duration_tolerance_s
        for alt in alts:
            if alt.mbid == rec.mbid or (alt.version and not asked) or not alt.length_s:
                continue
            if any(n and abs(alt.length_s - n) <= tol for n in lengths):
                continue
            lengths.append(alt.length_s)
            out.append(alt)
            if len(out) >= limit:
                break
        return out

    # -- review ----------------------------------------------------------------
    def _propose(self, rec, artist, title, cands, timings, note="", searched_at=None):
        """Stop for the requester: what trawlerr would fetch, and what else there is."""
        alternatives = []
        a, t = (rec.artist, rec.title) if rec.mbid else (artist, title)
        if a and t:
            try:
                with self._timed(timings, "musicbrainz"):
                    alternatives = self.mb.alternatives(a, bare_title_keep_case(t))
            except HttpError as e:
                log.info("MusicBrainz alternatives failed: %s", e)
        proposal = {
            "searched_at": searched_at or self.now(),
            "note": note,
            "tolerance": self.cfg.duration_tolerance_s,
            "rec": asdict(rec),
            "candidates": [asdict(c) for c in cands],
            "alternatives": [
                {**info_of(r), "disambiguation": r.disambiguation, "date": r.date, "chosen": r.mbid == rec.mbid}
                for r in alternatives
            ],
        }
        return Result("awaiting_review", note, recording=info_of(rec), proposal=proposal)

    def _decide(self, decision, proposal, artist, title, progress, timings, ctx):
        rec = revive(Recording, proposal.get("rec"))
        cands = [revive(matcher.Candidate, c) for c in proposal.get("candidates") or []]
        rejected = rejected_of(ctx)
        cands = [c for c in cands if (c.username, c.filename) not in rejected]
        action = decision.get("action")

        def fresh(note):
            progress(f"searching Soulseek again for {rec.artist} - {rec.title}")
            memo = {}
            new = self._search(rec, artist, title, progress, timings, None, rejected_of(ctx), memo)
            if not new:
                return self._nothing_fits("no other matching file on Soulseek", rec, artist, memo, rejected_of(ctx))
            return self._propose(rec, artist, title, new, timings, note)

        if action == "another":  # the top choice is wrong: show the next one
            if cands:
                ctx.setdefault("rejected", []).append([cands[0].username, cands[0].filename])
                cands = cands[1:]
            if cands:
                return self._propose(
                    rec, artist, title, cands, timings, "the next choice", searched_at=proposal["searched_at"]
                )
            return fresh("fresh search results")
        with self._lock_for(key_of(rec)):
            owned = self._owned(rec, timings)
            if owned:
                return owned
            if action == "pick":
                n = int(decision.get("candidate", -1))
                pool = [revive(matcher.Candidate, c) for c in proposal.get("candidates") or []]
                if not 0 <= n < len(pool):
                    raise ValueError(f"no candidate {n}")
                result = self._fetch(rec, [pool[n]], progress, timings, ctx, chosen=True)
                if result.state in ("fetched", PARKED):
                    return result
                return fresh(f"that file couldn't be fetched ({result.reason}); fresh search results")
            # accept: fetch the best, falling back down the list; a list older than a
            # few minutes is searched again first, since uploaders come and go
            if not cands or self.now() - proposal["searched_at"] > STALE_S:
                memo = {}
                cands = self._search(rec, artist, title, progress, timings, None, rejected, memo) or cands
            if not cands:
                return self._nothing_fits("no matching file on Soulseek", rec, artist, memo, rejected)
            return self._fetch(rec, cands, progress, timings, ctx)

    def reject(self, path, source, ctx):
        """The requester heard a fetched track and says it's wrong: forget and delete it,
        and never offer that file again."""
        self.library.unregister(path, keep_dir=getattr(self.slskd, "downloads_dir", None))
        if source.get("user") and source.get("file"):
            ctx.setdefault("rejected", []).append([source["user"], source["file"]])
        with self._scan_lock:
            try:
                self.navidrome.scan()
            except Exception as e:  # noqa: BLE001 - it drops out at the next scan anyway
                log.warning("Navidrome scan failed: %s", e)

    # -- fetching ----------------------------------------------------------------
    def _owned(self, rec, timings):
        # by name as "Song (Live)" when MusicBrainz marks it live: the studio "Song" isn't it
        with self._timed(timings, "library"):
            owned = self.library.find(rec.artist, rec.display_title, rec.mbid)
        if owned:
            song = self._song_id(rec, owned.title, owned.artist)
            return Result("in_library", f"matched by {owned.how}", song, owned.path, info_of(rec))
        return None

    def _fetch(self, rec, cands, progress, timings, ctx=None, chosen=False):
        """chosen: someone picked this file, rather than trawlerr."""
        deadline = self.clock() + self.cfg.track_timeout_s
        queue_wait = (ctx or {}).get("queue_wait", 0)
        tried, failures = 0, []
        for i, cand in enumerate(cands):
            if self.clock() >= deadline:
                break
            tried += 1
            # the last file left may wait in its uploader's queue for as long as the
            # requester said, set aside so it doesn't hold up other tracks
            may_park = i == len(cands) - 1 and queue_wait > self.cfg.start_timeout_s
            progress(f"trying {cand.label} from {cand.username}")
            with self._timed(timings, "download"):
                path, why = self._download(cand, deadline, may_park)
            if why == PARKED:
                until = self.now() + queue_wait
                progress(f"queued by {cand.username}; waiting up to {human_span(queue_wait)}")
                return Result(
                    PARKED,
                    f"queued by {cand.username}; waiting up to {human_span(queue_wait)}",
                    recording=info_of(rec),
                    source={"user": cand.username, "file": cand.filename, "format": cand.label},
                    parked={
                        "rec": asdict(rec),
                        "cand": asdict(cand),
                        "chosen": chosen,
                        "since": self.now(),
                        "until": until,
                        "window": queue_wait,
                        "failures": failures,
                        "tried": tried,
                        "of": len(cands),
                    },
                )
            if not path:
                failures.append(f"{cand.username}: {why}")
                continue
            result, why = self._finish(rec, cand, path, progress, timings, chosen)
            if result:
                return result
            failures.append(f"{cand.username}: {why}")
        why = "timed out" if self.clock() >= deadline else "every candidate failed"
        return self._failed(rec, why, tried, len(cands), failures)

    def _failed(self, rec, why, tried, of, failures):
        detail = "; ".join(failures[:5]) + (" ..." if len(failures) > 5 else "")
        detail = f" ({detail})" if detail else ""
        ends = Counter(f.partition(": ")[2] for f in failures)  # without whose they were
        what = f"{why} after {tried} of {of} candidates{detail}"
        return Result("not_found", what, recording=info_of(rec), misses={"downloads": dict(ends)})

    def _finish(self, rec, cand, path, progress, timings, chosen=False):
        """Register a downloaded file and find it in Navidrome: (result, None), or (None, why)
        if it's unusable (it's deleted)."""
        progress("downloaded; registering")
        fault = fault_in(path, rec, chosen)
        if fault:
            log.info("a download from %s wasn't kept: %s", cand.username, fault)
            self._discard(path)
            return None, fault
        stored = {}  # the title and artist the store ends up with, to find the song by

        def tags_for(own, stored=stored):
            pairs = rec.tags() if rec.mbid else unidentified_tags(rec, own)
            given = dict(pairs)
            stored["title"] = given.get("title") or (own.get("title") or [rec.title])[0]
            stored["artist"] = given.get("artist") or " & ".join(own.get("artist") or []) or rec.artist
            return pairs

        try:
            with self._timed(timings, "register"):
                path = self.library.register(path, tags_for) or path  # where the library keeps it
        except RuntimeError as e:  # it couldn't be read: a broken or fake file
            log.warning("unusable download from %s: %s", cand.username, e)
            self._discard(path)
            return None, "the file isn't readable audio (deleted)"
        with self._timed(timings, "scan"):
            song = self._scan_and_find(rec, stored.get("title"), stored.get("artist"))
        source = {"user": cand.username, "file": cand.filename, "format": cand.label}
        return Result("fetched", "", song, path, info_of(rec), source), None

    # -- waiting in an uploader's queue -------------------------------------------
    def poll_parked(self, parked):
        """Check on a download set aside in an uploader's queue: ("wait", progress),
        ("done", None) when the file has arrived, or ("failed", reason)."""
        cand = revive(matcher.Candidate, parked.get("cand"))
        if not isinstance(parked.get("until"), (int, float)):
            raise StoredStateError("no end to the wait was saved")
        t = self.slskd.transfer(cand.username, cand.filename)
        if t is None and self.slskd.local_path(cand.filename, cand.size or None):
            return "done", None  # it arrived, and slskd has cleared the record since
        if t is None:  # slskd forgot it (restarted, or cleared): queue it again
            try:
                self.slskd.enqueue(cand.username, cand.filename, cand.size)
            except HttpError as e:
                return "failed", f"slskd lost the download and couldn't queue it again ({e.status})"
            return "wait", f"queued again with {cand.username}"
        state = t.get("state", "")
        if state.startswith("Completed"):
            return ("done", None) if "Succeeded" in state else ("failed", ending(state))
        if self.now() > parked["until"]:
            self.slskd.cancel(cand.username, t.get("id"))
            return "failed", f"still in the uploader's queue after {human_span(parked.get('window') or 0)}"
        place = t.get("placeInQueue")
        if any(state.startswith(q) for q in QUEUED_STATES):
            return "wait", f"queued by {cand.username}" + (f", place {place} in their queue" if place else "")
        pct = t.get("percentComplete")
        return "wait", f"downloading from {cand.username}" + (f", {pct:.0f}%" if pct else "")

    def cancel_parked(self, parked):
        self._stop_download(revive(matcher.Candidate, parked.get("cand")))

    def parked_failed(self, parked, why):
        rec = revive(Recording, parked.get("rec"))
        failures = [*parked.get("failures", []), f"{parked['cand']['username']}: {why}"]
        return self._failed(rec, "every candidate failed", parked.get("tried", 1), parked.get("of", 1), failures)

    def _finish_parked(self, parked, progress, timings):
        rec, cand = revive(Recording, parked.get("rec")), revive(matcher.Candidate, parked.get("cand"))
        with self._lock_for(key_of(rec)):
            path = self.slskd.local_path(cand.filename, cand.size or None)
            if not path:
                return self.parked_failed(parked, "finished, but the file isn't in the downloads folder")
            result, why = self._finish(rec, cand, path, progress, timings, parked.get("chosen", False))
            return result or self.parked_failed(parked, why)

    # -- steps -------------------------------------------------------------
    @staticmethod
    def _names(rec, artist):
        """The artist names a matching file's path may carry."""
        names = matcher.name_list(rec.artist_names) if rec.artist_names else matcher.name_list(rec.artist)
        if rec.artist_names:
            names += [n for n in matcher.name_list([rec.artist, artist]) if n not in names]
        return names

    @staticmethod
    def _albums(rec):
        return [a for a in [rec.album, *rec.album_titles] if a]

    def _nothing_fits(self, what, rec, artist, memo, rejected):
        """not_found, with what was wrong with the files the searches brought. memo: the
        results by query."""
        found = matcher.survey(
            [r for responses in memo.values() for r in responses or []],
            rec.title,
            self._names(rec, artist),
            rec.length_s,
            self.cfg.duration_tolerance_s,
            self._albums(rec),
            rejected,
        )
        return Result("not_found", f"{what}: {why_none(found, rec)}", recording=info_of(rec), misses=found)

    def _search(self, rec, artist, title, progress, timings=None, early=None, rejected=frozenset(), memo=None):
        timings = {} if timings is None else timings
        memo = {} if memo is None else memo
        queries, done = [], set()

        def add(name, t):
            q = matcher.search_text(name, t)
            if q and q not in queries:
                queries.append(q)

        if rec.artist_names:  # MusicBrainz says who's credited, so names stay whole
            add(rec.artist_names[0], rec.title)
        else:  # free text: whole first (a duo's name), then split (a collaboration)
            add(rec.artist, rec.title)
            add(matcher.first_name(rec.artist), rec.title)
        if artist and title:  # the request's own spelling, e.g. a romanised name
            add(artist, title)
            add(matcher.first_name(artist), title)
        # Last resort: the title alone. The Soulseek server silently drops searches
        # containing blocked phrases (often artist names), so "artist title" can come
        # back empty while the files are there. The matcher still requires a credited
        # artist in the file's path, so this widens the search, not what counts as a match.
        add("", rec.title)
        names = self._names(rec, artist)

        def pick(responses):
            found = matcher.candidates(
                responses,
                rec.title,
                names,
                rec.length_s,
                self.cfg.duration_tolerance_s,
                self.cfg.max_candidates,
                albums=self._albums(rec),
            )
            return [c for c in found if (c.username, c.filename) not in rejected]

        if early:  # the search started alongside the MusicBrainz lookup
            q, fut = early
            try:
                with self._timed(timings, "search"):  # only the wait past the lookup counts
                    memo[q] = fut.result()
            except Stopping:
                raise
            except Exception as e:  # noqa: BLE001 - it's tried again below, with the other queries
                log.info("early search for %r failed: %s", q, e)
        for q, responses in list(memo.items()):  # results already in hand cost nothing
            done.add(q)
            cands = pick(responses)
            if cands:
                return cands
        for q in queries:
            if q in done:
                continue
            progress(f"searching Soulseek for '{q}'")
            with self._timed(timings, "search"):
                responses = memo[q] = self._online(lambda q=q: self.slskd.search(q), progress)
            cands = pick(responses)
            if cands:
                return cands
        return []

    def _download(self, cand, deadline, may_park=False):
        """Download one candidate: (local path, None) on success, else (None, why).
        With may_park, a file still queued by its uploader is left queued: (None, PARKED)."""
        for attempt in range(3):
            try:
                self._online(lambda: self.slskd.enqueue(cand.username, cand.filename, cand.size))
                break
            except HttpError as e:
                # slskd gives up after 5 s when the uploader's computer is slow to answer;
                # common on Soulseek, and often fine a moment later
                body = (e.body or "").lower()
                slow = "timed out" in body or "failed to connect" in body or "failed to establish" in body
                if slow and attempt < 2 and self.clock() < deadline:
                    log.info("connecting to %s timed out; trying again", cand.username)
                    self.sleep(5)
                    continue
                log.info("enqueue refused by %s: %s", cand.username, e)
                if slow:
                    return None, "the uploader couldn't be reached"
                return None, f"slskd refused to queue it ({e.status}: {e.body[:120]})"
        started = self.clock()
        last_bytes, last_move, seen = -1, started, False
        while self.clock() < deadline:
            self.sleep(3)
            try:
                t = self.slskd.transfer(cand.username, cand.filename)
            except (HttpError, OSError) as e:  # slskd restarting, or busy: the download goes on
                log.info("asking slskd about a download failed, trying again: %s", e)
                continue
            if t is None:
                path = self.slskd.local_path(cand.filename, cand.size or None) if seen else None
                if path:  # it arrived, and slskd has cleared the record already
                    return path, None
                continue
            seen = True
            state = t.get("state", "")
            if state.startswith("Completed"):
                if "Succeeded" in state:
                    path = self.slskd.local_path(cand.filename, cand.size or None)
                    return (path, None) if path else (None, "finished, but the file isn't in the downloads folder")
                return None, ending(state)
            now = self.clock()
            if any(state.startswith(q) for q in QUEUED_STATES):
                if now - started > self.cfg.start_timeout_s:
                    if may_park:
                        return None, PARKED
                    self.slskd.cancel(cand.username, t.get("id"))
                    return (
                        None,
                        f"didn't start within {human_span(self.cfg.start_timeout_s)}, still in the uploader's queue",
                    )
                continue
            done = t.get("bytesTransferred") or 0
            if done != last_bytes:
                last_bytes, last_move = done, now
            elif now - last_move > self.cfg.start_timeout_s:  # stalled mid-transfer
                self.slskd.cancel(cand.username, t.get("id"))
                return None, "stalled mid-transfer"
        self._stop_download(cand)
        return None, "out of time"

    def _stop_download(self, cand):
        try:
            t = self.slskd.transfer(cand.username, cand.filename)
            if t:
                self.slskd.cancel(cand.username, t.get("id"))
        except (HttpError, OSError) as e:
            log.info("stopping a download from %s failed: %s", cand.username, e)

    def _discard(self, path):
        keep = getattr(self.slskd, "downloads_dir", None)
        if not keep or not inside(path, keep):  # only ever slskd's own downloads
            log.warning("a file outside the downloads folder wasn't deleted: %s", path)
            return
        try:
            os.remove(path)
            folder = os.path.dirname(path)
            if os.path.realpath(folder) != os.path.realpath(keep):
                os.rmdir(folder)  # only if that left it empty
        except OSError:
            pass

    def find_owned(self, artist, title):
        """Owned under these words: by name, or as the file an earlier request with
        the same words fetched (its tags may word it differently)."""
        owned = self.library.find(artist, title)
        if owned or self.remembered is None or not hasattr(self.library, "owned_at"):
            return owned
        for path in self.remembered.lookup(artist, title):
            owned = self.library.owned_at(path)
            if owned:
                return owned
        return None

    def _song_id(self, rec, title=None, artist=None):
        # the stored title first: a file whose own tags were kept ("Song") isn't
        # found under the requested "Song (Single Version)"
        tries = [(title, artist or rec.artist)] if title else []
        tries.append((rec.title, rec.artist))
        # owned as plain "Song", unless the brackets name a version ("(Live)", a remix)
        if not set(norm(rec.title).split()) & matcher.VARIANT_WORDS:
            tries.append((bare_title_keep_case(rec.title), rec.artist))
        try:
            for t, a in dict.fromkeys(tries):
                song = self.navidrome.find_song(t, a, rec.mbid)
                if song:
                    return song
        except Exception as e:  # noqa: BLE001 - the ID is a convenience, not essential
            log.info("Navidrome lookup failed: %s", e)
        return None

    def _scan_and_find(self, rec, title=None, artist=None):
        for _ in range(3):
            with self._scan_lock:
                try:
                    self.navidrome.scan()
                except Exception as e:  # noqa: BLE001
                    log.warning("Navidrome scan failed: %s", e)
            song = self._song_id(rec, title, artist)
            if song:
                return song
            self.sleep(10)
        return None
