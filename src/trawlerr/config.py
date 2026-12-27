"""trawlerr's configuration: one TOML file, and the environment over it: any setting as
TRAWLERR__SECTION__KEY (two underscores, as the *arr apps have it), and shorter names for
the keys."""

import math
import os
import tomllib
from dataclasses import dataclass, field

DEFAULT_PATH = "/config/trawlerr.toml"


@dataclass
class Server:
    host: str = "0.0.0.0"
    port: int = 7979
    api_key: str = ""  # the admin key: everything
    fetch_api_key: str = ""  # for bots: read, ask for tracks, answer reviews; nothing else
    database: str = "/config/trawlerr.db"


@dataclass
class Slskd:
    url: str = "http://slskd:5030"
    api_key: str = ""
    downloads_dir: str = "/storage/music/downloads/soulseek"
    search_timeout_s: int = 15
    search_interval_s: float = 7.0  # the Soulseek server turns away who searches too often


@dataclass
class Library:
    backend: str = "musefs"  # or "folder"
    loose_dir: str = ""  # folder: where fetched songs go, a library of its own in Navidrome
    # musefs: its binary, and the store fetched songs are registered in
    musefs_binary: str = "/usr/local/bin/musefs"
    loose_db: str = "/opt/appdata/musefs/loose.db"
    # musefs: other stores that count as "already in the library" (read-only).
    other_dbs: list = field(default_factory=lambda: ["/opt/appdata/musefs/library.db"])


@dataclass
class Navidrome:
    url: str = "http://navidrome:4533"
    api_key: str = ""
    scan_wait_s: int = 300


@dataclass
class MusicBrainz:
    url: str = "https://musicbrainz.org"
    contact: str = ""  # goes into the User-Agent, as MusicBrainz asks
    interval_s: float = 1.1


@dataclass
class Acquire:
    max_parallel: int = 3
    track_timeout_s: int = 1800
    start_timeout_s: int = 120
    duration_tolerance_s: float = 3.0
    max_candidates: int = 8
    offline_wait_s: int = 6 * 3600  # how long a track waits for slskd to log in to Soulseek again
    # how long a track waits for a review answer, unless the request says otherwise,
    # and the longest any request may ask for
    review_window_s: int = 3600
    review_window_max_s: int = 7 * 86400
    # how long the last file left may wait in its uploader's queue (set aside, checked
    # every minute), unless the request says otherwise, and the longest it may ask for
    queue_wait_s: int = 48 * 3600
    queue_wait_max_s: int = 7 * 86400
    # finished tracks that brought nothing (not found, failed, cancelled ...) are
    # forgotten after this many days; fetched ones are kept (0 = keep everything)
    keep_history_days: int = 180


@dataclass
class Lifecycle:
    """Reading what users think of tracks, and what to do about it (see policy.py)."""

    signals_every_s: int = 3600  # how often stars, ratings, plays and playlists are read
    loose_library: str = "Loose tracks"  # the Navidrome library over the loose store
    read_libraries: list = field(default_factory=list)  # libraries signals are read from ([] = the judged ones)
    judge_libraries: list = field(default_factory=lambda: ["Loose tracks"])  # judged and reported
    playlist_active_days: int = 30  # a playlist with a play this recent is active
    combine: dict = field(default_factory=dict)  # per verdict: any / all / never (defaults in policy.py)
    rules: list = field(default_factory=list)  # [[lifecycle.rules]] (defaults in policy.py)


@dataclass
class LidarrCfg:
    """Lidarr, for album upgrades (leave url empty to only collect requests)."""

    url: str = ""
    api_key: str = ""
    root_folder: str = ""  # a root folder path ("" = Lidarr's first)
    quality_profile: str = ""  # by name ("" = the root folder's default)
    metadata_profile: str = ""  # by name ("" = the root folder's default)


@dataclass
class Gate:
    """The tracker gate: album upgrades held for the admin (see gate.py). Album
    requests go to the private trackers on the admin's account: their rules forbid
    sharing an account, and too many downloads can hurt the account's ratio, so be
    careful loosening these."""

    hold: str = "all"  # all / others (requests the admin's signals didn't trigger) / none
    hold_flagged: bool = True  # a live or compilation pick always waits, whatever `hold` says
    admin: str = ""  # the tracker account holder ("" = the first user)
    per_day: int = 5  # most albums sent to Lidarr in 24 hours (0 = no cap)
    per_week: int = 25  # most in 7 days (0 = no cap)
    size_per_day_gb: float = 15.0  # nothing more goes once albums grabbed in 24 hours reach this (0 = no budget)
    size_per_week_gb: float = 60.0  # likewise for 7 days
    search_timeout_days: int = 14  # give up on an album nothing was found for
    poll_minutes: int = 5  # how often requests sent to Lidarr are followed (and approved ones sent)
    loose_after_upgrade: str = "propose"  # the loose copy once the album is in: propose / remove / keep


@dataclass
class Web:
    """The web UI, served on the API's port. The password is set with
    `trawlerr set-password` (kept hashed in trawlerr's database, not here)."""

    enabled: bool = True
    local_no_auth: bool = False  # no sign-in from local (private) addresses, like the *arr apps' option
    session_days: int = 30


@dataclass
class User:
    """A Navidrome user whose stars, ratings and plays count. With none listed, the
    user [navidrome].api_key belongs to is the only one."""

    name: str = ""
    navidrome_api_key: str = ""
    rules: list = field(default_factory=list)  # their own rules, replacing [[lifecycle.rules]]


@dataclass
class Config:
    server: Server = field(default_factory=Server)
    slskd: Slskd = field(default_factory=Slskd)
    library: Library = field(default_factory=Library)
    navidrome: Navidrome = field(default_factory=Navidrome)
    musicbrainz: MusicBrainz = field(default_factory=MusicBrainz)
    acquire: Acquire = field(default_factory=Acquire)
    lifecycle: Lifecycle = field(default_factory=Lifecycle)
    lidarr: LidarrCfg = field(default_factory=LidarrCfg)
    gate: Gate = field(default_factory=Gate)
    web: Web = field(default_factory=Web)
    users: list = field(default_factory=list)  # [[users]]: User


SECRETS_FROM_ENV = {
    ("server", "api_key"): "TRAWLERR_API_KEY",
    ("server", "fetch_api_key"): "TRAWLERR_FETCH_API_KEY",
    ("slskd", "api_key"): "TRAWLERR_SLSKD_API_KEY",
    ("navidrome", "api_key"): "TRAWLERR_NAVIDROME_API_KEY",
    ("lidarr", "api_key"): "TRAWLERR_LIDARR_API_KEY",
}


def load(path=None):
    path = path or os.environ.get("TRAWLERR_CONFIG", DEFAULT_PATH)
    raw = {}
    if os.path.exists(path):
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    cfg = Config()
    from .policy import DEFAULT_RULES, parse_rules

    for i, u in enumerate(raw.pop("users", [])):
        unknown = set(u) - {"name", "navidrome_api_key", "rules"}
        if unknown or not u.get("name"):
            raise ValueError(f"[[users]] entry {i + 1} in {path}: needs a name; unknown {sorted(unknown)}")
        rules = parse_rules(u.get("rules") or [], f"users {u['name']!r}")
        cfg.users.append(User(u["name"], u.get("navidrome_api_key", ""), rules))
    for section, values in raw.items():
        target = getattr(cfg, section, None)
        if target is None:
            raise ValueError(f"unknown config section [{section}] in {path}")
        for key, value in values.items():
            if not hasattr(target, key):
                raise ValueError(f"unknown setting {section}.{key} in {path}")
            check_type(f"{section}.{key}", getattr(target, key), value)
            setattr(target, key, value)
    from_environment(cfg)
    lc = cfg.lifecycle
    lc.rules = parse_rules(lc.rules, "[[lifecycle.rules]]") if lc.rules else list(DEFAULT_RULES)
    validate(cfg)
    for (section, key), env in SECRETS_FROM_ENV.items():
        if os.environ.get(env):
            setattr(getattr(cfg, section), key, os.environ[env])
    return cfg


def from_environment(cfg, env=None):
    """TRAWLERR__LIBRARY__BACKEND=folder is [library] backend. An empty one isn't set."""
    for name, text in sorted((os.environ if env is None else env).items()):
        parts = name.split("__")
        if parts[0].upper() != "TRAWLERR" or len(parts) == 1 or not text.strip():
            continue
        section, key = [p.lower() for p in parts[1:]] if len(parts) == 3 else ("", "")
        target = getattr(cfg, section, None) if section != "users" else None
        if target is None or not hasattr(target, key):
            raise ValueError(f"{name}: there's no such setting (TRAWLERR__SECTION__KEY, such as TRAWLERR__SLSKD__URL)")
        default = getattr(target, key)
        if isinstance(default, dict) or (section, key) == ("lifecycle", "rules"):
            raise ValueError(f"{name}: this one can only be set in the config file")
        value = parse(text.strip(), default)
        check_type(name, default, value)
        setattr(target, key, value)


def parse(text, default):
    """A setting's text as the kind of value its default is, or as it is if it can't be."""
    if isinstance(default, bool):
        return {"true": True, "false": False}.get(text.lower(), text)
    if isinstance(default, list):
        return [x.strip() for x in text.split(",") if x.strip()]
    if isinstance(default, (int, float)):
        for kind in (int, float):
            try:
                return kind(text)
            except ValueError:
                pass
    return text


def check_type(name, default, value):
    """A setting must be the kind of value its default is: `local_no_auth = "false"`
    is a text, and any text would count as true."""
    kinds = {bool: "true or false", int: "a whole number", float: "a number", str: "a text", list: "a list"}
    fits = {
        bool: isinstance(value, bool),
        int: isinstance(value, int) and not isinstance(value, bool),
        float: isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value),
        str: isinstance(value, str),
        list: isinstance(value, list),
        dict: isinstance(value, dict),
    }
    if not fits.get(type(default), True):
        raise ValueError(f"{name} must be {kinds.get(type(default), 'a table')} (not {value!r})")


def _whole(value, least=0):
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def validate(cfg: "Config") -> None:
    """Check the settings that have a fixed form; raises ValueError naming the first
    one that's wrong (a ValueError for wrong types too: callers turn it into "400:
    this is what's wrong"). Used for the file and for changes made in the web UI."""
    from .policy import COMBINE, DEFAULT_COMBINE

    lc = cfg.lifecycle
    if not isinstance(lc.combine, dict):
        raise ValueError("lifecycle.combine must be a table of verdict = any / all / never")  # noqa: TRY004
    for verdict, how in lc.combine.items():
        if verdict not in DEFAULT_COMBINE or how not in COMBINE:
            raise ValueError(f"lifecycle.combine: {verdict} = {how!r}? (upgrade/keep/purge = any/all/never)")
    lc.combine = {**DEFAULT_COMBINE, **lc.combine}
    if cfg.library.backend not in ("folder", "musefs"):
        raise ValueError(f"library.backend = {cfg.library.backend!r}? (folder / musefs)")
    g = cfg.gate
    if g.hold not in ("all", "others", "none"):
        raise ValueError(f"gate.hold = {g.hold!r}? (all / others / none)")
    if g.loose_after_upgrade not in ("propose", "remove", "keep"):
        raise ValueError(f"gate.loose_after_upgrade = {g.loose_after_upgrade!r}? (propose / remove / keep)")
    for k in ("per_day", "per_week", "search_timeout_days", "poll_minutes"):
        if not _whole(getattr(g, k)):
            raise ValueError(f"gate.{k} must be a whole number, 0 or more")
    for k in ("size_per_day_gb", "size_per_week_gb"):
        v = getattr(g, k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0:
            raise ValueError(f"gate.{k} must be a number of gigabytes, 0 or more")
    a = cfg.acquire
    for k in ("max_parallel", "track_timeout_s", "start_timeout_s", "max_candidates", "review_window_s"):
        if not _whole(getattr(a, k), 1):
            raise ValueError(f"acquire.{k} must be a whole number, 1 or more")
    if not isinstance(cfg.web.session_days, int) or cfg.web.session_days < 1:
        raise ValueError("web.session_days must be a whole number, 1 or more")
    if not _whole(lc.signals_every_s, 300):
        raise ValueError("lifecycle.signals_every_s must be a whole number of seconds, 300 or more")
    if not _whole(lc.playlist_active_days, 1):
        raise ValueError("lifecycle.playlist_active_days must be a whole number, 1 or more")
    for k in ("read_libraries", "judge_libraries"):
        v = getattr(lc, k)
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            raise ValueError(f"lifecycle.{k} must be a list of library names")
    if not lc.judge_libraries:
        raise ValueError("lifecycle.judge_libraries needs at least one library")
    if not isinstance(g.hold_flagged, bool):
        raise ValueError("gate.hold_flagged must be true or false")  # noqa: TRY004
    if not isinstance(g.admin, str):
        raise ValueError("gate.admin must be a user name (or empty for the first user)")  # noqa: TRY004
    if g.admin and cfg.users and g.admin not in {u.name for u in cfg.users}:
        raise ValueError(f"gate.admin: no user {g.admin!r}")


def problems(cfg):
    """Settings that must be filled in before the service can do its job."""
    out = []
    if len(cfg.server.api_key) < 16:
        out.append("server.api_key must be set (16+ characters)")
    if cfg.server.fetch_api_key and len(cfg.server.fetch_api_key) < 16:
        out.append("server.fetch_api_key must be 16+ characters (or empty)")
    if cfg.server.fetch_api_key and cfg.server.fetch_api_key == cfg.server.api_key:
        out.append("server.fetch_api_key must differ from server.api_key")
    if cfg.library.backend == "folder":
        folder, downloads = cfg.library.loose_dir, os.path.realpath(cfg.slskd.downloads_dir)
        if not folder:
            out.append("library.loose_dir must be set (the folder fetched songs go to)")
        elif not os.path.isdir(folder):
            out.append(f"library.loose_dir: there's no folder {folder} (is it mounted in the container?)")
        elif not os.access(folder, os.W_OK | os.X_OK):
            out.append(f"library.loose_dir: trawlerr (user {os.getuid()}) can't write to {folder}")
        elif os.path.commonpath([os.path.realpath(folder), downloads]) in (os.path.realpath(folder), downloads):
            out.append("library.loose_dir and slskd.downloads_dir must be separate folders")
    if not cfg.slskd.api_key:
        out.append("slskd.api_key must be set")
    if not cfg.navidrome.api_key:
        out.append("navidrome.api_key must be set")
    for u in cfg.users:
        if not u.navidrome_api_key:
            out.append(f"users {u.name!r}: navidrome_api_key must be set")
    if cfg.lidarr.url and not cfg.lidarr.api_key:
        out.append("lidarr.api_key must be set (or leave lidarr.url empty)")
    if not cfg.musicbrainz.contact:
        out.append("musicbrainz.contact must be set (an email or URL for the User-Agent)")
    return out
