"""System status for the web UI: health checks of the services trawlerr uses, its
background tasks (with "run now"), and counts for the sidebar's badges."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from . import __version__, web

log = logging.getLogger(__name__)

CHECK_TIMEOUT_S = 6.0
COUNT_AGE_S = 300.0  # the page looks every half minute, and listing a big folder takes a while


def _slskd(app: Any) -> dict[str, str]:
    state = app.slskd._call("GET", "/application", timeout=5) or {}
    server = state.get("server") or {}
    if server.get("isLoggedIn") or "LoggedIn" in str(server.get("state", "")):
        return {"state": "ok", "detail": "logged in to Soulseek"}
    return {"state": "warn", "detail": f"not logged in to Soulseek ({server.get('state') or 'unknown'})"}


def _navidrome(app: Any) -> dict[str, str]:
    data = app.navidrome._call("ping", _timeout=5, _retries=0)
    counts = app.lifecycle.library_counts()
    libs = ", ".join(f"{name} {n:,} songs" for name, n in counts) or "no songs read yet"
    return {"state": "ok", "detail": f"{data.get('serverVersion') or data.get('version', '')} · {libs}".strip(" ·")}


def _lidarr(app: Any) -> dict[str, str]:
    if not app.gate.lidarr:
        return {"state": "off", "detail": "not set up: album requests are only collected"}
    data = app.gate.lidarr._get("/system/status", _timeout=5, _retries=0) or {}
    return {"state": "ok", "detail": f"{app.cfg.lidarr.url} · Lidarr {data.get('version', '')}".strip()}


def _musicbrainz(app: Any) -> dict[str, str]:
    last = getattr(app.mb, "last", None)
    if not last:
        return {"state": "ok", "detail": "no request needed yet (answers are cached)"}
    when = time.strftime("%H:%M", time.localtime(last["at"]))
    if last["ok"]:
        return {"state": "ok", "detail": f"last answered at {when} in {last.get('seconds', '?')} s"}
    return {"state": "warn", "detail": f"failed at {when}: {last.get('error', '')} (cached answers keep things moving)"}


def _loose(app: Any) -> dict[str, str]:
    n = len(app.library.loose_tracks(COUNT_AGE_S))
    return {"state": "ok", "detail": f"{n:,} track" + ("" if n == 1 else "s")}


CHECKS = [
    ("slskd", _slskd),
    ("Navidrome", _navidrome),
    ("Lidarr", _lidarr),
    ("MusicBrainz", _musicbrainz),
    ("Loose store", _loose),
]


def _sign_in(app: Any) -> dict[str, str]:
    return {"state": "warn", "detail": web.OPEN_TO_LOCAL}


def health(app: Any) -> list[dict[str, str]]:
    """Every check, run side by side; one that doesn't answer in time says so."""
    pool = ThreadPoolExecutor(max_workers=len(CHECKS) + 1, thread_name_prefix="health")
    checks = [*CHECKS, *([("Sign-in", _sign_in)] if web.open_to_local(app.cfg) else [])]
    futures = {name: pool.submit(fn, app) for name, fn in checks}
    wait(futures.values(), timeout=CHECK_TIMEOUT_S)
    out = []
    for name, fut in futures.items():
        if not fut.done():
            out.append({"name": name, "state": "error", "detail": f"no answer within {CHECK_TIMEOUT_S:.0f} s"})
            continue
        try:
            out.append({"name": name, **fut.result()})
        except Exception as e:  # noqa: BLE001 - the page shows what went wrong
            out.append({"name": name, "state": "error", "detail": str(e)[:240]})
    pool.shutdown(wait=False, cancel_futures=True)
    return out


def tasks(app: Any) -> list[dict[str, Any]]:
    signals_every = max(app.cfg.lifecycle.signals_every_s, 300)
    gate_every = max(app.cfg.gate.poll_minutes, 1) * 60
    rows = [
        ("signals", "Read signals from Navidrome", signals_every, app.lifecycle.last_run, True),
        ("gate", "Follow album requests", gate_every, app.gate.last_run, bool(app.gate.lidarr)),
        ("sweep", "Reviews and uploader queues", app.jobs.sweep_every, app.jobs.last_sweep, True),
    ]
    return [
        {
            "name": name,
            "title": title,
            "every_s": every,
            "last": last,
            "next": (last + every) if last else None,
            "enabled": enabled,
            "running": name in RUNNING,
        }
        for name, title, every, last, enabled in rows
    ]


RUNNING: set[str] = set()
_running_lock = threading.Lock()


def _run_signals(app: Any) -> None:
    app.lifecycle.sync()
    app.lifecycle.last_run = time.time()


def _run_gate(app: Any) -> None:
    app.gate.dispatch()
    app.gate.poll()
    app.gate.last_run = time.time()


def _run_sweep(app: Any) -> None:
    app.jobs.sweep()
    app.jobs.last_sweep = time.time()


TASKS: dict[str, Callable[[Any], None]] = {"signals": _run_signals, "gate": _run_gate, "sweep": _run_sweep}


def run_task(app: Any, name: str) -> bool:
    """Start a task now, in the background. False if unknown or already running."""
    task = TASKS.get(name)
    if task is None:
        return False
    with _running_lock:
        if name in RUNNING:
            return False
        RUNNING.add(name)

    def go() -> None:
        try:
            task(app)
        except Exception:
            log.exception("task %s failed", name)
        finally:
            with _running_lock:
                RUNNING.discard(name)

    threading.Thread(target=go, name=f"run-{name}", daemon=True).start()
    return True


def badges(app: Any) -> dict[str, int]:
    active = app.jobs.active()
    return {
        "queue": len(active),
        "review": sum(t["state"] == "awaiting_review" for t in active),
        "albums": len(app.gate.requests(("held",))),
    }


def about(app: Any) -> dict[str, Any]:
    users = [u.name for u in app.cfg.users] or [r["user"] for r in app.lifecycle.last_syncs()]
    return {
        "version": __version__,
        "admin": app.gate.admin(),
        "users": users,
        "source": "https://github.com/DaCull/trawlerr",
        "license": "AGPL-3.0-or-later",
    }
