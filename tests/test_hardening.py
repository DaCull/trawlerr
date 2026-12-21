"""Guards added after the 0.8.0 review: request limits, identities, paths, stuck work."""

import json
import logging
import os
import socket
import sqlite3

from test_web import KEY, req, web  # noqa: F401 - fixture

from trawlerr.config import Config
from trawlerr.jobs import Jobs
from trawlerr.slskd import Slskd


def test_too_large_bodies_are_refused_and_the_connection_closed(web):  # noqa: F811
    _, base = web
    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(
            b"POST /api/v1/lifecycle/blocks HTTP/1.1\r\nHost: x\r\nX-Api-Key: " + KEY.encode()
            + b"\r\nContent-Length: 50000\r\n\r\n" + b"{" * 100
        )  # fmt: skip
        reply = s.recv(4096).decode()
    assert reply.startswith(("HTTP/1.0 413", "HTTP/1.1 413")) and "Connection: close" in reply


def test_album_option_must_be_a_real_alternative(web):  # noqa: F811
    _, base = web
    key = {"X-Api-Key": KEY}
    for bad in (0, -1, "1", True, 1.5):
        status = req(base, "/api/v1/albums/abc123", "POST", {"action": "approve", "option": bad}, key)[0]
        assert status == 400, bad


def test_the_approver_is_who_signed_in_not_what_the_body_says(web):  # noqa: F811
    app, base = web
    app.gate._save(
        {"id": "abc123", "releasegroup": "rg-1", "title": "First Album", "artist": "Example Band", "artist_mbid": "a",
         "type": "Album", "requested_by": ["me"], "tracks": [], "state": "held", "created": 1.0, "options": []}
    )  # fmt: skip
    status, _, body = req(
        base, "/api/v1/albums/abc123", "POST", {"action": "approve", "by": "someone-else"}, {"X-Api-Key": KEY}
    )
    assert status == 200 and json.loads(body)["decided_by"] == "API key"


def test_a_proxied_request_is_never_local(web):  # noqa: F811
    app, base = web
    app.cfg.web.local_no_auth = True
    assert req(base, "/api/v1/queue")[0] == 200  # straight from 127.0.0.1
    for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
        assert req(base, "/api/v1/queue", headers={h: "203.0.113.9"})[0] == 401, h


def test_only_real_recording_ids_are_attached(web):  # noqa: F811
    _, base = web
    for bad in ("../../ws/2/artist/x?inc=aliases/aaaa", "aaaaaaaa-0000-0000-0000-00000000000/", 12):
        status = req(base, "/api/v1/library/loose/tracks/0123456789", "POST", {"mbid": bad}, {"X-Api-Key": KEY})[0]
        assert status == 400, bad


def test_the_log_never_shows_a_query_string(web, caplog):  # noqa: F811
    _, base = web
    caplog.set_level(logging.DEBUG, logger="trawlerr")
    req(base, f"/api/v1/queue?apikey={KEY}")
    assert caplog.records and KEY not in caplog.text


def test_downloaded_paths_stay_in_the_downloads_folder(tmp_path):
    cfg = Config().slskd
    cfg.downloads_dir = str(tmp_path / "dl")
    os.makedirs(tmp_path / "dl" / "Album")
    (tmp_path / "dl" / "Album" / "01 Song.flac").write_bytes(b"x")
    (tmp_path / "secret.flac").write_bytes(b"x")
    os.symlink(tmp_path / "secret.flac", tmp_path / "dl" / "Album" / "02 Link.flac")
    s = Slskd(cfg)
    assert s.local_path("@@user\\Music\\Album\\01 Song.flac") == str(tmp_path / "dl" / "Album" / "01 Song.flac")
    assert s.local_path("Music\\..\\secret.flac") is None  # '..' is dropped; no such file inside
    assert s.local_path("x/../../secret.flac") is None
    assert s.local_path("Album/02 Link.flac") is None  # a link pointing out of the folder
    assert s.local_path("..") is None


def test_a_track_that_breaks_is_failed_not_left_working(tmp_path):
    class Boom:
        def acquire(self, *a):
            raise AssertionError("never reached")

    jobs = Jobs(str(tmp_path / "j.db"), Boom(), 1)
    jid = jobs.submit([{"artist": "Example Band", "title": "Night Drive"}], "test")
    jobs.shutdown()
    jobs._exec("UPDATE items SET ctx = '{not json', state = 'working'")
    item = jobs._query("SELECT id FROM items")[0]["id"]
    jobs._work(item)
    t = jobs.get(jid)["tracks"][0]
    assert t["state"] == "failed" and "JSONDecodeError" in t["reason"]


def test_the_database_runs_in_wal_mode(tmp_path):
    jobs = Jobs(str(tmp_path / "j.db"), object(), 1)
    assert jobs.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert sqlite3.connect(tmp_path / "j.db").execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    jobs.shutdown()


FETCH = "f" * 20


def test_the_fetch_key_asks_and_answers_but_decides_nothing_else(web):  # noqa: F811
    app, base = web
    app.cfg.server.fetch_api_key = FETCH
    bot, admin = {"X-Api-Key": FETCH}, {"X-Api-Key": KEY}
    # allowed: reading, asking, answering
    assert req(base, "/api/v1/queue", headers=bot)[0] == 200
    assert req(base, "/api/v1/albums", headers=bot)[0] == 200
    status, _, body = req(base, "/api/v1/requests", "POST", {"tracks": [{"mbid": "x" * 36}]}, bot)
    assert status in (202, 400)  # reached the route
    assert req(base, "/api/v1/requests/abc/tracks/1", "POST", {"action": "cancel"}, bot)[0] == 404  # reached it
    assert json.loads(req(base, "/api/v1/me", headers=bot)[2])["how"] == "fetch"
    # refused: everything that decides
    for method, path, body in (
        ("POST", "/api/v1/albums/abc123", {"action": "approve"}),
        ("POST", "/api/v1/lifecycle/cleanup", {"remove": ["x"]}),
        ("POST", "/api/v1/lifecycle/blocks", {"action": "unblock", "user": "me", "artist": "a", "title": "t"}),
        ("POST", "/api/v1/library/loose/tracks/0123456789", {"mbid": "x"}),
        ("POST", "/api/v1/lifecycle/sync", {}),
        ("POST", "/api/v1/system/tasks/sweep", {}),
        ("GET", "/api/v1/system/settings", None),
    ):
        status, _, out = req(base, path, method, body, bot)
        assert status == 403 and b"admin key" in out, path
    assert req(base, "/api/v1/system/settings", headers=admin)[0] == 200  # the admin key still can
    app.cfg.server.fetch_api_key = ""
    assert req(base, "/api/v1/queue", headers=bot)[0] == 401  # no fetch key set: it's just wrong


def test_fetch_key_settings():
    from trawlerr.config import problems

    cfg = Config()
    cfg.server.api_key = KEY
    cfg.server.fetch_api_key = "short"
    assert any("fetch_api_key must be 16+" in p for p in problems(cfg))
    cfg.server.fetch_api_key = KEY
    assert any("must differ" in p for p in problems(cfg))
