"""trawlerr's configuration: one TOML file, with secrets also accepted from the environment."""

import os
import tomllib
from dataclasses import dataclass, field

DEFAULT_PATH = "/config/trawlerr.toml"


@dataclass
class Server:
    host: str = "0.0.0.0"
    port: int = 7979
    api_key: str = ""
    database: str = "/config/trawlerr.db"


@dataclass
class Slskd:
    url: str = "http://slskd:5030"
    api_key: str = ""
    downloads_dir: str = "/storage/music/downloads/soulseek"
    search_timeout_s: int = 15
    search_interval_s: float = 5.0


@dataclass
class Library:
    backend: str = "musefs"
    musefs_binary: str = "/usr/local/bin/musefs"
    loose_db: str = "/opt/appdata/musefs/loose.db"
    # Other stores that count as "already in the library" (read-only).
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
    # how long a track waits for a review answer, unless the request says otherwise,
    # and the longest any request may ask for
    review_window_s: int = 3600
    review_window_max_s: int = 7 * 86400
    # how long the last file left may wait in its uploader's queue (set aside, checked
    # every minute), unless the request says otherwise, and the longest it may ask for
    queue_wait_s: int = 48 * 3600
    queue_wait_max_s: int = 7 * 86400


@dataclass
class Lifecycle:
    """Reading what users think of tracks, and proposing loose tracks to remove."""

    signals_every_s: int = 3600  # how often stars, ratings, plays and playlists are read
    loose_library: str = "Loose tracks"  # the Navidrome library over the loose store
    dislike_rating: int = 1  # rated this or lower by anyone: disliked
    like_rating: int = 4  # rated this or higher (or starred) by anyone: liked, never proposed
    unplayed_days: int = 60  # in the library this long, never played, in no playlist: proposed


@dataclass
class User:
    """A Navidrome user whose stars, ratings and plays count. With none listed, the
    user [navidrome].api_key belongs to is the only one."""

    name: str = ""
    navidrome_api_key: str = ""


@dataclass
class Config:
    server: Server = field(default_factory=Server)
    slskd: Slskd = field(default_factory=Slskd)
    library: Library = field(default_factory=Library)
    navidrome: Navidrome = field(default_factory=Navidrome)
    musicbrainz: MusicBrainz = field(default_factory=MusicBrainz)
    acquire: Acquire = field(default_factory=Acquire)
    lifecycle: Lifecycle = field(default_factory=Lifecycle)
    users: list = field(default_factory=list)  # [[users]]: User


SECRETS_FROM_ENV = {
    ("server", "api_key"): "TRAWLERR_API_KEY",
    ("slskd", "api_key"): "TRAWLERR_SLSKD_API_KEY",
    ("navidrome", "api_key"): "TRAWLERR_NAVIDROME_API_KEY",
}


def load(path=None):
    path = path or os.environ.get("TRAWLERR_CONFIG", DEFAULT_PATH)
    raw = {}
    if os.path.exists(path):
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    cfg = Config()
    for i, u in enumerate(raw.pop("users", [])):
        unknown = set(u) - {"name", "navidrome_api_key"}
        if unknown or not u.get("name"):
            raise ValueError(f"[[users]] entry {i + 1} in {path}: needs a name; unknown {sorted(unknown)}")
        cfg.users.append(User(u["name"], u.get("navidrome_api_key", "")))
    for section, values in raw.items():
        target = getattr(cfg, section, None)
        if target is None:
            raise ValueError(f"unknown config section [{section}] in {path}")
        for key, value in values.items():
            if not hasattr(target, key):
                raise ValueError(f"unknown setting {section}.{key} in {path}")
            setattr(target, key, value)
    for (section, key), env in SECRETS_FROM_ENV.items():
        if os.environ.get(env):
            setattr(getattr(cfg, section), key, os.environ[env])
    return cfg


def problems(cfg):
    """Settings that must be filled in before the service can do its job."""
    out = []
    if len(cfg.server.api_key) < 16:
        out.append("server.api_key must be set (16+ characters)")
    if not cfg.slskd.api_key:
        out.append("slskd.api_key must be set")
    if not cfg.navidrome.api_key:
        out.append("navidrome.api_key must be set")
    for u in cfg.users:
        if not u.navidrome_api_key:
            out.append(f"users {u.name!r}: navidrome_api_key must be set")
    if not cfg.musicbrainz.contact:
        out.append("musicbrainz.contact must be set (an email or URL for the User-Agent)")
    return out
