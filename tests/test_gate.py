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
        self.stuck, self.refreshed, self.add_fails = False, [], 0
        self.queued = {}
        self.changes = 0

    def _new(self, rg, files=0, total=10):
        self.next_id += 1
        self.albums[rg] = {"id": self.next_id, "statistics": {"trackFileCount": files, "totalTrackCount": total}}
        return self.albums[rg]

    def album(self, rg):
        if rg in self.pending and not self.stuck:  # an added artist's albums show up after a refresh
            self.pending.discard(rg)
            self._new(rg)
            return None
        return self.albums.get(rg)

    def artist(self, mbid):
        return {"id": 1} if mbid in self.artists else None

    def add_artist(self, mbid, rg):
        self.changes += 1
        self.artists.add(mbid)
        self.added.append(("artist", mbid, rg))
        self.pending.add(rg)

    def add_album(self, rg):
        if self.add_fails:
            self.add_fails -= 1
            raise RuntimeError("nuLMD busy")
        self.changes += 1
        self.added.append(("album", rg))
        return self._new(rg)

    def refresh_artist(self, artist_id):
        self.refreshed.append(artist_id)

    def monitor_and_search(self, album_id):
        self.changes += 1
        self.searched.append(album_id)

    def queued_size(self, album_id):
        return self.queued.get(album_id, 0)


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


def test_an_album_lidarr_never_lists_is_added_directly(gate):
    g, lid, cfg, clock = gate
    cfg.gate.hold = "none"
    lid.stuck, lid.add_fails = True, 1  # the artist's refresh failed; nuLMD busy the first time
    g.run([upgrade("/dl/2", "rec-2")])
    r = g.get(request_id("rg-2"))
    g.poll()
    assert g.get(r["id"])["state"] == "adding" and lid.refreshed == []  # too soon to step in
    clock[0] += 601
    g.poll()
    r = g.get(r["id"])
    assert r["state"] == "adding" and lid.refreshed == [1] and "nuLMD busy" in r["note"]
    g.poll()
    assert g.get(r["id"])["state"] == "searching" and ("album", "rg-2") in lid.added and lid.searched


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
    waiting = g.requests(("approved",))[0]
    assert waiting["note"] == "waiting for room under the caps (1 album a day)"  # says which
    clock[0] += DAY + 1
    g.dispatch()
    assert sorted(r["state"] for r in g.requests()) == ["searching", "searching"] and g.room() == 0  # week: 2
    assert g.get(waiting["id"])["note"] is None  # sent: the note goes
    cfg.gate.per_day = cfg.gate.per_week = 0
    assert g.room() is None


def test_send_now_goes_past_the_caps(gate):
    g, lid, cfg, _ = gate
    cfg.gate.hold, cfg.gate.per_day, cfg.gate.per_week = "none", 1, 0
    lid._new("rg-1")
    lid._new("rg-2")
    g.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/2", "rec-2")])
    waiting = next(r for r in g.requests() if r["state"] == "approved")
    assert waiting["note"].startswith("waiting for room") and g.room() == 0
    out = g.decide([waiting["id"]], "send_now", "cullen")
    r = g.get(waiting["id"])
    assert out["done"] == [waiting["id"]] and r["state"] == "searching" and r["note"] == "sent past the caps by cullen"
    assert g.usage()["day"]["albums"] == 2  # still counts toward the caps
    assert g.decide([waiting["id"]], "send_now", "cullen")["refused"]  # only an approved, unsent one
    held = {**r, "id": "h1", "releasegroup": "rg-9", "state": "held", "sent": None}
    g._save(held)
    assert g.decide(["h1"], "send_now", "cullen")["refused"]["h1"] == "it's held"


def test_risky_gate_settings_are_named(gate):
    g, _, cfg, _ = gate
    assert g.risks() == []  # the defaults
    cfg.gate.hold, cfg.gate.hold_flagged = "none", False
    cfg.gate.per_day = cfg.gate.per_week = 0
    cfg.gate.size_per_day_gb = cfg.gate.size_per_week_gb = 0
    assert [r["key"] for r in g.risks()] == ["hold", "hold_flagged", "per_day", "size_per_day_gb"]
    cfg.gate.per_week = 25  # one count cap is enough
    assert "per_day" not in [r["key"] for r in g.risks()]


def test_an_imported_album_of_unknown_size_is_asked_about_again(gate):
    g, lid, cfg, _ = gate
    cfg.gate.hold = "none"
    one = lid._new("rg-1")
    g.run([upgrade("/dl/1", "rec-1")])
    one["statistics"]["trackFileCount"] = one["statistics"]["totalTrackCount"]  # imported, no size known
    g.poll()
    r = g.get(request_id("rg-1"))
    assert r["state"] == "imported" and not r.get("size") and g.usage()["day"]["unknown_size"] == 1
    one["statistics"]["sizeOnDisk"] = 900_000_000  # Lidarr says, later
    g.poll()
    assert g.get(request_id("rg-1"))["size"] == 900_000_000 and g.usage()["day"]["unknown_size"] == 0


def test_the_size_budget(gate):
    g, lid, cfg, clock = gate
    cfg.gate.hold, cfg.gate.per_day, cfg.gate.per_week = "none", 0, 0
    cfg.gate.size_per_day_gb, cfg.gate.size_per_week_gb = 1, 0
    one = lid._new("rg-1")
    lid._new("rg-2")
    g.run([upgrade("/dl/1", "rec-1")])
    assert g.room() is None and g.usage()["day"]["bytes"] == 0  # sent; size not known yet
    lid.queued[one["id"]] = 700_000_000  # Lidarr grabbed a 700 MB release
    g.poll()
    assert g.get(request_id("rg-1"))["size"] == 700_000_000 and g.room() is None  # under 1 GB
    one["statistics"]["sizeOnDisk"] = 1_200_000_000  # imported: bigger than the torrent said
    lid.queued.clear()
    g.poll()
    assert g.get(request_id("rg-1"))["size"] == 1_200_000_000 and g.room() == 0
    g.run([upgrade("/dl/2", "rec-2")])
    waiting = g.get(request_id("rg-2"))
    assert waiting["state"] == "approved" and "1 GB a day" in waiting["note"]
    clock[0] += DAY + 1
    g.dispatch()
    assert g.get(request_id("rg-2"))["state"] == "searching"  # the window moved on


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
    lid.add_fails = 99  # and won't take the album on its own either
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
    live = {**album("rg-live", "Live Somewhere", "Example Band", "ar-1"), "type": "Album, Live", "flag": "live"}
    ALBUMS["rec-live"] = {
        **live,
        "alternatives": [{**ALBUMS["rec-2"], "why": "the studio album the song first appears on"}],
    }
    app.gate.run([upgrade("/dl/5", "rec-live", title="Night Drive (Live)")])
    ALBUMS.pop("rec-live")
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
        assert "Example Band - Live Somewhere [Album, Live] LIVE for me (Night Drive (Live))" in out
        assert "      or /1: Other Band - Second Album [Album], the studio album the song first appears on" in out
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


def test_album_choice_flags_and_alternatives():
    from trawlerr.musicbrainz import VARIOUS_ARTISTS, MusicBrainz, Recording

    names = {"ar-1": "Example Band", VARIOUS_ARTISTS: "Various Artists"}

    def rel(rg, title, date, artist="ar-1", primary="Album", secondary=()):
        return {
            "status": "Official",
            "date": date,
            "title": title,
            "artist-credit": [{"name": names[artist], "artist": {"id": artist, "name": names[artist]}}],
            "release-group": {"id": rg, "title": title, "primary-type": primary, "secondary-types": list(secondary)},
        }

    def rec(title, *releases):
        return {
            "title": title,
            "artist-credit": [{"name": "Example Band", "artist": {"id": "ar-1", "name": "Example Band"}}],
            "releases": list(releases),
        }

    recs = {
        # on an unmarked Various Artists compilation (earlier), a single and the album
        "studio": rec(
            "Night Drive",
            rel("rg-va", "Golden Hits", "1975", VARIOUS_ARTISTS),
            rel("rg-single", "Night Drive", "1978", primary="Single"),
            rel("rg-own", "First Album", "1979"),
        ),
        # a live recording: only on a live album
        "live": rec("Night Drive", rel("rg-live", "Live Somewhere", "2024", secondary=("Live",))),
        # only on compilations, and a single beats them
        "single": rec(
            "Day Drive",
            rel("rg-comp", "Best Of", "1990", secondary=("Compilation",)),
            rel("rg-s2", "Day Drive", "1995", primary="Single"),
        ),
        # only on a compilation, and the song's studio recording isn't known
        "comp": rec("Lost Song", rel("rg-comp2", "Rarities", "2001", secondary=("Compilation",))),
    }
    mb = MusicBrainz.__new__(MusicBrainz)
    mb._get = lambda path, params: recs[path.rsplit("/", 1)[1]]
    studio = {"Night Drive": "studio"}
    mb.find = lambda artist, title: Recording(studio[title], title, artist) if title in studio else None

    assert mb.album_for("studio") == {
        "releasegroup": "rg-own",
        "title": "First Album",
        "artist": "Example Band",
        "artist_mbid": "ar-1",
        "type": "Album",
        "flag": "",
        "alternatives": [],
    }
    live = mb.album_for("live")  # the album the recording is on, flagged, with the studio one offered
    assert (live["releasegroup"], live["type"], live["flag"]) == ("rg-live", "Album, Live", "live")
    assert [(a["releasegroup"], a["why"]) for a in live["alternatives"]] == [
        ("rg-own", "the studio album the song first appears on")
    ]
    assert mb.album_for("single")["releasegroup"] == "rg-s2"  # not a compilation while a single has it
    comp = mb.album_for("comp")
    assert (comp["releasegroup"], comp["flag"], comp["alternatives"]) == ("rg-comp2", "compilation", [])


def test_flagged_picks_wait_and_an_alternative_can_be_approved(gate):
    g, lid, cfg, _ = gate
    cfg.gate.hold = "none"  # even so, a live pick waits for a person
    alt = {**ALBUMS["rec-1"], "why": "the studio album the song first appears on"}
    ALBUMS["rec-live"] = {**album("rg-live", "Live Somewhere", "Example Band", "ar-1"), "type": "Album, Live"}
    ALBUMS["rec-live"].update(flag="live", alternatives=[alt])
    try:
        g.run([upgrade("/dl/5", "rec-live", title="Night Drive (Live)")])
        r = g.get(request_id("rg-live"))
        assert r["state"] == "held" and r["flag"] == "live" and r["options"][0]["releasegroup"] == "rg-1"
        assert g.decide([f"{r['id']}/2"], "approve")["refused"] == {f"{r['id']}/2": "no alternative 2"}
        lid._new("rg-1")
        assert g.decide([f"{r['id']}/1"], "approve")["done"] == [r["id"]]
        r = g.get(r["id"])
        assert (r["releasegroup"], r["title"], r["state"], r["flag"]) == ("rg-1", "First Album", "searching", "")
        assert r["options"][0]["releasegroup"] == "rg-live"  # the original pick, for the record
        g.run([upgrade("/dl/5", "rec-live", title="Night Drive (Live)")])  # the next round
        again = g.get(r["id"])  # still the approved alternative, not the pick held again
        assert (again["releasegroup"], again["state"]) == ("rg-1", "searching") and len(g.requests()) == 1
        cfg.gate.hold_flagged = False
        ALBUMS["rec-live2"] = {**ALBUMS["rec-live"], "releasegroup": "rg-live2"}
        g.run([upgrade("/dl/6", "rec-live2")])
        assert g.get(request_id("rg-live2"))["state"] != "held"  # with hold_flagged off, hold rules
    finally:
        ALBUMS.pop("rec-live", None)
        ALBUMS.pop("rec-live2", None)


def test_an_alternative_another_request_has_is_merged(gate):
    g, _, _, _ = gate
    alt = {**ALBUMS["rec-1"], "why": "the studio album the song first appears on"}
    ALBUMS["rec-live"] = {**album("rg-live", "Live Somewhere", "Example Band", "ar-1"), "flag": "live"}
    ALBUMS["rec-live"]["alternatives"] = [alt]
    try:
        g.run([upgrade("/dl/1", "rec-1"), upgrade("/dl/5", "rec-live", ("guest",), "Night Drive (Live)")])
        live, studio = request_id("rg-live"), request_id("rg-1")
        assert g.decide([f"{live}/1"], "approve")["done"] == [studio]
        assert g.get(live)["state"] == "merged"
        s = g.get(studio)
        assert s["requested_by"] == ["guest", "me"] and {t["path"] for t in s["tracks"]} == {"/dl/1", "/dl/5"}
    finally:
        ALBUMS.pop("rec-live", None)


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


def test_older_requests_get_flags_and_alternatives(gate):
    g, _, _, _ = gate
    old = {
        "id": request_id("rg-live"),
        "releasegroup": "rg-live",
        "title": "Live Somewhere",
        "artist": "Example Band",
        "artist_mbid": "ar-1",
        "type": "Album",
        "requested_by": ["me"],
        "tracks": [{"path": "/dl/5", "mbid": "rec-live", "title": "Night Drive (Live)", "artist": "Example Band"}],
        "state": "held",
        "created": NOW,
        "options": None,  # as 0.5.1 made it
    }
    g._save(old)
    alt = {**ALBUMS["rec-1"], "why": "the studio album the song first appears on"}
    ALBUMS["rec-live"] = {**album("rg-live", "Live Somewhere", "Example Band", "ar-1"), "type": "Album, Live"}
    ALBUMS["rec-live"].update(flag="live", alternatives=[alt])
    try:
        g.run([upgrade("/dl/5", "rec-live", title="Night Drive (Live)")])
        r = g.get(old["id"])
        assert r["flag"] == "live" and r["options"][0]["releasegroup"] == "rg-1" and len(g.requests()) == 1
    finally:
        ALBUMS.pop("rec-live", None)
