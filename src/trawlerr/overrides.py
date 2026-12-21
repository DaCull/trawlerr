"""Settings changed in the web UI, kept in trawlerr's database on top of
trawlerr.toml (as the *arr apps keep theirs): the file gives each setting's
default, a change made in the UI wins over it until it's reset. Only the settings
listed in EDITABLE can be changed this way; connection details and keys stay in
the file. Changes are checked like the file (config.validate) and take effect at
once: everything listed is read where it's used."""

from __future__ import annotations

import copy
import json
import threading
import time
from collections.abc import Callable
from typing import Any

from .util import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    section TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
    changed REAL NOT NULL, changed_by TEXT, PRIMARY KEY (section, key)
);
"""

# (section, key): how the page asks for it
EDITABLE: dict[tuple[str, str], dict[str, Any]] = {
    ("gate", "hold"): {"kind": "choice", "choices": ["all", "others", "none"]},
    ("gate", "hold_flagged"): {"kind": "bool"},
    ("gate", "admin"): {"kind": "user"},
    ("gate", "per_day"): {"kind": "int", "min": 0},
    ("gate", "per_week"): {"kind": "int", "min": 0},
    ("gate", "size_per_day_gb"): {"kind": "number", "min": 0},
    ("gate", "size_per_week_gb"): {"kind": "number", "min": 0},
    ("gate", "search_timeout_days"): {"kind": "int", "min": 0},
    ("gate", "poll_minutes"): {"kind": "int", "min": 0},
    ("gate", "loose_after_upgrade"): {"kind": "choice", "choices": ["propose", "remove", "keep"]},
    ("lifecycle", "signals_every_s"): {"kind": "int", "min": 300},
    ("lifecycle", "playlist_active_days"): {"kind": "int", "min": 1},
    ("lifecycle", "read_libraries"): {"kind": "list"},
    ("lifecycle", "judge_libraries"): {"kind": "list"},
    ("lifecycle", "combine"): {"kind": "combine", "choices": ["any", "all", "never"]},
    ("lifecycle", "rules"): {"kind": "rules"},  # the default rules (users' own stay in the file)
}


def _encode(key: tuple[str, str], value: Any) -> Any:
    """A setting as stored and shown (rules are objects in the config)."""
    if key == ("lifecycle", "rules"):
        return [{"name": r.name, "when": dict(r.when), "then": r.then} for r in value]
    return value


def _decode(key: tuple[str, str], value: Any) -> Any:
    """A stored or sent value as the config holds it; ValueError if it can't be."""
    if key == ("lifecycle", "rules"):
        from .policy import parse_rules

        if not isinstance(value, list) or not value:
            raise ValueError("lifecycle.rules needs at least one rule")
        return parse_rules(value, "lifecycle.rules")  # type: ignore[no-untyped-call]
    return value


def rules_form() -> dict[str, Any]:
    """What the rules editor offers: each condition's type and meaning, the verdicts."""
    from .policy import CONDITIONS, PLAYLIST, VERDICTS

    return {
        "conditions": {k: {"type": t.__name__, "means": d} for k, (t, d) in CONDITIONS.items()},
        "playlist": list(PLAYLIST),
        "verdicts": list(VERDICTS),
    }


class Overrides:
    def __init__(self, db_path: str, cfg: Any, now: Callable[[], float] = time.time) -> None:
        self.conn = connect(db_path)
        self.lock = threading.RLock()
        self.cfg, self.now = cfg, now
        with self.lock, self.conn:
            self.conn.executescript(SCHEMA)
        from .policy import DEFAULT_COMBINE

        cfg.lifecycle.combine = {**DEFAULT_COMBINE, **(cfg.lifecycle.combine or {})}  # as the loader leaves it
        # what the file said, before any change from the UI
        self.file = {k: copy.deepcopy(getattr(getattr(cfg, k[0]), k[1])) for k in EDITABLE}
        self.problems: list[str] = []  # stored changes the current file makes invalid
        self.skipped: set[tuple[str, str]] = set()

    def _rows(self) -> dict[tuple[str, str], tuple[Any, float, str | None]]:
        with self.lock:
            rows = self.conn.execute("SELECT section, key, value, changed, changed_by FROM settings").fetchall()
        return {(s, k): (json.loads(v), at, by) for s, k, v, at, by in rows}

    def apply(self) -> None:
        """At startup: put the stored changes on top of the file's settings. One that
        no longer fits (the file changed, or the setting went) is skipped and listed
        in self.problems instead of stopping trawlerr."""
        from .config import validate

        self.problems, self.skipped = [], set()
        for key, (value, _at, _by) in self._rows().items():
            if key not in EDITABLE:
                self.problems.append(f"{key[0]}.{key[1]}: no longer changeable in the UI (ignored)")
                continue
            trial = copy.deepcopy(self.cfg)
            try:
                setattr(getattr(trial, key[0]), key[1], _decode(key, value))
                validate(trial)
            except ValueError as e:
                self.problems.append(f"{key[0]}.{key[1]}: {e} (ignored)")
                self.skipped.add(key)
                continue
            setattr(getattr(self.cfg, key[0]), key[1], getattr(getattr(trial, key[0]), key[1]))

    def set(self, section: str, key: str, value: Any, by: str | None) -> Any:
        """Change one setting (checked like the file); returns the value in effect."""
        from .config import validate

        if (section, key) not in EDITABLE:
            raise ValueError(f"{section}.{key} can't be changed in the UI (edit trawlerr.toml)")
        trial = copy.deepcopy(self.cfg)
        setattr(getattr(trial, section), key, _decode((section, key), value))
        validate(trial)  # ValueError says what's wrong
        value = getattr(getattr(trial, section), key)  # as normalised (combine gets its defaults)
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO settings VALUES (?, ?, ?, ?, ?)",
                (section, key, json.dumps(_encode((section, key), value)), self.now(), by),
            )
            setattr(getattr(self.cfg, section), key, value)
        self.skipped.discard((section, key))
        self.problems = [p for p in self.problems if not p.startswith(f"{section}.{key}:")]
        return _encode((section, key), value)

    def reset(self, section: str, key: str) -> Any:
        """Back to what the file says; returns that value."""
        if (section, key) not in EDITABLE:
            raise ValueError(f"{section}.{key} isn't changeable in the UI")
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM settings WHERE section = ? AND key = ?", (section, key))
            setattr(getattr(self.cfg, section), key, copy.deepcopy(self.file[(section, key)]))
        self.skipped.discard((section, key))
        self.problems = [p for p in self.problems if not p.startswith(f"{section}.{key}:")]
        return _encode((section, key), self.file[(section, key)])

    def view(self) -> list[dict[str, Any]]:
        """Every changeable setting: in effect, the file's value, where it comes from."""
        rows = self._rows()
        out = []
        for (section, key), how in EDITABLE.items():
            stored = rows.get((section, key))
            out.append(
                {
                    "section": section,
                    "key": key,
                    **how,
                    "value": _encode((section, key), getattr(getattr(self.cfg, section), key)),
                    "file": _encode((section, key), self.file[(section, key)]),
                    # ui: changed here and in effect; ignored: changed here, but invalid now
                    "source": ("ignored" if (section, key) in self.skipped else "ui") if stored else "file",
                    "changed": stored[1] if stored else None,
                    "changed_by": stored[2] if stored else None,
                }
            )
        return out
