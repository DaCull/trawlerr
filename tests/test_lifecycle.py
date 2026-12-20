"""Signals from Navidrome and the loose-track cleanup report (fake Navidrome)."""

import pytest

from trawlerr.config import Config, User
from trawlerr.lifecycle import DAY, Lifecycle, track_id
from trawlerr.navidrome import Navidrome

NOW = 1_800_000_000.0


def iso(ts):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def song(sid, title, artist, days_old, **user):
    return {"id": sid, "title": title, "artist": artist, "created": iso(NOW - days_old * DAY), **user}


class FakeNav:
    """One server; each API key sees the same songs with its own plays and ratings."""

    def __init__(self, libraries, per_user, playlists, names):
        self.libraries_, self.per_user, self.playlists_, self.names = libraries, per_user, playlists, names
        self.key, self.scans, self.fail = "owner-key", 0, set()

    def as_user(self, key):
        other = FakeNav(self.libraries_, self.per_user, self.playlists_, self.names)
        other.key, other.fail = key, self.fail
        return other

    def username(self):
        return self.names[self.key]

    def libraries(self):
        if self.key in self.fail:
            raise RuntimeError("Navidrome getMusicFolders failed: wrong key")
        return [{"id": i, "name": name} for i, (name, _) in enumerate(self.libraries_, 1)]

    def songs(self, library_id):
        _, songs = self.libraries_[library_id - 1]
        mine = self.per_user.get(self.key, {})
        return [{**s, **mine.get(s["id"], {})} for s in songs]

    def playlists(self):
        return self.playlists_.get(self.key, [])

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


def loose(path, title, artist="Example Band", mbid=""):
    return {"path": path, "title": title, "artist": artist, "mbid": mbid}


@pytest.fixture
def world(tmp_path):
    loose_songs = [
        song("s1", "Night Drive", "Example Band", 90),  # rated 1 by me
        song("s2", "Day Drive", "Example Band", 90),  # rated 1 by me, starred by guest
        song("s3", "Old Silence", "Example Band", 90),  # never played, no playlist
        song("s4", "Old Silence (Listed)", "Example Band", 90),  # never played, in a playlist
        song("s5", "New Silence", "Example Band", 5),  # never played, but new
        song("s6", "Played Once", "Example Band", 90),  # played
        song("s7", "Twin", "Example Band", 90),  # two copies with the same tags
        song("s8", "Twin", "Example Band", 90),
        song("s9", "Renamed In Navidrome", "Other Artist", 90),  # matched by the fetch-time ID
    ]
    main_songs = [song("m1", "Night Drive", "Example Band", 900, playCount=3)]  # never proposed
    per_user = {
        "me-key": {"s1": {"userRating": 1}, "s2": {"userRating": 1}, "s6": {"playCount": 2, "played": iso(NOW)}},
        "guest-key": {"s2": {"starred": iso(NOW - DAY)}, "s9": {"userRating": 1}},
    }
    playlists = {"guest-key": [{"id": "p1", "name": "Quiet", "songs": ["s4"]}]}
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
    return lc, nav, lib


def test_cleanup_proposes_only_unwanted_loose_tracks(world):
    lc, _, _ = world
    assert lc.proposals()["note"] == "no signals read from Navidrome yet"
    summary = lc.sync()
    assert summary["me"] == {"songs": 10, "with_signals": 4, "playlists": 0}
    assert summary["guest"]["playlists"] == 1

    report = lc.proposals()
    got = {t["title"]: t["reasons"] for t in report["proposed"]}
    assert got == {
        "Night Drive": ["rated 1 by me", "never played in 90 days, in no playlist"],
        "Old Silence": ["never played in 90 days, in no playlist"],
        # found through the song ID noted when fetched
        "Renamed": ["rated 1 by guest", "never played in 90 days, in no playlist"],
    }
    # starred by someone (Day Drive), in a playlist, too new, played, or in the main
    # library: never proposed
    unjudged = {t["path"]: t["why"] for t in report["unjudged"]}
    assert unjudged == {
        "/dl/7a.mp3": "two copies with the same tags",
        "/dl/7b.mp3": "two copies with the same tags",
        "/dl/10.mp3": "not in Navidrome",
    }

    signals = {t["title"]: t for t in lc.loose()}
    assert signals["Old Silence (Listed)"]["playlists"] == ["Quiet (guest)"]
    assert signals["Played Once"]["signals"][0]["play_count"] == 2


def test_remove_takes_only_current_proposals(world):
    lc, nav, lib = world
    lc.sync()
    night = track_id("/dl/1.mp3")
    out = lc.remove([night, track_id("/dl/6.mp3"), "nonsense"])
    assert [t["title"] for t in out["removed"]] == ["Night Drive"]
    assert set(out["refused"]) == {track_id("/dl/6.mp3"), "nonsense"}
    assert lib.unregistered == ["/dl/1.mp3"] and nav.scans == 1
    assert lc.removed()[0]["reason"] == "rated 1 by me; never played in 90 days, in no playlist"
    assert lc.remove([night])["refused"]  # gone now


def test_one_users_failure_doesnt_stop_the_others(world):
    lc, nav, _ = world
    nav.fail.add("guest-key")
    out = lc.sync()
    assert "error" in out["guest"] and out["me"]["songs"] == 10
    syncs = {r["user"]: r for r in lc.last_syncs()}
    assert syncs["guest"]["error"] and not syncs["me"]["error"]
    # proposals still come from the users that were read
    assert any(t["title"] == "Night Drive" for t in lc.proposals()["proposed"])


def test_without_users_the_owner_of_the_navidrome_key_counts(tmp_path, world):
    _, nav, lib = world
    lc = Lifecycle(Config(), nav, lib, None, str(tmp_path / "o.db"), now=lambda: NOW)
    assert set(lc.sync()) == {"me"}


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
            return {"playlists": {"playlist": [{"id": "p", "name": "Quiet"}]}}
        if method == "getPlaylist":
            return {"playlist": {"entry": [{"id": "s1"}, {"id": "s3"}]}}
        return {"musicFolders": {"musicFolder": [{"id": 2, "name": "Loose tracks"}]}}

    nav._call = call
    assert [s["id"] for s in nav.songs(2, page=2)] == ["s0", "s1", "s2", "s3", "s4"]
    searches = [p for m, p in calls if m == "search3"]
    assert [p["songOffset"] for p in searches] == [0, 2, 4]
    assert all(p["query"] == '""' and p["musicFolderId"] == 2 for p in searches)
    assert nav.libraries() == [{"id": 2, "name": "Loose tracks"}]
    assert nav.playlists() == [{"id": "p", "name": "Quiet", "songs": ["s1", "s3"]}]


def test_users_in_the_config(tmp_path):
    from trawlerr import config

    p = tmp_path / "t.toml"
    p.write_text('[[users]]\nname = "me"\nnavidrome_api_key = "k"\n[[users]]\nname = "guest"\n')
    cfg = config.load(str(p))
    assert [u.name for u in cfg.users] == ["me", "guest"]
    assert "users 'guest': navidrome_api_key must be set" in config.problems(cfg)
    p.write_text('[[users]]\nname = "me"\npassword = "x"\n')
    with pytest.raises(ValueError, match="unknown"):
        config.load(str(p))


def test_api_and_cli(tmp_path, world, capsys):
    import threading
    from http.server import ThreadingHTTPServer

    from trawlerr import cli
    from trawlerr.api import make_handler
    from trawlerr.app import App
    from trawlerr.util import HttpError, http_json

    _, nav, lib = world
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
        assert "me: 10 songs, 4 played/rated/starred, 0 playlists" in out
        assert f"{track_id('/dl/3.mp3')}  Example Band - Old Silence: never played in 90 days" in out
        assert "4 loose tracks couldn't be judged" in out  # no fetch record for the renamed one here

        signals = http_json("GET", f"{base}/api/v1/lifecycle/signals", headers=h)
        assert {s["user"] for s in signals["syncs"]} == {"me", "guest"} and len(signals["tracks"]) == 10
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
