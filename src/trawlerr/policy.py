"""The lifecycle policy: what each user's signals say about a track, and what all
users together decide.

Per user, rules are checked in order and the first whose conditions all hold gives
that user's verdict on the track:

    upgrade  worth fetching the whole album (implies keep)
    keep     don't remove
    purge    remove it, as far as this user is concerned
    block    purge, and don't fetch it again for this user
    none     no opinion (also when no rule matches)

Then, per verdict, the users who can see the track are combined: by default keep
and upgrade win if any user says so, purge needs every one of them (block counts
as purge), and blocks are kept per user, never combined. The rules are data (the
config's [[lifecycle.rules]], or a user's own), so a future settings page can show
and edit them as a matrix."""

from dataclasses import dataclass, field

DAY = 86400
VERDICTS = ("upgrade", "keep", "purge", "block", "none")
COMBINE = ("any", "all", "never")
PLAYLIST = ("any", "active", "none", "no_active")

# condition -> (type, what it means), the vocabulary rules are written in
CONDITIONS = {
    "starred": (bool, "starred (true) or not (false)"),
    "rating_min": (int, "rated at least this (unrated never matches)"),
    "rating_max": (int, "rated, and at most this (unrated never matches)"),
    "unrated": (bool, "has no rating (true) or has one (false)"),
    "plays_min": (int, "played at least this many times"),
    "plays_max": (int, "played at most this many times"),
    "never_played": (bool, "never played (true) or played (false)"),
    "days_added_min": (int, "in the library at least this many days"),
    "days_added_max": (int, "in the library at most this many days"),
    "days_since_played_min": (int, "last played at least this many days ago (never played doesn't match)"),
    "in_playlist": (
        str,
        "any / active / none / no_active: in any playlist, in one played lately, in none, in no active one",
    ),
}


@dataclass
class Rule:
    when: dict
    then: str
    name: str = ""  # shown in reports; defaults to a description of `when`

    def label(self):
        return self.name or ", ".join(f"{k}={v}" for k, v in self.when.items()) or "always"


@dataclass
class View:
    """One user's signals on one track."""

    rating: int = 0
    starred: bool = False
    plays: int = 0
    last_played: float | None = None
    added: float | None = None
    playlists: int = 0  # playlists of theirs it's in
    active_playlists: int = 0  # of those, played lately


# what the owner chose (2026-12-20); a starting point, not a fixed behaviour. A low
# rating comes before plays and playlists: it's an explicit opinion
DEFAULT_RULES = [
    Rule({"starred": True}, "upgrade", "starred"),
    Rule({"rating_min": 4}, "upgrade", "rated 4 or 5"),
    Rule({"rating_max": 1}, "block", "rated 1"),
    Rule({"rating_max": 2}, "purge", "rated 2"),  # remove, but may be fetched again
    Rule({"plays_min": 5}, "upgrade", "played 5+ times"),
    Rule({"in_playlist": "active"}, "keep", "in a playlist played lately"),
    Rule({"plays_min": 1}, "keep", "played"),
    Rule({"never_played": True, "days_added_min": 60}, "purge", "never played in 60 days"),
]
DEFAULT_COMBINE = {"upgrade": "any", "keep": "any", "purge": "all"}


@dataclass
class Policy:
    rules: list = field(default_factory=lambda: list(DEFAULT_RULES))
    combine: dict = field(default_factory=lambda: dict(DEFAULT_COMBINE))
    playlist_active_days: int = 30  # a playlist with a play this recent is active

    def verdict(self, v, now):
        """(verdict, rule label) for one user's view."""
        for rule in self.rules:
            if all(holds(k, want, v, now) for k, want in rule.when.items()):
                return rule.then, rule.label()
        return "none", ""


def holds(cond, want, v, now):
    age = (now - v.added) / DAY if v.added else None
    since = (now - v.last_played) / DAY if v.last_played else None
    match cond:
        case "starred":
            return v.starred == want
        case "rating_min":
            return v.rating > 0 and v.rating >= want
        case "rating_max":
            return 0 < v.rating <= want
        case "unrated":
            return (v.rating == 0) == want
        case "plays_min":
            return v.plays >= want
        case "plays_max":
            return v.plays <= want
        case "never_played":
            return (v.plays == 0) == want
        case "days_added_min":
            return age is not None and age >= want
        case "days_added_max":
            return age is not None and age <= want
        case "days_since_played_min":
            return since is not None and since >= want
        case "in_playlist":
            return {
                "any": v.playlists > 0,
                "active": v.active_playlists > 0,
                "none": v.playlists == 0,
                "no_active": v.active_playlists == 0,
            }[want]
    raise ValueError(f"unknown condition {cond!r}")


def combine(policy, verdicts):
    """{user: verdict} of the users who can see a track -> what happens to it:
    {"upgrade": bool, "keep": bool, "purge": bool, "blocked_for": [users]}."""
    said = list(verdicts.values())

    def decided(action, members):
        how = policy.combine.get(action, "never")
        hits = [v in members for v in said]
        if how == "any":
            return any(hits)
        if how == "all":
            return bool(hits) and all(hits)
        return False

    upgrade = decided("upgrade", {"upgrade"})
    keep = upgrade or decided("keep", {"keep", "upgrade"})
    purge = not keep and decided("purge", {"purge", "block"})
    return {
        "upgrade": upgrade,
        "keep": keep,
        "purge": purge,
        "blocked_for": sorted(u for u, v in verdicts.items() if v == "block"),
    }


def parse_rules(raw, where):
    """[[lifecycle.rules]] (or a user's rules) from the config -> [Rule]."""
    rules = []
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict) or set(r) - {"when", "then", "name"} or "then" not in r:
            raise ValueError(f"{where} rule {i}: needs `then`, optionally `when` and `name`")
        when = r.get("when") or {}
        if not isinstance(when, dict) or not isinstance(r.get("name", ""), str):
            raise ValueError(f"{where} rule {i}: `when` is a table of conditions, `name` a text")  # noqa: TRY004
        for k, val in when.items():
            if k not in CONDITIONS:
                raise ValueError(f"{where} rule {i}: unknown condition {k!r} (known: {', '.join(CONDITIONS)})")
            typ = CONDITIONS[k][0]
            if not isinstance(val, typ) or (typ is int and isinstance(val, bool)):
                raise ValueError(f"{where} rule {i}: {k} should be {typ.__name__}")
            if k == "in_playlist" and val not in PLAYLIST:
                raise ValueError(f"{where} rule {i}: in_playlist is one of {', '.join(PLAYLIST)}")
        if r["then"] not in VERDICTS:
            raise ValueError(f"{where} rule {i}: then is one of {', '.join(VERDICTS)}")
        rules.append(Rule(dict(when), r["then"], r.get("name", "")))
    return rules


def describe(policy):
    """The policy as data, e.g. for a settings page."""
    return {
        "rules": [{"name": r.label(), "when": r.when, "then": r.then} for r in policy.rules],
        "combine": policy.combine,
        "playlist_active_days": policy.playlist_active_days,
        "conditions": {k: d for k, (_, d) in CONDITIONS.items()},
        "verdicts": list(VERDICTS),
    }
