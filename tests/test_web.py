"""The web UI: its files, signing in, sessions, and the pages' API endpoints."""

import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import trawlerr
from trawlerr.api import make_handler
from trawlerr.app import App
from trawlerr.auth import Auth
from trawlerr.config import Config, User

KEY = "k" * 20


class Lib:
    def loose_tracks(self):
        return [{"path": "/dl/a.mp3", "title": "Night Drive", "artist": "Example Band", "mbid": ""}]


class Nav:
    def _call(self, method, **kw):
        return {"serverVersion": "0.65.0"}


class Slskd:
    def _call(self, method, path, body=None, **kw):
        return {"server": {"state": "Connected, LoggedIn", "isLoggedIn": True}}


@pytest.fixture
def web(tmp_path):
    cfg = Config()
    cfg.server.api_key = KEY
    cfg.server.database = str(tmp_path / "t.db")
    cfg.users = [User("me", "k")]
    app = App(cfg, mb=object(), slskd=Slskd(), library=Lib(), navidrome=Nav())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    app.jobs.shutdown()


def req(base, path, method="GET", body=None, headers=None):
    r = urllib.request.Request(
        base + path, method=method, data=None if body is None else json.dumps(body).encode(), headers=headers or {}
    )
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_the_page_and_its_files(web):
    app, base = web
    status, headers, body = req(base, "/")
    assert status == 200 and b'<div id="app"' in body and headers["Content-Type"].startswith("text/html")
    assert (
        "script-src 'self'" in headers["Content-Security-Policy"]
        and "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    )
    assert req(base, "/web/app.js")[1]["Content-Type"].startswith("text/javascript")
    assert req(base, "/web/app.css")[0] == 200 and req(base, "/web/logo.svg")[0] == 200
    assert req(base, "/web/icon.svg")[0] == 200
    for nope in ("/web/../config.py", "/web/secrets.txt", "/anything"):
        assert req(base, nope)[0] == 404
    app.cfg.web.enabled = False
    assert req(base, "/")[0] == 404
    assert req(base, "/api/v1/me")[0] == 404


def test_signing_in_and_out(web):
    app, base = web
    me = json.loads(req(base, "/api/v1/me")[2])
    assert me == {"signed_in": False, "username": None, "how": "", "password_set": False}
    assert req(base, "/api/v1/queue")[0] == 401
    assert req(base, "/api/v1/login", "POST", {"username": "admin", "password": "x"})[0] == 409  # none set yet

    app.auth.set_password("cullen", "correct horse")
    assert req(base, "/api/v1/login", "POST", {"username": "cullen", "password": "wrong one"})[0] == 401
    status, headers, _ = req(base, "/api/v1/login", "POST", {"username": "Cullen", "password": "correct horse"})
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    session = {"Cookie": cookie.split(";")[0]}
    me = json.loads(req(base, "/api/v1/me", headers=session)[2])
    assert me["signed_in"] and me["username"] == "cullen" and me["how"] == "session"
    assert req(base, "/api/v1/queue", headers=session)[0] == 200

    # a change from the page needs its header (another site's form can't send it)
    assert req(base, "/api/v1/system/tasks/sweep", "POST", headers=session)[0] == 403
    with_header = {**session, "X-Trawlerr-Request": "1"}
    assert req(base, "/api/v1/system/tasks/sweep", "POST", headers=with_header)[0] == 202
    # API keys don't need it
    assert req(base, "/api/v1/system/tasks/nope", "POST", headers={"X-Api-Key": KEY})[0] == 409

    req(base, "/api/v1/logout", "POST", headers=with_header)
    assert req(base, "/api/v1/queue", headers=session)[0] == 401


def test_too_many_wrong_passwords_pause_sign_in(web):
    app, base = web
    app.auth.set_password("admin", "correct horse")
    for _ in range(5):
        assert req(base, "/api/v1/login", "POST", {"username": "admin", "password": "nope"})[0] == 401
    assert req(base, "/api/v1/login", "POST", {"username": "admin", "password": "correct horse"})[0] == 429


def test_no_sign_in_from_local_addresses_when_allowed(web):
    app, base = web
    assert req(base, "/api/v1/queue")[0] == 401
    app.cfg.web.local_no_auth = True  # the test client is 127.0.0.1
    assert req(base, "/api/v1/queue")[0] == 200
    assert req(base, "/api/v1/system/tasks/sweep", "POST")[0] == 403  # still needs the page's header
    assert req(base, "/api/v1/system/tasks/sweep", "POST", headers={"X-Trawlerr-Request": "1"})[0] == 202


def test_status_page_data(web):
    _, base = web
    _, _, body = req(base, "/api/v1/system/status", headers={"X-Api-Key": KEY})
    s = json.loads(body)
    health = {c["name"]: c for c in s["health"]}
    assert health["slskd"]["state"] == "ok" and health["Navidrome"]["detail"].startswith("0.65.0")
    assert health["Lidarr"]["state"] == "off" and health["Loose store"]["detail"] == "1 track"
    assert health["MusicBrainz"]["state"] == "ok"
    tasks = {t["name"]: t for t in s["tasks"]}
    assert tasks["gate"]["enabled"] is False and tasks["sweep"]["every_s"] == 60
    assert s["about"]["admin"] == "me" and s["about"]["users"] == ["me"]
    assert json.loads(req(base, "/api/v1/ui/badges", headers={"X-Api-Key": KEY})[2]) == {
        "queue": 0,
        "review": 0,
        "albums": 0,
    }


def test_a_check_that_hangs_doesnt_hang_the_page(web, monkeypatch):
    import time

    from trawlerr import status as st

    app, _ = web
    monkeypatch.setattr(st, "CHECK_TIMEOUT_S", 0.3)
    app.navidrome._call = lambda *a, **kw: time.sleep(2)
    started = time.monotonic()
    health = {c["name"]: c for c in st.health(app)}
    assert time.monotonic() - started < 1.5
    assert health["Navidrome"]["state"] == "error" and "no answer" in health["Navidrome"]["detail"]


def test_passwords_are_stored_hashed(tmp_path):
    auth = Auth(str(tmp_path / "a.db"))
    with pytest.raises(ValueError):
        auth.set_password("admin", "short")
    auth.set_password("admin", "correct horse")
    stored = auth._get("password")
    assert "correct horse" not in stored and stored.startswith("pbkdf2_sha256$")
    token = auth.login("admin", "correct horse")
    assert auth.check(token) == "admin"
    auth.set_password("admin", "battery staple")  # a new password signs everyone out
    assert auth.check(token) is None
    clock = [1000.0]
    auth = Auth(str(tmp_path / "b.db"), session_days=1, now=lambda: clock[0])
    auth.set_password("admin", "correct horse")
    token = auth.login("admin", "correct horse")
    clock[0] += 86401
    assert auth.check(token) is None  # sessions expire


def test_web_settings_load(tmp_path):
    from trawlerr import config

    p = tmp_path / "c.toml"
    p.write_text("[web]\nsession_days = 7\nlocal_no_auth = true\n")
    cfg = config.load(str(p))
    assert cfg.web.session_days == 7 and cfg.web.local_no_auth and cfg.web.enabled
    p.write_text("[web]\nsession_days = 0\n")
    with pytest.raises(ValueError, match="session_days"):
        config.load(str(p))


def test_set_password_command(tmp_path, monkeypatch, capsys):
    import argparse

    from trawlerr import cli

    cfg = Config()
    cfg.server.database = str(tmp_path / "t.db")
    answers = iter(["correct horse", "correct horse"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert cli.cmd_set_password(cfg, argparse.Namespace(username="cullen", clear=False)) == 0
    auth = Auth(cfg.server.database)
    assert auth.username() == "cullen" and auth.login("cullen", "correct horse")
    answers = iter(["correct horse", "different"])
    with pytest.raises(SystemExit, match="don't match"):
        cli.cmd_set_password(cfg, argparse.Namespace(username="cullen", clear=False))
    assert cli.cmd_set_password(cfg, argparse.Namespace(username=None, clear=True)) == 0
    assert not Auth(cfg.server.database).has_password()


def test_album_decisions_from_the_page_name_who_decided(web):
    app, base = web
    app.auth.set_password("cullen", "correct horse")
    _, headers, _ = req(base, "/api/v1/login", "POST", {"username": "cullen", "password": "correct horse"})
    session = {"Cookie": headers["Set-Cookie"].split(";")[0], "X-Trawlerr-Request": "1"}
    alt = {
        "releasegroup": "rg-2",
        "title": "First Album",
        "artist": "Example Band",
        "artist_mbid": "ar-1",
        "type": "Album",
    }
    app.gate._save(
        {
            "id": "abc123", "releasegroup": "rg-1", "title": "Greatest Hits", "artist": "Example Band",
            "artist_mbid": "ar-1", "type": "Album, Compilation", "requested_by": ["cullen"],
            "tracks": [{"path": "/dl/1.mp3", "title": "Night Drive", "artist": "Example Band"}],
            "state": "held", "created": 1.0, "flag": "compilation",
            "options": [{**alt, "why": "the studio album the song first appears on"}],
        }
    )  # fmt: skip
    assert json.loads(req(base, "/api/v1/ui/badges", headers=session)[2])["albums"] == 1
    status, _, body = req(base, "/api/v1/albums/abc123", "POST", {"action": "approve", "option": 1}, headers=session)
    r = json.loads(body)
    assert status == 200 and r["releasegroup"] == "rg-2" and r["state"] == "approved" and r["decided_by"] == "cullen"
    status, _, body = req(base, "/api/v1/albums/abc123", "POST", {"action": "approve", "option": 1}, headers=session)
    assert status == 409  # already switched


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_tables_sort_numbers_names_and_gaps():
    source = (Path(trawlerr.__file__).parent / "web" / "app.js").read_text()
    code = source[source.index("const collator") : source.index("// `id` names the table")]
    code += """
    const cell = (textContent, ...v) => (v.length ? sortable({ textContent }, ...v) : { textContent });
    const row = (n, name, artist, plays) => ({ n, children: [cell(name, name, byArtist(artist)), cell(String(plays), plays), cell("same")] });
    const rows = [row(1, "Track 10", "The Alphas", 3), row(2, "track 2", "Zed", null), row(3, "Éclair", "Betas", 20)];
    const order = (...how) => sortRows(rows, ...how).map((r) => r.n).join("");
    console.log(JSON.stringify([order(0, "", "asc"), order(0, "", "desc"), order(0, "artist", "asc"),
      order(1, "", "asc"), order(1, "", "desc"), order(2, "", "desc")]));
    """
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30, check=True)
    # numbers inside names count as numbers, "The" is skipped, gaps go last both ways, ties keep their order
    assert json.loads(out.stdout) == ["321", "123", "132", "132", "312", "123"]
