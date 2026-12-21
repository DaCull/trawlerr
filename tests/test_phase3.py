"""Loose tracks, blocks, settings and attaching a recording by hand (web UI phase 3)."""

import json
import sqlite3

import pytest
from conftest import make_flac
from test_lifecycle import world  # noqa: F401 - fixture
from test_web import KEY, req, web  # noqa: F401 - fixture

from trawlerr.config import Config
from trawlerr.lifecycle import track_id
from trawlerr.musicbrainz import Recording

MBID = "aaaaaaaa-0000-0000-0000-00000000000a"


def test_every_loose_track_with_its_status_and_signals(world):  # noqa: F811
    lc = world[0]
    lc.sync()
    report = lc.decide(every=True)
    by_title = {t["title"]: t for t in report["tracks"]}
    assert by_title["Night Drive"]["status"] == "purge" and by_title["Day Drive"]["status"] == "upgrade"
    assert by_title["Played Once"]["status"] == "kept"
    assert by_title["Played Once"]["signals"]["me"] == {"plays": 2, "rating": 0, "starred": False}
    assert by_title["Twin"]["status"] == "duplicate" and by_title["Not Scanned Yet"]["status"] == "unjudged"
    assert "tracks" not in lc.decide()  # only when asked


def test_unblocking_by_hand(world):  # noqa: F811
    lc = world[0]
    lc.sync()
    b = lc.blocks("me")[0]
    assert lc.unblock("me", b["artist"], b["title"]) and not lc.unblock("me", b["artist"], b["title"])
    assert all(x["title"] != b["title"] for x in lc.blocks("me"))


def test_setting_the_recording_id_leaves_the_other_tags(tmp_path, musefs_bin):
    from trawlerr.library import MusefsLibrary

    cfg = Config().library
    cfg.musefs_binary, cfg.loose_db, cfg.other_dbs = musefs_bin, str(tmp_path / "loose.db"), []
    lib = MusefsLibrary(cfg)
    path = make_flac(str(tmp_path / "dl" / "01 Night Drive.flac"))
    lib.register(path, [("title", "Night Drive"), ("artist", "Example Band")])
    lib.set_mbid(path, MBID)
    [t] = lib.loose_tracks()
    assert (t["title"], t["artist"], t["mbid"]) == ("Night Drive", "Example Band", MBID)
    conn = sqlite3.connect(cfg.loose_db)
    keys = [k for (k,) in conn.execute("SELECT key FROM tags WHERE value_blob IS NULL")]
    assert keys.count("musicbrainz_trackid") == 1 and keys.count("title") == 1
    lib.set_mbid(path, MBID.replace("a", "b", 1))  # replaced, not added
    assert lib.loose_tracks()[0]["mbid"].startswith("baaaaaaa")
    with pytest.raises(RuntimeError):
        lib.set_mbid(str(tmp_path / "elsewhere.flac"), MBID)


def test_attach_a_recording_through_the_api(web, monkeypatch):  # noqa: F811
    app, base = web
    written = []
    app.library.set_mbid = lambda path, mbid: written.append((path, mbid))

    class MB:
        def lookup(self, mbid):
            return Recording(mbid, "Night Drive", "Example Band", album="First Album") if mbid == MBID else None

    app.mb = MB()
    key = {"X-Api-Key": KEY}
    tid = track_id("/dl/a.mp3")
    status, _, body = req(base, f"/api/v1/library/loose/tracks/{tid}", "POST", {"mbid": MBID.upper()}, key)
    out = json.loads(body)
    assert status == 200 and written == [("/dl/a.mp3", MBID)] and out["recording"]["album"] == "First Album"
    assert req(base, f"/api/v1/library/loose/tracks/{tid}", "POST", {"mbid": "nope"}, key)[0] == 400
    unknown = MBID.replace("a", "c")
    assert req(base, f"/api/v1/library/loose/tracks/{tid}", "POST", {"mbid": unknown}, key)[0] == 400
    assert req(base, "/api/v1/library/loose/tracks/0123456789", "POST", {"mbid": MBID}, key)[0] == 404
    # before any signals are read, the list is the store's, unjudged
    tracks = json.loads(req(base, "/api/v1/library/loose/tracks", headers=key)[2])["tracks"]
    assert tracks[0]["id"] == tid and tracks[0]["status"] == "unjudged"


def test_settings_never_show_keys(web):  # noqa: F811
    app, base = web
    app.cfg.slskd.api_key = "secret-slskd-key-123"
    status, _, body = req(base, "/api/v1/system/settings", headers={"X-Api-Key": KEY})
    assert status == 200 and KEY.encode() not in body and b"secret-slskd-key-123" not in body
    s = json.loads(body)
    assert s["server"]["api_key"] is True and s["slskd"]["api_key"] is True and s["lidarr"]["api_key"] is False
    assert s["users"] == [{"name": "me", "navidrome_api_key": True, "own_rules": False}]
    assert s["policy"]["default"]["rules"][0]["then"] == "upgrade" and s["gate"]["per_day"] == 5


def test_unblock_route(web):  # noqa: F811
    app, base = web
    key = {"X-Api-Key": KEY}
    with app.lifecycle.lock, app.lifecycle.conn:
        app.lifecycle.conn.execute(
            "INSERT INTO blocks (user, artist, title, rule, at) VALUES ('me', 'Example Band', 'Night Drive', 'rated 1', 1)"
        )
    body = {"action": "unblock", "user": "me", "artist": "Example Band", "title": "Night Drive"}
    assert req(base, "/api/v1/lifecycle/blocks", "POST", body, key)[0] == 200
    assert req(base, "/api/v1/lifecycle/blocks", "POST", body, key)[0] == 404
    assert req(base, "/api/v1/lifecycle/blocks", "POST", {"action": "unblock"}, key)[0] == 400
