"""Two summaries: a report to paste into a bug report, and what trying songs has come to.

The bug report is for posting in public. It isn't cleaned up afterwards: only things that
can't be private are put in, such as counts, numbers, trawlerr's own words and the names of
errors. Songs, people, file names, addresses and keys never get near it."""

from __future__ import annotations

import collections
import dataclasses
import json
import logging
import os
import platform
import re
import time
from importlib import metadata
from typing import Any

from . import __version__

DAY = 86400
SHOWN_TEXTS = {("library", "backend"), ("gate", "hold"), ("gate", "loose_after_upgrade")}  # one of a few words
FAULTS = {
    "song": "not the song",
    "version": "another version",
    "length": "another length",
    "format": "another format",
    "hollow": "too small",
    "locked": "locked",
    "rejected": "turned down before",
}
ENDED = (  # how a download can end (acquire.py); anything else is counted as "other"
    "the uploader refused",
    "the uploader stopped answering",
    "the uploader couldn't be reached",
    "the transfer broke off",
    "the transfer was cancelled",
    "didn't start within",
    "still in the uploader's queue",
    "stalled mid-transfer",
    "out of time",
    "finished, but the file isn't in the downloads folder",
    "the file isn't readable audio",
    "the file is silent or cut short",
    "the file is",
    "slskd refused to queue it",
    "slskd lost the download",
)
# what an error can say that's worth knowing, and no more of it than this
KNOWN = re.compile(
    r"HTTP \d{3}|not logged in|no answer within \d+ s|Connection refused|Name or service not known"
    r"|Temporary failure in name resolution|timed out|No route to host|Permission denied|Read-only file system"
    r"|No space left on device|database is locked|No such file or directory|redirect",
    re.IGNORECASE,
)


def gist(text: Any) -> str:
    """The kind of an error and the parts of its text that are the same for everybody."""
    text = str(text or "")
    kind = re.match(r"([A-Z]\w*(?:Error|Exception|Timeout|Interrupt)): ", text)
    return ", ".join(dict.fromkeys(([kind.group(1)] if kind else []) + KNOWN.findall(text))) or "other"


class RecentLog(logging.Handler):
    """The last warnings and errors, as the message in the code (without what it was about)."""

    def __init__(self, keep: int = 30) -> None:
        super().__init__(logging.WARNING)
        self.kept: collections.deque[tuple[float, str]] = collections.deque(maxlen=keep)

    def emit(self, record: logging.LogRecord) -> None:
        ours = record.name.split(".")[0] == "trawlerr"  # another library may put anything in its message
        said = record.msg if ours and isinstance(record.msg, str) else f"(from {record.name})"
        errors = [a for a in (record.args if isinstance(record.args, tuple) else ()) if isinstance(a, BaseException)]
        about = [f"{type(e).__name__}: {gist(e)}" for e in errors]
        if record.exc_info and record.exc_info[1] is not None:
            e, trace = record.exc_info[1], record.exc_info[2]
            about.append(f"{type(e).__name__}: {gist(e)}")
            places = []
            while trace is not None:
                code = trace.tb_frame.f_code
                places.append(f"{os.path.basename(code.co_filename)}:{trace.tb_lineno}")
                trace = trace.tb_next
            about.append("at " + " > ".join(places[-6:]))
        where = f"{record.module}:{record.lineno}"
        self.kept.append(
            (record.created, f"{record.levelname} {where} {said}" + (f" [{'; '.join(about)}]" if about else ""))
        )


def _version(package: str) -> str:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return "not installed"


def _settings(cfg: Any) -> list[str]:
    """What's set differently from the defaults; of a text, only that it is."""
    out = []
    for f in dataclasses.fields(cfg):
        section = getattr(cfg, f.name)
        if f.name == "users":
            out.append(f"users: {len(section)}, with rules of their own: {sum(bool(u.rules) for u in section)}")
            continue
        usual = type(section)()
        for g in dataclasses.fields(section):
            value = getattr(section, g.name)
            if (f.name, g.name) == ("lifecycle", "rules"):
                from .policy import DEFAULT_RULES

                if list(value) != list(DEFAULT_RULES):
                    out.append(f"lifecycle.rules: {len(value)}, not the usual ones")
                continue
            if value == getattr(usual, g.name) or (f.name == "lifecycle" and g.name == "combine"):
                continue
            if isinstance(value, (bool, int, float)) or (f.name, g.name) in SHOWN_TEXTS:
                shown = str(value)
            elif isinstance(value, (list, dict)):
                shown = f"{len(value)} set"
            else:
                shown = "set" if value else "empty"
            out.append(f"{f.name}.{g.name}: {shown}")
    return out


def _songs(app: Any, since: float) -> list[str]:
    rows = app.jobs._query("SELECT state, result FROM items WHERE updated > ?", (since,))
    states = collections.Counter(r["state"] for r in rows)
    out = [", ".join(f"{state} {n}" for state, n in states.most_common()) or "none"]
    wrong: collections.Counter[str] = collections.Counter()
    ends: collections.Counter[str] = collections.Counter()
    failed: collections.Counter[str] = collections.Counter()
    seconds = collections.defaultdict(list)
    nothing = 0
    for r in rows:
        try:
            result = json.loads(r["result"] or "{}")
        except ValueError:
            continue
        misses = result.get("misses") or {}
        if "files" in misses:
            nothing += not misses["files"]
            wrong.update({text: misses.get(k, 0) for k, text in FAULTS.items() if misses.get(k)})
        for why, n in (misses.get("downloads") or {}).items():
            ends[next((k for k in ENDED if why.startswith(k)), "other")] += n
        if r["state"] == "failed":
            failed[gist(result.get("reason"))] += 1
        for step, took in (result.get("timings") or {}).items():
            seconds[step].append(took)
    if nothing:
        out.append(f"searches that found no file at all: {nothing}")
    if wrong:
        out.append("files that didn't fit: " + ", ".join(f"{k} {n}" for k, n in wrong.most_common()))
    if ends:
        out.append("downloads that ended early: " + ", ".join(f"{k} {n}" for k, n in ends.most_common(8)))
    if failed:
        out.append("failures: " + ", ".join(f"{k} {n}" for k, n in failed.most_common(8)))
    if seconds:
        middle = {step: sorted(took)[len(took) // 2] for step, took in seconds.items()}
        out.append("seconds, usually: " + ", ".join(f"{step} {t:g}" for step, t in middle.items()))
    return out


def build(app: Any, *, now: float | None = None) -> str:
    """The report, as Markdown."""
    from .status import health, tasks

    now = time.time() if now is None else now
    cfg = app.cfg
    lines = [
        f"trawlerr {__version__}, Python {platform.python_version()}, {platform.system()} {platform.machine()}"
        + (", in a container" if os.path.exists("/.dockerenv") else ""),
        f"mutagen {_version('mutagen')}, python-musefs {_version('python-musefs')}",
    ]

    def part(title: str, some: Any) -> None:
        lines.extend(["", f"## {title}"])
        try:
            lines.extend(f"- {x}" for x in some() or ["none"])
        except Exception as e:  # noqa: BLE001 - the rest is worth having
            lines.append(f"- couldn't be read ({type(e).__name__})")

    def services() -> list[str]:
        found = [(c, "" if c["state"] in ("ok", "off") else f" ({gist(c['detail'])})") for c in health(app)]
        return [f"{c['name']}: {c['state']}{more}" for c, more in found]

    def running() -> list[str]:
        ran = [(t, f"{round((now - t['last']) / 60)} minutes ago" if t["last"] else "never") for t in tasks(app)]
        return [f"{t['name']}: {'on' if t['enabled'] else 'off'}, last {when}" for t, when in ran]

    def sizes() -> list[str]:
        path = cfg.server.database
        size = f"{os.path.getsize(path) / 1e6:.1f} MB" if os.path.exists(path) else "?"
        albums = collections.Counter(r["state"] for r in app.gate.requests())
        return [
            f"database {size}, songs fetched and kept: {len(app.library.loose_tracks())}",
            f"songs Navidrome was asked about: {sum(n for _, n in app.lifecycle.library_counts())}",
            "albums: " + (", ".join(f"{state} {n}" for state, n in albums.most_common()) or "none"),
        ]

    part("Services", services)
    part("Settings that aren't the default", lambda: _settings(cfg))
    part("Songs asked for in the last 7 days", lambda: _songs(app, now - 7 * DAY))
    part("Background tasks", running)
    part("Sizes", sizes)
    recent = getattr(app, "recent_log", None)
    kept = list(recent.kept) if recent else []
    part("Latest warnings and errors", lambda: [f"{round((now - at) / 60)} min ago: {text}" for at, text in kept])
    return "\n".join(lines) + "\n"


def tried(app: Any, *, now: float | None = None) -> dict[str, Any]:
    """What trying songs has come to: how many were fetched, from how many albums, and how
    many of those albums were then got whole."""
    now = time.time() if now is None else now
    rows = app.jobs._query("SELECT result, updated FROM items WHERE state = 'fetched'")
    songs: dict[str, tuple[str, float]] = {}
    for r in rows:
        try:
            result = json.loads(r["result"] or "{}")
        except ValueError:
            continue
        rec = result.get("recording") or {}
        if result.get("path"):
            album = f"{rec.get('artist')}|{rec['album']}".lower() if rec.get("album") else ""
            songs[result["path"]] = (album, r["updated"])
    size = 0
    loose = app.library.loose_tracks()
    for t in loose:
        try:
            size += os.path.getsize(t["path"])
        except OSError:
            pass  # gone, or its disk is away
    requests = app.gate.requests()
    got = [r for r in requests if r["state"] == "imported"]
    return {
        "songs": len(songs),
        "songs_30_days": sum(at > now - 30 * DAY for _, at in songs.values()),
        "albums_of_songs": len({album for album, _ in songs.values() if album}),
        "kept": len(loose),
        "kept_bytes": size,
        "albums_asked": len(requests),
        "albums_got": len(got),
        "albums_bytes": sum(r["size"] or 0 for r in got),
    }
