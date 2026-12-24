"""Signals from Navidrome, the lifecycle policy, and the cleanup report (fake Navidrome)."""

import pytest

from trawlerr.config import Config, User
from trawlerr.lifecycle import DAY, Lifecycle, track_id
from trawlerr.navidrome import Navidrome
from trawlerr.policy import Policy, Rule, View, combine, parse_rules

NOW = 1_800_000_000.0


def iso(ts):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def song(sid, title, days_old, artist="Example Band", **user):
    return {"id": sid, "title": title, "artist": artist, "created": iso(NOW - days_old * DAY), **user}


class FakeNav:
    """One server; each API key sees the same songs with its own plays and ratings."""

    def __init__(self, libraries, per_user, playlists, names, hidden=None):
        self.libraries_, self.per_user, self.playlists_, self.names = libraries, per_user, playlists, names
        self.hidden = hidden if hidden is not None else {}
        self.key, self.scans, self.fail = "owner-key", 0, set()

    def as_user(self, key):
        other = FakeNav(self.libraries_, self.per_user, self.playlists_, self.names, self.hidden)
        other.key, other.fail = key, self.fail
        return other

    def username(self):
        return self.names[self.key]

    def libraries(self):
        if self.key in self.fail:
            raise RuntimeError("Navidrome getMusicFolders failed: wrong key")
        hidden = self.hidden.get(self.key, set())
        return [{"id": i, "name": n} for i, (n, _) in enumerate(self.libraries_, 1) if n not in hidden]

    def songs(self, library_id):
        _, songs = self.libraries_[library_id - 1]
        mine = self.per_user.get(self.key, {})
        return [{**s, **mine.get(s["id"], {})} for s in songs]

    def playlists(self):
        return self.playlists_.get(self.key, [])

    def marks(self, song_id):
        mine = self.per_user.get(self.key, {}).get(song_id, {})
        return bool(mine.get("starred")), mine.get("userRating", 0)

    def mark(self, song_id, starred=False, rating=0):
        mine = self.per_user.setdefault(self.key, {}).setdefault(song_id, {})
        mine |= ({"starred": "now"} if starred else {}) | ({"userRating": rating} if rating else {})

    def replace_playlist(self, playlist_id, songs):
        for p in self.playlists_.get(self.key, []):
            if p["id"] == playlist_id:
                p["songs"] = list(songs)

    def scan(self):
        self.scans += 1


class FakeLibrary:
    def __init__(self, tracks):
        self.tracks, self.unregistered = tracks, []

    def loose_tracks(self):
        return [dict(t) for t in self.tracks if t["path"] not in self.unregistered]

    def unregister(self, path):
        self.unregistered.append(path)


class FakeJobs:
    def __init__(self, known):
        self.known = known

    def song_ids_by_path(self):
        return self.known

    def forget_path(self, path):
        self.known.pop(path, None)


def loose(path, title, artist="Example Band", mbid=""):
    return {"path": path, "title": title, "artist": artist, "mbid": mbid}


@pytest.fixture
def world(tmp_path):
    loose_songs = [
        song("s1", "Night Drive", 90),  # me: rated 1
        song("s2", "Day Drive", 90),  # me: rated 1; guest: starred
        song("s3", "Old Silence", 90),  # never played; only in a playlist nobody plays
        song("s4", "Old Silence (Listed)", 90),  # never played, but in a playlist played lately
        song("s5", "New Silence", 5),  # never played, but new
        song("s6", "Played Once", 90),  # played
        song("s7", "Twin", 90),  # two copies with the same tags
        song("s8", "Twin", 90),
        song("s9", "Renamed In Navidrome", 90, "Other Artist"),  # guest: rated 1; matched by fetch-time ID
    ]
    main_songs = [song("m1", "Night Drive", 900, playCount=3), song("m2", "Forgotten", 900)]
    per_user = {
        "me-key": {"s1": {"userRating": 1}, "s2": {"userRating": 1}, "s6": {"playCount": 2, "played": iso(NOW)}},
        "guest-key": {
            "s2": {"starred": iso(NOW - DAY)},
            "s9": {"userRating": 1},
            "s6": {"playCount": 1, "played": iso(NOW - 2 * DAY)},
        },
    }
    playlists = {
        "guest-key": [
            {"id": "p1", "name": "Quiet", "songs": ["s4", "s6"]},  # s6 played lately: active
            {"id": "p2", "name": "Stale", "songs": ["s3"]},
        ]
    }
    nav = FakeNav(
        [("Music", main_songs), ("Loose tracks", loose_songs)],
        per_user,
        playlists,
        {"me-key": "me", "guest-key": "guest", "owner-key": "me"},
    )
    lib = FakeLibrary(
        [
            loose("/dl/1.mp3", "Night Drive"),
            loose("/dl/2.mp3", "Day Drive"),
            loose("/dl/3.mp3", "Old Silence"),
            loose("/dl/4.mp3", "Old Silence (Listed)"),
            loose("/dl/5.mp3", "New Silence"),
            loose("/dl/6.mp3", "Played Once"),
            loose("/dl/7a.mp3", "Twin"),
            loose("/dl/7b.mp3", "Twin"),
            loose("/dl/9.mp3", "Renamed", "Somebody"),  # store tags differ from Navidrome's
            loose("/dl/10.mp3", "Not Scanned Yet"),
        ]
    )
    cfg = Config()
    cfg.users = [User("me", "me-key"), User("guest", "guest-key")]
    lc = Lifecycle(cfg, nav, lib, FakeJobs({"/dl/9.mp3": "s9"}), str(tmp_path / "t.db"), now=lambda: NOW)
    return lc, nav, lib, cfg


def titles(items):
    return sorted(t["title"] for t in items)


def test_default_policy_with_two_users(world):
    lc, _, _, _ = world
    assert lc.decide()["note"] == "no signals read from Navidrome yet"
    summary = lc.sync()
    # only the judged library is read per user (the main library's songs once, for upgrades)
    assert summary["me"] == {"songs": 9, "with_signals": 3, "playlists": 0}
    assert summary["guest"] == {"songs": 9, "with_signals": 3, "playlists": 2}

    r = lc.decide()
    # purge needs everyone: block or purge from each user
    assert titles(r["purge"]) == ["Night Drive", "Old Silence", "Renamed"]
    night = next(t for t in r["purge"] if t["title"] == "Night Drive")
    assert night["verdicts"] == {
        "me": {"verdict": "block", "rule": "rated 1"},
        "guest": {"verdict": "purge", "rule": "never played in 60 days"},
    }
    # one user's star outweighs the other's dislike (which still blocks it for them)
    assert titles(r["upgrade"]) == ["Day Drive"]
    blocked = {t["title"]: t["decision"]["blocked_for"] for t in r["blocked"]}
    assert blocked == {"Night Drive": ["me"], "Day Drive": ["me"], "Renamed": ["guest"]}
    # in a playlist played lately (kept); played (kept); new (no verdict yet)
    assert r["kept"] == 2 and r["undecided"] == 1
    assert {t["path"]: t["why"] for t in r["unjudged"]} == {"/dl/10.mp3": "not in Navidrome (yet)"}
    # two copies with the same tags, nobody's touched either: one can go
    dups = {t["path"]: t["duplicate"] for t in r["duplicates"]}
    assert dups == {"/dl/7a.mp3": "kept", "/dl/7b.mp3": "removable"}
    # the main library isn't judged unless asked
    assert all(t["library"] == "Loose tracks" for t in r["purge"] + r["upgrade"])

    blocks = {(b["user"], b["title"]) for b in lc.blocks()}
    # by the loose store's own tags: what a request for it would be checked against
    assert blocks == {("me", "night drive"), ("me", "day drive"), ("guest", "renamed")}


def test_a_changed_rating_lifts_the_block(world):
    lc, nav, _, _ = world
    lc.sync()
    nav.per_user["me-key"]["s1"] = {"userRating": 5}
    lc.sync()
    assert ("me", "night drive") not in {(b["user"], b["title"]) for b in lc.blocks()}
    assert "Night Drive" in titles(lc.decide()["upgrade"])


def test_remove_takes_only_current_purges_of_loose_tracks(world):
    lc, nav, lib, cfg = world
    cfg.lifecycle.judge_libraries = ["Loose tracks", "Music"]
    lc.sync()
    r = lc.decide()
    forgotten = next(t for t in r["purge"] if t["title"] == "Forgotten")  # main library, judged
    assert forgotten["path"] is None and forgotten["library"] == "Music"
    night = track_id("/dl/1.mp3")
    out = lc.remove([night, track_id("/dl/6.mp3"), forgotten["id"], "nonsense"])
    assert [t["title"] for t in out["removed"]] == ["Night Drive"]
    assert "only loose tracks can be removed" in out["refused"][forgotten["id"]]
    assert set(out["refused"]) == {track_id("/dl/6.mp3"), forgotten["id"], "nonsense"}
    assert lib.unregistered == ["/dl/1.mp3"] and nav.scans == 1
    assert lc.removed()[0]["reason"] == "me: rated 1; guest: never played in 60 days"
    assert lc.remove([night])["refused"]  # gone now
    # its block outlives the file, so it can be kept from coming back; a kept copy of
    # the same song in the main library (played) doesn't lift it
    assert ("me", "night drive") in {(b["user"], b["title"]) for b in lc.blocks()}


def test_a_user_who_cant_see_the_library_has_no_say(world):
    lc, nav, _, _ = world
    nav.hidden["guest-key"] = {"Loose tracks"}
    lc.sync()
    r = lc.decide()
    # Day Drive: only my dislike counts now
    assert "Day Drive" in titles(r["purge"]) and not r["upgrade"]


def test_a_users_own_rules(world):
    lc, _, _, cfg = world
    cfg.users[1].rules = [Rule({}, "keep", "keeps everything")]
    lc.sync()
    r = lc.decide()
    assert r["purge"] == []  # the guest keeps everything they can see
    assert lc.describe()["users"]["guest"] == [{"name": "keeps everything", "when": {}, "then": "keep"}]


def test_nothing_is_purged_while_a_users_signals_are_missing(world):
    lc, nav, _, _ = world
    nav.fail.add("guest-key")
    out = lc.sync()
    assert "error" in out["guest"] and out["me"]["songs"] == 9
    r = lc.decide()
    assert r["purge"] == [] and r["waiting_for"] == ["guest"]
    assert "Night Drive" in titles(r["blocked"])  # my block still stands


def test_without_users_the_owner_of_the_navidrome_key_counts(tmp_path, world):
    _, nav, lib, _ = world
    lc = Lifecycle(Config(), nav, lib, None, str(tmp_path / "o.db"), now=lambda: NOW)
    assert set(lc.sync()) == {"me"}


def test_read_libraries_limits_what_is_read(world):
    lc, _, _, cfg = world
    cfg.lifecycle.read_libraries = ["Loose tracks"]
    assert lc.sync()["me"]["songs"] == 9


# -- the policy on its own ----------------------------------------------------------
def test_rules_first_match_and_conditions():
    p = Policy()
    now = NOW
    assert p.verdict(View(starred=True, rating=1), now) == ("upgrade", "starred")
    assert p.verdict(View(rating=1, plays=9), now) == ("block", "rated 1")
    assert p.verdict(View(plays=5), now)[0] == "upgrade"
    assert p.verdict(View(plays=1), now)[0] == "keep"
    assert p.verdict(View(active_playlists=1, playlists=1, added=now - 99 * DAY), now)[0] == "keep"
    assert p.verdict(View(playlists=1, added=now - 99 * DAY), now)[0] == "purge"  # playlist nobody plays
    assert p.verdict(View(added=now - 10 * DAY), now) == ("none", "")
    stale = Rule({"days_since_played_min": 365, "plays_max": 2}, "purge")
    assert Policy(rules=[stale]).verdict(View(plays=1, last_played=now - 400 * DAY), now)[0] == "purge"
    assert Policy(rules=[stale]).verdict(View(plays=0), now)[0] == "none"  # never played: no last play


def test_combining():
    p = Policy()
    assert combine(p, {"a": "purge", "b": "block"}) == {
        "upgrade": False,
        "keep": False,
        "purge": True,
        "blocked_for": ["b"],
    }
    assert combine(p, {"a": "purge", "b": "none"})["purge"] is False  # purge needs everyone
    assert combine(p, {"a": "purge", "b": "keep"})["keep"] is True
    assert combine(p, {})["purge"] is False
    loose = Policy(combine={"upgrade": "any", "keep": "any", "purge": "any"})
    assert combine(loose, {"a": "purge", "b": "none"})["purge"] is True
    assert combine(Policy(combine={"upgrade": "never", "keep": "any", "purge": "all"}), {"a": "upgrade"}) == {
        "upgrade": False,
        "keep": True,  # an upgrade verdict still keeps
        "purge": False,
        "blocked_for": [],
    }


def test_rules_and_users_in_the_config(tmp_path):
    from trawlerr import config

    p = tmp_path / "t.toml"
    p.write_text(
        '[lifecycle]\njudge_libraries = ["Loose tracks", "Music"]\ncombine = {purge = "any"}\n'
        '[[lifecycle.rules]]\nname = "liked"\nwhen = {rating_min = 3}\nthen = "keep"\n'
        '[[lifecycle.rules]]\nwhen = {never_played = true, days_added_min = 30, in_playlist = "no_active"}\n'
        'then = "purge"\n'
        '[[users]]\nname = "me"\nnavidrome_api_key = "k"\n'
        '[[users]]\nname = "guest"\nrules = [{when = {}, then = "keep"}]\n'
    )
    cfg = config.load(str(p))
    assert [r.label() for r in cfg.lifecycle.rules] == [
        "liked",
        "never_played=True, days_added_min=30, in_playlist=no_active",
    ]
    assert cfg.lifecycle.combine == {"upgrade": "any", "keep": "any", "purge": "any"}
    assert cfg.users[1].rules[0].then == "keep"
    assert "users 'guest': navidrome_api_key must be set" in config.problems(cfg)
    p.write_text("[lifecycle]\nunused = 1\n")
    with pytest.raises(ValueError, match="unknown setting"):
        config.load(str(p))
    p.write_text("")  # without rules in the config, the defaults apply
    assert config.load(str(p)).lifecycle.rules[0].label() == "starred"
    for bad in (
        '[[lifecycle.rules]]\nwhen = {loudness = 3}\nthen = "keep"\n',
        '[[lifecycle.rules]]\nwhen = {rating_min = "4"}\nthen = "keep"\n',
        '[[lifecycle.rules]]\nwhen = {in_playlist = "sometimes"}\nthen = "keep"\n',
        '[[lifecycle.rules]]\nthen = "delete"\n',
        '[lifecycle]\ncombine = {purge = "most"}\n',
        '[[users]]\nname = "me"\npassword = "x"\n',
    ):
        p.write_text(bad)
        with pytest.raises(ValueError):
            config.load(str(p))


def test_parse_rules_reports_where():
    with pytest.raises(ValueError, match="users 'x' rule 2"):
        parse_rules([{"then": "keep"}, {"then": "maybe"}], "users 'x'")


def test_navidrome_reads_every_song_in_pages():
    nav = Navidrome.__new__(Navidrome)
    calls = []
    songs = [{"id": f"s{i}"} for i in range(5)]

    def call(method, **params):
        calls.append((method, params))
        if method == "search3":
            off, n = params["songOffset"], params["songCount"]
            return {"searchResult3": {"song": songs[off : off + n]}}
        if method == "getPlaylists":
            return {"playlists": {"playlist": [{"id": "p", "name": "Quiet", "owner": "me"}]}}
        if method == "getPlaylist":
            return {"playlist": {"entry": [{"id": "s1"}, {"id": "s3"}]}}
        return {"musicFolders": {"musicFolder": [{"id": 2, "name": "Loose tracks"}]}}

    nav._call = call
    assert [s["id"] for s in nav.songs(2, page=2)] == ["s0", "s1", "s2", "s3", "s4"]
    searches = [p for m, p in calls if m == "search3"]
    assert [p["songOffset"] for p in searches] == [0, 2, 4]
    assert all(p["query"] == '""' and p["musicFolderId"] == 2 for p in searches)
    assert nav.libraries() == [{"id": 2, "name": "Loose tracks"}]
    assert nav.playlists() == [
        {"id": "p", "name": "Quiet", "owner": "me", "readonly": False, "songs": ["s1", "s3"], "played": {}}
    ]
    nav.replace_playlist("p", ["s3", "s1"])
    assert calls[-1] == ("createPlaylist", {"playlistId": "p", "songId": ["s3", "s1"]})


def test_api_and_cli(tmp_path, world, capsys):
    import json
    import threading
    from http.server import ThreadingHTTPServer

    from trawlerr import cli
    from trawlerr.api import make_handler
    from trawlerr.app import App
    from trawlerr.util import HttpError, http_json

    _, nav, lib, _ = world
    cfg = Config()
    cfg.server.api_key = "k" * 20
    cfg.server.database = str(tmp_path / "api.db")
    cfg.users = [User("me", "me-key"), User("guest", "guest-key")]
    app = App(cfg, mb=object(), slskd=object(), library=lib, navidrome=nav, now=lambda: NOW)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base, h = f"http://127.0.0.1:{httpd.server_address[1]}", {"X-Api-Key": cfg.server.api_key}
    common = ["--url", base, "--api-key", cfg.server.api_key]
    try:
        assert cli.main(["cleanup", *common]) == 0
        assert "no signals read from Navidrome yet" in capsys.readouterr().out
        cli.main(["cleanup", "--sync", *common])
        out = capsys.readouterr().out
        assert "me: 9 songs, 3 played/rated/starred, 0 playlists" in out
        line = f"{track_id('/dl/3.mp3')}  Example Band - Old Silence: me: never played in 60 days; guest: never"
        assert line in out
        day = "  Example Band - Day Drive: me: rated 1; guest: starred  (no album: not identified on MusicBrainz)"
        assert f"worth the whole album (see: trawlerr albums):\n{day}" in out
        assert "Example Band - Night Drive: for me" in out
        assert "2 tracks couldn't be judged" in out  # no fetch record for the renamed one here
        assert (
            f"duplicate copies (the oldest file of each stays):\n  {track_id('/dl/7b.mp3')}  Example Band - Twin" in out
        )

        cli.main(["cleanup", "--policy", *common])
        policy = json.loads(capsys.readouterr().out)
        assert policy["default"]["combine"]["purge"] == "all" and policy["libraries"]["removable"] == ["Loose tracks"]

        signals = http_json("GET", f"{base}/api/v1/lifecycle/signals", headers=h)
        assert {s["user"] for s in signals["syncs"]} == {"me", "guest"} and len(signals["tracks"]) == 10
        assert http_json("GET", f"{base}/api/v1/lifecycle/blocks?user=guest", headers=h)["blocks"] == []
        with pytest.raises(HttpError) as e:
            http_json("POST", f"{base}/api/v1/lifecycle/cleanup", headers=h, body={"remove": "all"})
        assert e.value.status == 400

        assert cli.main(["cleanup", "--remove", track_id("/dl/3.mp3"), *common]) == 0
        assert "removed" in capsys.readouterr().out and lib.unregistered == ["/dl/3.mp3"]
        assert cli.main(["cleanup", "--remove", track_id("/dl/6.mp3"), *common]) == 1  # played: refused
        removed = http_json("GET", f"{base}/api/v1/lifecycle/removed", headers=h)["removed"]
        assert [r["path"] for r in removed] == ["/dl/3.mp3"]
    finally:
        httpd.shutdown()
        app.jobs.shutdown()


def test_library_names_match_whatever_their_capitals(world):
    lc, nav, _, cfg = world
    nav.libraries_[1] = ("Loose Tracks", nav.libraries_[1][1])  # as the real server spells it
    lc.sync()
    r = lc.decide()
    assert titles(r["purge"]) == ["Night Drive", "Old Silence", "Renamed"]
    assert r["purge"][0]["library"] == "Loose Tracks" and "missing_libraries" not in r
    cfg.lifecycle.judge_libraries = ["Loose Tracks", "Muisc"]
    assert lc.decide()["missing_libraries"] == ["Muisc"]


def test_libraries_differing_only_in_capitals_need_exact_names(world):
    from trawlerr.lifecycle import ambiguous, resolve

    assert resolve("Loose tracks", {"Loose Tracks", "Music"}) == "Loose Tracks"
    assert resolve("music", {"music", "MUSIC"}) == "music"  # exact wins
    assert resolve("Music", {"music", "MUSIC"}) is None and ambiguous("Music", {"music", "MUSIC"})

    lc, nav, _, cfg = world
    nav.libraries_[1] = ("Loose Tracks", nav.libraries_[1][1])  # neither spelt as configured
    nav.libraries_.append(("LOOSE TRACKS", []))  # a second library differing only in capitals
    lc.sync()
    r = lc.decide()
    assert r["ambiguous_libraries"] == ["Loose tracks"] and r["purge"] == []  # judges nothing rather than guess
    cfg.lifecycle.loose_library = "Loose Tracks"
    cfg.lifecycle.judge_libraries = ["Loose Tracks"]
    lc.sync()
    r = lc.decide()
    assert "ambiguous_libraries" not in r and "Night Drive" in titles(r["purge"])  # spelt exactly: fine


def test_cleanup_says_so_when_the_service_isnt_up(monkeypatch):
    from trawlerr import cli

    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match="isn't answering at http://127.0.0.1:9"):
        cli.main(["cleanup", "--url", "http://127.0.0.1:9", "--api-key", "x"])


def test_duplicate_copies(world):
    lc, _, lib, _ = world
    lc.sync()
    twin = track_id("/dl/7b.mp3")
    out = lc.remove([twin, track_id("/dl/7a.mp3")])  # the kept copy can't be removed
    assert (
        [t["path"] for t in out["removed"]] == ["/dl/7b.mp3"]
        and lib.unregistered == ["/dl/7b.mp3"]
        and list(out["refused"]) == [track_id("/dl/7a.mp3")]
    )
    assert lc.removed()[0]["reason"] == "duplicate of /dl/7a.mp3"


def test_duplicates_someone_played_are_left_to_you(world):
    lc, nav, _, _ = world
    nav.per_user["me-key"]["s8"] = {"playCount": 1}
    lc.sync()
    (extra,) = [t for t in lc.decide()["duplicates"] if t["duplicate"] != "kept"]
    assert extra["duplicate"] == "check by hand" and "can't be told" in extra["why"]
    assert lc.remove([extra["id"]])["refused"]


def test_a_twin_claimed_by_its_fetch_id_leaves_the_other_song(world, tmp_path):
    _, nav, lib, cfg = world
    lc = Lifecycle(cfg, nav, lib, FakeJobs({"/dl/7a.mp3": "s8"}), str(tmp_path / "j.db"), now=lambda: NOW)
    lc.sync()
    r = lc.decide()
    assert r["duplicates"] == []  # 7a is s8 (noted when fetched), so 7b is s7
    assert {t["path"]: t["navidrome_id"] for t in lc.judged() if t["title"] == "Twin"} == {
        "/dl/7a.mp3": "s8",
        "/dl/7b.mp3": "s7",
    }


def test_two_stars_purge_without_blocking(world):
    lc, nav, _, _ = world
    assert Policy().verdict(View(rating=2, plays=9, active_playlists=1), NOW) == ("purge", "rated 2")
    nav.per_user["me-key"]["s6"] = {"userRating": 2, "playCount": 2}  # played, but rated 2
    nav.per_user["guest-key"].pop("s6")
    nav.playlists_["guest-key"] = []
    lc.sync()
    r = lc.decide()
    played = next(t for t in r["purge"] if t["title"] == "Played Once")
    assert played["verdicts"]["me"] == {"verdict": "purge", "rule": "rated 2"}
    assert played["decision"]["blocked_for"] == []
    assert ("me", "played once") not in {(b["user"], b["title"]) for b in lc.blocks()}


def test_blocks_match_tags_wordings_mbid_and_one_of_the_artists(world, tmp_path):
    from trawlerr.remembered import Remembered

    lc, _, _, _ = world
    lc.remembered = Remembered(str(tmp_path / "t.db"))
    lc.remembered.remember("Example Band", "Night Drive (Single Version)", "/dl/1.mp3", 1.0)  # its request
    lc.sync()
    assert lc.blocked("me", "Example Band", "Night Drive")["rule"] == "rated 1"
    assert lc.blocked("me", "Example Band & Guest Singer", "Night Drive")  # one of the credited names
    assert lc.blocked("me", "example band", "Night Drive - Single Version")  # as it was requested
    assert lc.blocked("guest", "Example Band", "Night Drive") is None  # mine, not theirs
    assert lc.blocked("me", "Example Band", "Night Drive (Live)") is None
    assert lc.blocked(None, "Example Band", "Night Drive") is None
    with lc.lock, lc.conn:
        lc.conn.execute("UPDATE blocks SET mbid = 'abc' WHERE title = 'night drive'")
    assert lc.blocked("me", "Somebody Else", "Other Title", mbid="ABC")


def test_a_blocked_track_isnt_fetched_for_that_user():
    from trawlerr.acquire import Acquirer

    class NoSearch:
        def search(self, q):
            raise AssertionError("searched for a blocked track")

    acq = Acquirer(Config(), None, NoSearch(), None, None)
    acq.blocked = lambda user, artist, title, mbid=None: {"rule": "rated 1"} if user == "me" else None
    r = acq.acquire({"artist": "Example Band", "title": "Night Drive"}, ctx={"user": "me"})
    assert r.state == "blocked" and r.reason == "blocked for me (rated 1)"


def album_world(world, tmp_path, mode="propose"):
    """Day Drive (starred by the guest) is upgraded: its album, already complete in
    Lidarr, puts an album copy in the main library."""
    from test_gate import FakeLidarr

    from trawlerr.gate import Gate

    lc, nav, lib, cfg = world
    cfg.gate.loose_after_upgrade = mode
    lib.tracks[1]["mbid"] = "rec-day"
    nav.libraries_[0][1].append(song("m3", "Day Drive", 1, musicBrainzId="rec-day"))
    nav.playlists_["guest-key"][0]["songs"].append("s2")  # Quiet: s4, s6, s2

    class MB:
        def album_for(self, mbid):
            return {
                "releasegroup": "rg-day",
                "title": "Daylight",
                "artist": "Example Band",
                "artist_mbid": "ar",
                "type": "Album",
            }

    lid = FakeLidarr()
    lid._new("rg-day", files=10)
    gate = Gate(cfg, MB(), lid, str(tmp_path / "g.db"), now=lambda: NOW)
    lc.gate, gate.lifecycle = gate, lc
    return lc, nav, lib, cfg, gate


def test_a_superseded_loose_copy_moves_playlists_then_goes(world, tmp_path):
    lc, nav, lib, _, gate = album_world(world, tmp_path)
    lc.sync()
    (req,) = gate.requests()
    assert req["state"] == "held" and req["requested_by"] == ["guest"]
    day = next(t for t in lc.decide()["upgrade"] if t["title"] == "Day Drive")
    assert day["album"] == {"id": req["id"], "title": "Example Band - Daylight", "state": "held"}
    assert lc.decide()["superseded"] == []  # not until the album is in

    gate.decide([req["id"]], "approve")
    assert gate.get(req["id"])["state"] == "owned"  # Lidarr had it complete
    lc.sync()
    (sup,) = lc.decide()["superseded"]
    assert (sup["path"], sup["old_song"], sup["new_song"]) == ("/dl/2.mp3", "s2", "m3")
    out = lc.remove([sup["id"]])
    assert out["removed"][0]["reason"] == "superseded by the album Example Band - Daylight"
    assert nav.playlists_["guest-key"][0]["songs"] == ["s4", "s6", "m3"]  # same place, album copy
    assert nav.per_user["guest-key"]["m3"].keys() == {"starred"}  # each user's own marks came along
    assert nav.per_user["me-key"]["m3"] == {"userRating": 1}
    assert lib.unregistered == ["/dl/2.mp3"]


def test_the_album_copys_own_rating_wins(world, tmp_path):
    lc, nav, _, _, gate = album_world(world, tmp_path)
    nav.per_user["me-key"]["m3"] = {"userRating": 4}
    lc.sync()
    gate.decide([gate.requests()[0]["id"]], "approve")
    lc.sync()
    assert lc.remove([lc.decide()["superseded"][0]["id"]])["removed"]
    assert nav.per_user["me-key"]["m3"] == {"userRating": 4}


def test_superseded_copies_can_go_automatically_or_stay(world, tmp_path):
    lc, nav, lib, _, gate = album_world(world, tmp_path, mode="remove")
    gate.cfg.gate.hold = "none"
    lc.sync()  # requested, sent (Lidarr already has it all): owned
    lc.sync()  # and the loose copy goes
    assert lib.unregistered == ["/dl/2.mp3"] and "m3" in nav.playlists_["guest-key"][0]["songs"]


def test_keeping_superseded_copies(world, tmp_path):
    lc, _, lib, _, gate = album_world(world, tmp_path, mode="keep")
    gate.cfg.gate.hold = "none"
    lc.sync()
    lc.sync()
    assert lc.decide()["superseded"] == [] and lib.unregistered == []


def test_a_playlist_is_active_from_its_own_entries_plays(world):
    """The main library isn't read per user any more: a playlist played lately through
    a main-library song counts as active from the playlist entry's own last play."""
    lc, nav = world[0], world[1]
    nav.playlists_["guest-key"][1]["songs"] = ["s3", "m2"]  # "Stale" holds a never-played loose song
    nav.playlists_["guest-key"][1]["played"] = {"m2": iso(NOW - DAY)}  # and a main-library song played yesterday
    lc.sync()
    s3 = next(t for t in lc.decide(every=True)["tracks"] if t["title"] == "Old Silence")
    assert s3["status"] == "kept"  # in a playlist played lately
    assert lc.conn.execute("SELECT count(*) FROM nd_user_songs WHERE song_id = 'm2'").fetchone()[0] == 0
