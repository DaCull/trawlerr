"""The tracker gate: album requests, approval, caps, Lidarr, and the loose copy after."""

import pytest

from trawlerr.config import Config, User
from trawlerr.gate import DAY, Gate, request_id
from trawlerr.lidarr import Lidarr

NOW = 1_800_000_000.0


def album(rg, title, artist, artist_mbid):
    return {"releasegroup": rg, "title": title, "artist": artist, "artist_mbid": artist_mbid, "type": "Album"}


ALBUMS = {
    "rec-1": album("rg-1", "First Album", "Example Band", "ar-1"),
    "rec-2": album("rg-2", "Second Album", "Other Band", "ar-2"),
    "rec-3": album("rg-1", "First Album", "Example Band", "ar-1"),
}


class FakeMB:
    def album_for(self, mbid):
        return ALBUMS.get(mbid)


class FakeLidarr:
    complete = staticmethod(Lidarr.complete)

    def __init__(self):
        self.albums, self.artists, self.searched, self.added, self.pending = {}, set(), [], [], set()
        self.next_id = 100

    def _new(self, rg, files=0, total=10):
        self.next_id += 1
        self.albums[rg] = {"id": self.next_id, "statistics": {"trackFileCount": files, "totalTrackCount": total}}
        return self.albums[rg]

    def album(self, rg):
        if rg in self.pending:  # an added artist's albums show up after Lidarr refreshes it
            self.pending.discard(rg)
            self._new(rg)
            return None
        return self.albums.get(rg)

    def artist(self, mbid):
        return {"id": 1} if mbid in self.artists else None

    def add_artist(self, mbid, rg):
        self.artists.add(mbid)
        self.added.append(("artist", mbid, rg))
        self.pending.add(rg)

    def add_album(self, rg):
        self.added.append(("album", rg))
        return self._new(rg)

    def monitor_and_search(self, album_id):
        self.searched.append(album_id)


def upgrade(path, mbid, users=("me",), title="Night Drive"):
    return {
        "path": path,
        "mbid": mbid,
        "title": title,
        "artist": "Example Band",
        "navidrome_id": f"nd-{path}",
        "verdicts": {u: {"verdict": "upgrade", "rule": "starred"} for u in users},
    }


@pytest.fixture
def gate(tmp_path):
    cfg = Config()
    cfg.users = [User("me", "k"), User("guest", "k2")]
    clock = [NOW]
    lid = FakeLidarr()
    g = Gate(cfg, FakeMB(), lid, str(tmp_path / "t.db"), now=lambda: clock[0])
    return g, lid, cfg, clock


def test_everything_waits_for_the_admin_by_default(gate):
    g, lid, _, _ = gate
    unplaced = g.run(
        [upgrade("/dl/1", "rec-1"), upgrade("/dl/3", "rec-3", ("guest",), "Day Drive"), upgrade("/dl/9", "")]
    )
    assert [t["path"] for t in unplaced] == ["/dl/9"]  # not on MusicBrainz: no album to fetch
    (r,) = g.requests()  # two tracks, one album
    assert r["state"] == "held" and r["requested_by"] == ["guest", "me"] and len(r["tracks"]) == 2
    assert lid.searched == [] and lid.added == []
    assert g.admin() == "me"

    lid._new("rg-1")  # Lidarr lists the album already (the artist is there)
    assert g.decide([r["id"]], "approve")["done"] == [r["id"]]
    r = g.get(r["id"])
    assert r["state"] == "searching" and lid.searched == [lid.albums["rg-1"]["id"]]
    g.poll()
    assert g.get(r["id"])["state"] == "searching"
    lid.albums["rg-1"]["statistics"]["trackFileCount"] = 10
    g.poll()
    assert g.get(r["id"])["state"] == "imported"


def test_a_new_artist_is_added_unmonitored_then_searched(gate):
    g, lid, cfg, _ = gate
    cfg.gate.hold = "none"
    g.run([upgrade("/dl/2", "rec-2")])
    r = g.get(request_id("rg-2"))
    assert r["state"] == "adding" and lid.added == [("artist", "ar-2", "rg-2")] and lid.searched == []
    g.poll()  # Lidarr is still refreshing the artist
    g.poll()
    assert g.get(r["id"])["state"] == "searching" and lid.searched


def test_hold_others_lets_the_admins_own_upgrades_through(gate):
    g, lid, cfg, _ = gate
    cfg.gate.hold = "others"
    lid._new("rg-1")
    lid.artists.add("ar-2")
    g.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/2", "rec-2", ("guest",))])
    assert g.get(request_id("rg-1"))["state"] == "searching"
    assert g.get(request_id("rg-2"))["state"] == "held"
    # the admin wanting it too lifts the hold
    g.run([upgrade("/dl/2", "rec-2", ("me",))])
    assert g.get(request_id("rg-2"))["state"] == "searching" and lid.added == [("album", "rg-2")]


def test_caps(gate):
    g, lid, cfg, clock = gate
    cfg.gate.hold, cfg.gate.per_day, cfg.gate.per_week = "none", 1, 2
    for rg in ("rg-1", "rg-2"):
        lid._new(rg)
    g.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/2", "rec-2")])
    states = sorted(r["state"] for r in g.requests())
    assert states == ["approved", "searching"] and g.room() == 0
    clock[0] += DAY + 1
    g.dispatch()
    assert sorted(r["state"] for r in g.requests()) == ["searching", "searching"] and g.room() == 0  # week: 2
    cfg.gate.per_day = cfg.gate.per_week = 0
    assert g.room() is None


def test_already_owned_rejected_and_timeouts(gate):
    g, lid, _, clock = gate
    lid._new("rg-1", files=10)
    g.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/2", "rec-2")])
    one, two = request_id("rg-1"), request_id("rg-2")
    assert g.decide([two], "reject", note="not my thing")["done"] == [two]
    assert g.decide([two], "reject")["refused"] == {two: "it's rejected"}
    g.decide([one], "approve")
    assert g.get(one)["state"] == "owned"  # Lidarr had every track: nothing sent
    assert g.decide(["nope"], "approve")["refused"] == {"nope": "no such album request"}
    # changing your mind
    g.decide([two], "approve")
    assert g.get(two)["state"] == "adding"
    clock[0] += DAY + 1
    lid.pending.clear()  # Lidarr never lists it
    g.poll()
    assert g.get(two)["state"] == "failed" and "metadata profile" in g.get(two)["note"]


def test_searching_gives_up_after_the_timeout(gate):
    g, lid, cfg, clock = gate
    cfg.gate.hold, cfg.gate.search_timeout_days = "none", 3
    lid._new("rg-1")
    g.run([upgrade("/dl/1", "rec-1")])
    clock[0] += 3 * DAY + 1
    g.poll()
    assert g.get(request_id("rg-1"))["state"] == "not_found"


def test_without_lidarr_requests_are_only_collected(tmp_path):
    cfg = Config()
    g = Gate(cfg, FakeMB(), None, str(tmp_path / "t.db"), now=lambda: NOW)
    cfg.gate.hold = "none"
    g.run([upgrade("/dl/1", "rec-1")])
    assert g.requests()[0]["state"] == "approved" and g.dispatch() == 0


def test_gate_settings_in_the_config(tmp_path):
    from trawlerr import config

    p = tmp_path / "t.toml"
    p.write_text('[gate]\nhold = "others"\nper_day = 2\n[lidarr]\nurl = "http://lidarr:8686"\n')
    cfg = config.load(str(p))
    assert cfg.gate.hold == "others" and cfg.gate.per_week == 25
    assert "lidarr.api_key must be set (or leave lidarr.url empty)" in config.problems(cfg)
    for bad in ('[gate]\nhold = "some"\n', '[gate]\nloose_after_upgrade = "delete"\n', "[gate]\nper_day = -1\n"):
        p.write_text(bad)
        with pytest.raises(ValueError):
            config.load(str(p))


def test_lidarr_client_requests(monkeypatch):
    from trawlerr import lidarr as mod
    from trawlerr.config import LidarrCfg

    calls = []

    def fake(method, url, headers=None, body=None, **kw):
        calls.append((method, url.split("/api/v1")[1], body))
        path = url.split("/api/v1")[1]
        if path.startswith("/artist/lookup"):
            return [{"artistName": "Other Band", "foreignArtistId": "ar-2"}]
        if path == "/rootfolder":
            return [{"path": "/music", "defaultQualityProfileId": 3, "defaultMetadataProfileId": 4}]
        if path == "/qualityprofile":
            return [{"id": 7, "name": "Lossless"}]
        return {}

    monkeypatch.setattr(mod, "http_json", fake)
    lid = Lidarr(LidarrCfg(url="http://lidarr:8686/", api_key="k", quality_profile="lossless"))
    lid.add_artist("ar-2", "rg-2")
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/artist")
    assert body["rootFolderPath"] == "/music" and body["qualityProfileId"] == 7 and body["metadataProfileId"] == 4
    assert body["monitorNewItems"] == "none"
    assert body["addOptions"] == {"monitor": "none", "albumsToMonitor": ["rg-2"], "searchForMissingAlbums": False}
    lid.monitor_and_search(101)
    assert calls[-2:] == [
        ("PUT", "/album/monitor", {"albumIds": [101], "monitored": True}),
        ("POST", "/command", {"name": "AlbumSearch", "albumIds": [101]}),
    ]
    assert Lidarr.complete({"statistics": {"trackFileCount": 10, "totalTrackCount": 10}})
    assert not Lidarr.complete({"statistics": {"trackFileCount": 4, "totalTrackCount": 10}})


def test_albums_command_and_api(tmp_path, capsys):
    import threading
    from http.server import ThreadingHTTPServer

    from trawlerr import cli
    from trawlerr.api import make_handler
    from trawlerr.app import App

    cfg = Config()
    cfg.server.api_key = "k" * 20
    cfg.server.database = str(tmp_path / "api.db")
    cfg.users = [User("me", "k")]
    lid = FakeLidarr()
    lid._new("rg-1")
    app = App(cfg, mb=FakeMB(), slskd=object(), library=object(), navidrome=object(), lidarr=lid, now=lambda: NOW)
    app.gate.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/2", "rec-2")])
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    common = ["--url", f"http://127.0.0.1:{httpd.server_address[1]}", "--api-key", cfg.server.api_key]
    one, two = request_id("rg-1"), request_id("rg-2")
    try:
        assert cli.main(["albums", *common]) == 0
        out = capsys.readouterr().out
        assert "album upgrades (admin: me; room for 5 more now):" in out
        assert f"  {one}  held      Example Band - First Album [Album] for me (Night Drive)" in out
        assert "approve with: trawlerr albums --approve" in out
        assert cli.main(["albums", "--approve", one, "--reject", two, "nope", *common]) == 1
        out = capsys.readouterr().out
        assert f"approved {one}: Example Band - First Album (searching)" in out
        assert f"rejected {two}: Other Band - Second Album (rejected)" in out
        assert "not rejected nope:" in out
        assert "room for 4 more now" in out
        cli.main(["albums", "--all", *common])
        assert "rejected  Other Band - Second Album" in capsys.readouterr().out
    finally:
        httpd.shutdown()
        app.jobs.shutdown()


def test_album_for_prefers_the_artists_own_studio_album():
    from trawlerr.musicbrainz import VARIOUS_ARTISTS, MusicBrainz

    names = {"ar-1": "Example Band", VARIOUS_ARTISTS: "Various Artists"}

    def rel(rg, title, date, artist, primary="Album", secondary=()):
        return {
            "status": "Official",
            "date": date,
            "title": title,
            "artist-credit": [{"name": names[artist], "artist": {"id": artist, "name": names[artist]}}],
            "release-group": {"id": rg, "title": title, "primary-type": primary, "secondary-types": list(secondary)},
        }

    recs = {
        "r1": {
            "artist-credit": [{"name": "Example Band", "artist": {"id": "ar-1", "name": "Example Band"}}],
            "releases": [
                rel("rg-va", "Golden Hits", "1975", VARIOUS_ARTISTS),  # unmarked compilation, earlier
                rel("rg-single", "Night Drive", "1978", "ar-1", "Single"),
                rel("rg-own", "First Album", "1979", "ar-1"),
            ],
        },
        "r2": {
            "artist-credit": [{"name": "Example Band", "artist": {"id": "ar-1", "name": "Example Band"}}],
            "releases": [rel("rg-live", "Live Somewhere", "2024", "ar-1", "Album", ("Live",))],
        },
    }
    mb = MusicBrainz.__new__(MusicBrainz)
    mb._get = lambda path, params: recs[path.rsplit("/", 1)[1]]
    assert mb.album_for("r1") == {
        "releasegroup": "rg-own",
        "title": "First Album",
        "artist": "Example Band",
        "artist_mbid": "ar-1",
        "type": "Album",
    }
    live = mb.album_for("r2")  # the only album with this recording: shown for what it is
    assert live["releasegroup"] == "rg-live" and live["type"] == "Album, Live"


def test_an_added_artist_is_refreshed_at_once(monkeypatch):
    from trawlerr import lidarr as mod
    from trawlerr.config import LidarrCfg

    calls = []

    def fake(method, url, headers=None, body=None, **kw):
        path = url.split("/api/v1")[1]
        calls.append((method, path, body))
        if path.startswith("/artist/lookup"):
            return [{"artistName": "Other Band"}]
        if path == "/rootfolder":
            return [{"path": "/music", "defaultQualityProfileId": 1, "defaultMetadataProfileId": 1}]
        if path == "/artist":
            return {"id": 42}
        return {}

    monkeypatch.setattr(mod, "http_json", fake)
    Lidarr(LidarrCfg(url="http://lidarr:8686", api_key="k")).add_artist("ar-2", "rg-2")
    assert calls[-1] == ("POST", "/command", {"name": "RefreshArtist", "artistId": 42})
