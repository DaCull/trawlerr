"""What the full audit (0.16) found: each of these failed before the fix."""

import json
import os
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import make_store
from test_gate import NOW, FakeLidarr, FakeMB
from test_lifecycle import FakeJobs, FakeLibrary, FakeNav, song
from test_web import KEY, req, web  # noqa: F401 - web is a fixture

from trawlerr import config, util
from trawlerr.acquire import Acquirer
from trawlerr.auth import Auth
from trawlerr.config import Config, User
from trawlerr.gate import Gate
from trawlerr.jobs import Conflict, Jobs
from trawlerr.library import MusefsLibrary
from trawlerr.lidarr import Lidarr
from trawlerr.lifecycle import Lifecycle
from trawlerr.matcher import Candidate
from trawlerr.navidrome import Navidrome
from trawlerr.slskd import Slskd
from trawlerr.util import HttpError, http_json

ADMIN = {"X-Api-Key": KEY}


@pytest.fixture
def stub():
    """A server answering every request with stub.answer(handler) -> (status, headers, body)."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.server.seen.append((self.path, dict(self.headers)))
            status, headers, body = self.server.answer(self)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    made = []

    def make(answer):
        s = ThreadingHTTPServer(("127.0.0.1", 0), H)
        s.answer, s.seen, s.url = answer, [], f"http://127.0.0.1:{s.server_address[1]}"
        threading.Thread(target=s.serve_forever, daemon=True).start()
        made.append(s)
        return s

    yield make
    for s in made:
        s.shutdown()


def raw(base, data, wait=4):
    """Send raw bytes, return what comes back within `wait` seconds (None: no answer yet)."""
    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=wait) as s:
        s.sendall(data)
        try:
            return s.recv(4096)
        except TimeoutError:
            return None


# -- secrets -------------------------------------------------------------------------


def test_navidromes_key_never_reaches_errors_or_logs(stub):
    s = stub(lambda h: (502, {}, b"bad gateway"))
    nav = Navidrome(config.Navidrome(url=s.url, api_key="SECRET-KEY"))
    util.time.sleep, was = lambda s: None, util.time.sleep
    try:
        with pytest.raises(HttpError) as e:
            nav._call("ping")
    finally:
        util.time.sleep = was
    assert "SECRET-KEY" not in str(e.value) and "SECRET-KEY" not in e.value.url


def test_a_redirect_doesnt_take_the_key_elsewhere(stub):
    other = stub(lambda h: (200, {}, b"{}"))
    first = stub(lambda h: (302, {"Location": other.url.replace("127.0.0.1", "localhost") + "/x"}, b""))
    with pytest.raises(HttpError):
        http_json("GET", first.url + "/api", headers={"X-Api-Key": "SECRET-KEY"})
    assert not other.seen
    here = stub(lambda h: (200, {}, b'{"ok": 1}') if h.path == "/b" else (302, {"Location": "/b"}, b""))
    assert http_json("GET", here.url + "/a") == {"ok": 1}  # within one server is fine


# -- the HTTP server --------------------------------------------------------------------


def test_a_negative_or_odd_length_is_refused_at_once(web):  # noqa: F811
    app, base = web
    app.auth.set_password("admin", "correct horse")
    for length in (b"-1", b"abc"):
        got = raw(base, b"POST /api/v1/login HTTP/1.1\r\nHost: x\r\nContent-Length: " + length + b"\r\n\r\n")
        assert got and b" 400 " in got.split(b"\r\n")[0]


def test_an_idle_connection_is_dropped(web):  # noqa: F811
    from trawlerr.api import make_handler

    assert make_handler(web[0]).timeout


def test_odd_bodies_get_an_answer(web):  # noqa: F811
    app, base = web
    app.auth.set_password("admin", "correct horse")
    assert req(base, "/api/v1/login", "POST", ["a"])[0] == 400
    assert req(base, "/api/v1/login", "POST", {"username": "zoë", "password": "x"})[0] == 401
    assert req(base, "/api/v1/login", "POST", {"username": "admin", "password": "\ud800"})[0] in (400, 401)
    assert raw(base, b"GET http://[bad/ HTTP/1.1\r\nHost: x\r\n\r\n")
    for body in (["a"], {"tracks": ["x"]}, {"tracks": {"a": 1}}, {"tracks": [{"artist": 5, "title": ["x"]}]}):
        assert req(base, "/api/v1/requests", "POST", body, ADMIN)[0] == 400, body
    bad_length = {"tracks": [{"artist": "Example Band", "title": "Night Drive", "length": "long"}]}
    assert req(base, "/api/v1/requests", "POST", bad_length, ADMIN)[0] == 400


def test_a_name_with_accents_can_sign_in(tmp_path):
    auth = Auth(str(tmp_path / "a.db"))
    auth.set_password("zoë", "correct horse")
    assert auth.login("Zoë", "correct horse", "10.0.0.1")


def test_parallel_guesses_dont_get_past_the_limit(tmp_path):
    auth = Auth(str(tmp_path / "a.db"))
    auth.set_password("admin", "correct horse")
    tried, real = [], auth._password_ok
    auth._password_ok = lambda p: tried.append(p) or real(p)
    threads = [threading.Thread(target=auth.login, args=("admin", f"guess {i}", "10.0.0.1")) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(tried) == 5


def test_local_no_auth_ignores_a_strange_host(web):  # noqa: F811
    """DNS rebinding: a website whose name is pointed at this machine reads as local."""
    app, base = web
    app.cfg.web.local_no_auth = True
    assert req(base, "/api/v1/queue")[0] == 200
    assert req(base, "/api/v1/queue", headers={"Host": "music.lan:7979"})[0] == 200
    assert req(base, "/api/v1/queue", headers={"Host": "evil.example.com"})[0] == 401


def test_server_errors_dont_show_their_insides(web):  # noqa: F811
    app, base = web
    app.lifecycle.last_syncs = lambda: 1 / 0
    status, _, body = req(base, "/api/v1/lifecycle/signals", headers=ADMIN)
    assert status == 500 and b"division" not in body


# -- keys limited to some users -------------------------------------------------------------


def limited(app):
    app.jobs._work = lambda item: None
    return {"X-Api-Key": app.keys.create("guest bot", "fetch", ["guest"])[1]}


def test_a_limited_key_cant_name_another_user_on_a_track(web):  # noqa: F811
    app, base = web
    key = limited(app)
    track = {"artist": "Example Band", "title": "Night Drive", "user": "me"}
    assert req(base, "/api/v1/requests", "POST", {"user": "guest", "tracks": [track]}, key)[0] == 403
    track["user"] = "guest"
    assert req(base, "/api/v1/requests", "POST", {"user": "guest", "tracks": [track]}, key)[0] == 202


def test_a_limited_key_doesnt_read_other_users_listening(web):  # noqa: F811
    app, base = web
    key = limited(app)
    job = app.jobs.submit([{"artist": "Example Band", "title": "Night Drive"}], "web", owner="user:me")
    for path in (
        "queue",
        "history",
        "lifecycle/signals",
        "lifecycle/cleanup",
        "library/loose/tracks",
        f"requests/{job}",
    ):
        assert req(base, f"/api/v1/{path}", headers=key)[0] == 403, path
    body = {"user": "guest", "tracks": [{"artist": "Example Band", "title": "Night Drive"}]}
    mine = json.loads(req(base, "/api/v1/requests", "POST", body, key)[2])["id"]
    assert req(base, f"/api/v1/requests/{mine}", headers=key)[0] == 200


# -- settings ----------------------------------------------------------------------------------


def test_not_a_number_isnt_a_budget(web):  # noqa: F811
    _, base = web
    for value in (b"NaN", b"Infinity"):
        body = b'{"section": "gate", "key": "size_per_day_gb", "value": ' + value + b"}"
        got = raw(base, b"POST /api/v1/settings HTTP/1.0\r\nX-Api-Key: " + KEY.encode()
                  + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)  # fmt: skip
        assert b" 400 " in got.split(b"\r\n")[0]


def test_the_file_checks_types(tmp_path):
    """local_no_auth = "false" is a text, and any text counts as true."""
    for text in ('[web]\nlocal_no_auth = "false"', '[server]\nport = "7979"', "[acquire]\nmax_parallel = 0"):
        (tmp_path / "c.toml").write_text(text)
        with pytest.raises(ValueError):
            config.load(str(tmp_path / "c.toml"))


def test_rules_of_the_wrong_shape_are_refused():
    from trawlerr.policy import parse_rules

    for rule in ({"when": ["starred"], "then": "keep"}, {"then": "keep", "name": 5}):
        with pytest.raises(ValueError):
            parse_rules([rule], "rules")


# -- the tracker gate ---------------------------------------------------------------------------


def gate_with(tmp_path, lidarr=None, mb=None, **settings):
    cfg = Config()
    cfg.users = [User("me", "k")]
    for k, v in settings.items():
        setattr(cfg.gate, k, v)
    return Gate(cfg, mb or FakeMB(), lidarr or FakeLidarr(), str(tmp_path / "g.db"), now=lambda: NOW)


def want(n, path=None):
    return {"path": path or f"/dl/{n}.mp3", "mbid": f"rec-{n}", "title": "T", "artist": "A", "navidrome_id": f"s{n}",
            "verdicts": {"me": {"verdict": "upgrade"}}}  # fmt: skip


def test_parallel_sends_keep_to_the_cap(tmp_path):
    lid = FakeLidarr()
    slow = lid.album
    lid.album = lambda rg: (time.sleep(0.1), slow(rg))[1]
    g = gate_with(tmp_path, lid, per_day=1)
    g.consider([want(1), want(2)])
    for r in g.requests():
        g._save({**r, "state": "approved"})
    threads = [threading.Thread(target=g.dispatch) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(1 for r in g.requests() if r["sent"]) == 1
    assert len(lid.added) == 1


def test_a_rejection_during_a_send_holds(tmp_path):
    lid = FakeLidarr()
    g = gate_with(tmp_path, lid)
    g.consider([want(1), want(2)])
    for r in g.requests():
        g._save({**r, "state": "approved"})
    _, second = (r["id"] for r in g.requests())
    real, rejecting = lid.album, []

    def album(rg):  # while the first is being sent, the admin rejects the second
        if not rejecting:
            rejecting.append(threading.Thread(target=g.decide, args=([second], "reject")))
            rejecting[0].start()
            time.sleep(0.2)
        return real(rg)

    lid.album = album
    g.dispatch()
    rejecting[0].join()
    assert g.get(second)["state"] in ("rejected", "adding")
    if g.get(second)["state"] == "adding":  # sent first after all: then the rejection was refused
        pytest.fail("sent an album the admin had rejected")


def test_judging_doesnt_undo_a_decision_made_meanwhile(tmp_path):
    g = gate_with(tmp_path)
    g.consider([want(1)])
    rid = g.requests()[0]["id"]

    class SlowMB(FakeMB):
        def album_for(self, mbid):
            g.decide([rid], "reject")
            return super().album_for(mbid)

    g.mb = SlowMB()
    g.consider([want(3, "/dl/another.mp3")])  # the same album, another track
    assert g.get(rid)["state"] == "rejected"


def test_an_alternative_already_closed_is_asked_for_again(tmp_path):
    g = gate_with(tmp_path)
    g.consider([want(1), want(2)])
    one, two = g.requests()
    g._save({**two, "state": "not_found"})
    alt = {k: two[k] for k in ("releasegroup", "title", "artist", "artist_mbid", "type")}
    g._save({**one, "options": [{**alt, "why": "studio"}]})
    g.decide([f"{one['id']}/1"], "approve")
    assert g.get(two["id"])["state"] in ("approved", "adding", "searching")


def test_a_switched_request_isnt_overwritten_by_the_album_it_left(tmp_path):
    g = gate_with(tmp_path)
    g.consider([want(1)])
    r = g.requests()[0]
    other = {
        "releasegroup": "rg-9",
        "title": "Studio",
        "artist": "Example Band",
        "artist_mbid": "ar-1",
        "type": "Album",
    }
    g._save({**r, "options": [{**other, "why": "studio"}]})
    g.decide([f"{r['id']}/1"], "approve")
    g.consider([want(3, "/dl/another.mp3")])  # its album is the one the request left
    assert {x["releasegroup"]: x["state"] for x in g.requests()} == {"rg-9": g.get(r["id"])["state"], "rg-1": "held"}
    assert g.get(r["id"])["releasegroup"] == "rg-9"


# -- judging and removing --------------------------------------------------------------------------


def life(tmp_path, tracks, songs, per_user=None, playlists=None, users=("me",), gate=False):
    cfg = Config()
    cfg.lifecycle.loose_library = "Loose tracks"
    cfg.users = [User(u, f"{u}-key") for u in users]
    nav = FakeNav(
        [("Loose tracks", songs), ("Music", [])], per_user or {}, playlists or {}, {f"{u}-key": u for u in users}
    )
    lc = Lifecycle(cfg, nav, FakeLibrary(tracks), FakeJobs({}), str(tmp_path / "l.db"), now=lambda: NOW)
    return cfg, nav, lc


LOOSE = {"path": "/dl/a.mp3", "title": "Night Drive", "artist": "Example Band", "mbid": ""}


def test_a_song_gone_from_navidrome_isnt_judged_by_its_old_id(tmp_path):
    songs = [song("old", "Night Drive", 90)]
    _, _, lc = life(tmp_path, [LOOSE], songs, {"me-key": {"new": {"playCount": 9}, "old": {"playCount": 9}}})
    lc.jobs = FakeJobs({"/dl/a.mp3": "old"})
    lc.sync()
    assert not lc.decide()["purge"]
    songs[0] = song("new", "Night Drive", 90)  # Navidrome gave it another ID, its plays along with it
    lc.now = lambda: NOW + 60
    lc.sync()
    assert not lc.decide()["purge"]


def test_a_user_taken_out_of_the_config_no_longer_counts(tmp_path):
    cfg, nav, lc = life(tmp_path, [LOOSE], [song("s", "Night Drive", 90)], users=("me", "guest"))
    nav.fail.add("guest-key")
    lc.sync()
    assert lc.decide()["waiting_for"] == ["guest"]
    cfg.users = cfg.users[:1]
    lc.sync()
    assert "waiting_for" not in lc.decide() and len(lc.decide()["purge"]) == 1


def test_an_owner_who_couldnt_be_named_once_doesnt_hold_things_up(tmp_path):
    cfg, nav, lc = life(tmp_path, [LOOSE], [song("s", "Night Drive", 90)])
    cfg.users, nav.names["owner-key"] = [], "me"
    nav.username, real = lambda: 1 / 0, nav.username
    lc.sync()
    nav.username = real
    lc.sync()
    assert "waiting_for" not in lc.decide() and len(lc.decide()["purge"]) == 1


class OneSuperseded:
    def __init__(self, item):
        self.item = item

    def requests(self, states=None):
        return []

    def run(self, upgrades):
        pass

    def superseded(self, songs):
        return [self.item]


def test_the_loose_copy_stays_if_a_playlist_couldnt_be_moved(tmp_path):
    from trawlerr.lifecycle import track_id

    playlist = {"id": "p", "name": "Mine", "owner": "me", "songs": ["s"]}
    _, _, lc = life(tmp_path, [LOOSE], [song("s", "Night Drive", 9)], playlists={"me-key": [playlist]})
    lc.sync()
    item = {"id": track_id("/dl/a.mp3"), "path": "/dl/a.mp3", "title": "Night Drive", "artist": "Example Band",
            "album": "x", "old_song": "s", "new_song": "n"}  # fmt: skip
    lc.gate = OneSuperseded(item)
    FakeNav.replace_playlist, was = lambda *a: 1 / 0, FakeNav.replace_playlist
    try:
        out = lc.remove([item["id"]])
    finally:
        FakeNav.replace_playlist = was
    assert not out["removed"] and not lc.library.unregistered


def test_duplicates_wait_while_a_users_signals_are_missing(tmp_path):
    songs = [song("s1", "Night Drive", 9), song("s2", "Night Drive", 9)]
    _, nav, lc = life(tmp_path, [LOOSE, {**LOOSE, "path": "/dl/b.mp3"}], songs, users=("me", "guest"))
    nav.fail.add("guest-key")
    lc.sync()
    assert {t["duplicate"] for t in lc.decide()["duplicates"]} == {"kept", "check by hand"}


def test_a_same_named_song_on_another_album_doesnt_supersede(tmp_path):
    g = gate_with(tmp_path)
    g.consider([want(1)])
    r = g.requests()[0]
    r["tracks"][0].update(title="Night Drive", artist="Example Band")
    g._save({**r, "state": "imported"})
    live = {"song_id": "x", "title": "Night Drive", "artist": "Example Band", "mbid": "other", "album": "Live at Home"}
    assert g.superseded([live]) == []
    assert len(g.superseded([{**live, "album": "First Album (Deluxe Edition)"}])) == 1


# -- files ----------------------------------------------------------------------------------------


def store_at(tmp_path, *paths):
    db = make_store(str(tmp_path / "loose.db"), [(str(p), {"title": "Night Drive"}) for p in paths])
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version")
    lib = MusefsLibrary(config.Library(loose_db=db, other_dbs=[]))
    lib.downloads_dir = str(tmp_path / "dl")
    return lib, db


@pytest.fixture
def common(monkeypatch):
    store = pytest.importorskip("musefs_common.store")
    monkeypatch.setattr(store, "check_schema_version", lambda conn: None)


def test_only_files_in_the_downloads_folder_are_deleted(tmp_path, common):
    outside = tmp_path / "music" / "a.flac"
    outside.parent.mkdir()
    outside.write_text("x")
    lib, _ = store_at(tmp_path, outside)
    with pytest.raises(RuntimeError):
        lib.unregister(str(outside))
    assert outside.exists()


def test_a_file_that_cant_be_deleted_stays_registered(tmp_path, common, monkeypatch):
    f = tmp_path / "dl" / "a.flac"
    f.parent.mkdir()
    f.write_text("x")
    lib, db = store_at(tmp_path, f)
    monkeypatch.setattr(os, "remove", lambda p: (_ for _ in ()).throw(PermissionError("read-only")))
    with pytest.raises(OSError):
        lib.unregister(str(f))
    assert sqlite3.connect(db).execute("SELECT count(*) FROM tracks").fetchone() == (1,)


def test_the_downloads_folder_itself_stays(tmp_path, common):
    f = tmp_path / "dl" / "a.flac"
    f.parent.mkdir()
    f.write_text("x")
    lib, _ = store_at(tmp_path, f)
    lib.unregister(str(f))
    assert not f.exists() and f.parent.is_dir()


# -- downloads --------------------------------------------------------------------------------------

CAND = Candidate("peer", "music\\Example Band\\Night Drive.flac", 10, "flac", 200.0, True, 0, 1000)


class Shares(Slskd):
    def __init__(self, folder, answers):
        self.downloads_dir, self.answers, self.queued = str(folder), list(answers), 0

    def enqueue(self, *a):
        self.queued += 1

    def cancel(self, *a):
        pass

    def _call(self, method, path, body=None, **kw):
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return {"directories": [{"files": a}]}


def acquirer(slskd):
    t = [0.0]
    return Acquirer(Config(), None, slskd, None, None, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))


def rec_of(state, **kw):
    return {"id": "1", "filename": CAND.filename, "state": state, **kw}


def arrived(tmp_path):
    f = tmp_path / "Example Band" / "Night Drive.flac"
    f.parent.mkdir()
    f.write_text("0123456789")
    return str(f)


def test_a_moment_without_slskd_doesnt_fail_the_track(tmp_path):
    path = arrived(tmp_path)
    s = Shares(tmp_path, [OSError("refused"), HttpError(503, "x"), [rec_of("Completed, Succeeded")]])
    assert acquirer(s)._download(CAND, 1000) == (path, None)


def test_an_older_failed_try_at_the_same_file_isnt_this_one(tmp_path):
    path = arrived(tmp_path)
    old = rec_of("Completed, Errored", requestedAt="2026-01-01T00:00:00")
    s = Shares(tmp_path, [[old, rec_of("InProgress", requestedAt="2026-02-01T00:00:00")],
                          [old, rec_of("Completed, Succeeded", requestedAt="2026-02-01T00:00:00")]])  # fmt: skip
    assert acquirer(s)._download(CAND, 1000) == (path, None)


def test_a_parked_file_that_arrived_isnt_queued_again(tmp_path):
    arrived(tmp_path)
    s = Shares(tmp_path, [[]])  # slskd has cleared its finished downloads
    parked = {"cand": CAND.__dict__, "until": time.time() + 99, "window": 99}
    assert acquirer(s).poll_parked(parked) == ("done", None) and not s.queued


# -- requests -------------------------------------------------------------------------------------------


class Idle:
    def __init__(self):
        self.cancelled = []

    def cancel_parked(self, parked):
        self.cancelled.append(parked)

    def reject(self, path, source, ctx):
        raise RuntimeError(f"{path} isn't in the loose library")


def seeded(tmp_path, state, ctx=None, result=None, updated=None):
    jobs = Jobs(str(tmp_path / "j.db"), Idle())
    jobs._exec("INSERT INTO jobs (id, created, client) VALUES ('ab', 1, 'x')")
    for n, at in enumerate(updated or [time.time()]):
        jobs._exec(
            "INSERT INTO items (job_id, position, request, state, updated, ctx, result) VALUES ('ab', ?, ?, ?, ?, ?, ?)",
            (
                n,
                '{"artist": "Example Band", "title": "Night Drive"}',
                state,
                at,
                json.dumps(ctx or {}),
                json.dumps(result),
            ),
        )
    return jobs


def test_a_bad_retry_leaves_the_download_waiting(tmp_path):
    jobs = seeded(tmp_path, "waiting_for_uploader", {"parked": {"until": 1}})
    with pytest.raises(ValueError):
        jobs.decide("ab", 0, {"action": "retry"})
    assert not jobs.acquirer.cancelled


def test_true_isnt_a_candidate_number(tmp_path):
    cand = {**CAND.__dict__}
    proposal = {"searched_at": time.time(), "rec": {}, "candidates": [cand, cand]}
    jobs = seeded(tmp_path, "awaiting_review", {"proposal": proposal})
    with pytest.raises(ValueError):
        jobs.decide("ab", 0, {"action": "pick", "candidate": True})


def test_rejecting_a_file_already_gone_says_so(tmp_path):
    jobs = seeded(tmp_path, "fetched", result={"path": "/dl/gone.flac"})
    with pytest.raises(Conflict):
        jobs.decide("ab", 0, {"action": "reject"})


def test_one_damaged_review_doesnt_stop_the_sweep(tmp_path):
    jobs = seeded(tmp_path, "awaiting_review", {"proposal": {"searched_at": "x"}}, updated=[1, 2])
    ctx = json.dumps({"proposal": {"searched_at": 1, "rec": {}, "candidates": []}})
    jobs._exec("UPDATE items SET ctx = ? WHERE position = 1", (ctx,))
    jobs.sweep()
    assert [r["state"] for r in jobs._query("SELECT state FROM items")] == ["expired", "expired"]


def test_a_request_is_stored_whole_or_not_at_all(tmp_path):
    jobs = seeded(tmp_path, "failed")
    track = {"artist": "Example Band", "title": "Night Drive"}
    jobs._exec(
        "CREATE TRIGGER full BEFORE INSERT ON items WHEN NEW.position = 1 BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    with pytest.raises(sqlite3.Error):
        jobs.submit([track, track])
    assert len(jobs._query("SELECT * FROM jobs")) == 1


def test_history_pages_dont_skip_tracks_finished_together(tmp_path):
    jobs = seeded(tmp_path, "failed", updated=[5.0] * 5)
    seen, before = [], None
    for _ in range(3):
        page = jobs.history(2, before)
        seen += [t["n"] for t in page]
        before = page[-1]["cursor"]
    assert sorted(seen) == [0, 1, 2, 3, 4]


def test_names_cant_drive_the_terminal(capsys):
    from trawlerr import cli

    cli.print("a\x1b[2Jb\x9bc")
    assert "\x1b" not in capsys.readouterr().out


def test_a_bot_cant_delete_what_someone_likes(web):  # noqa: F811
    app, base = web
    key = {"X-Api-Key": app.keys.create("bot")[1]}
    app.jobs._work = lambda item: None
    body = {"tracks": [{"artist": "Example Band", "title": "Night Drive"}]}
    job = json.loads(req(base, "/api/v1/requests", "POST", body, key)[2])["id"]
    app.jobs._exec("UPDATE items SET state = 'fetched', result = ?", ('{"path": "/dl/a.mp3", "navidrome_id": "s"}',))
    app.lifecycle.conn.execute("INSERT INTO nd_user_songs VALUES ('me', 's', 1, 1, 5, NULL)")
    app.lifecycle.conn.commit()
    deleted = []
    app.acquirer.reject = lambda *a: deleted.append(a)
    path = f"/api/v1/requests/{job}/tracks/0"
    assert req(base, path, "POST", {"action": "reject"}, key)[0] == 409 and not deleted
    assert req(base, path, "POST", {"action": "reject"}, ADMIN)[0] == 202 and deleted


# -- an answer from Lidarr that never came ---------------------------------------------


class LidarrServer:
    """Lidarr as its real client sees it; `fail` maps "METHOD /path" to an error that is
    raised once the change was carried out (after=True) or instead of it."""

    def __init__(self, monkeypatch):
        self.albums, self.queue, self.calls, self.fail, self.after = {}, [], [], {}, True
        monkeypatch.setattr("trawlerr.lidarr.http_json", self)

    def __call__(self, method, url, *, headers=None, body=None, retries=0, timeout=60):
        path, _, query = url.split("/api/v1", 1)[1].partition("?")
        call = f"{method} {path}"
        self.calls.append((call, retries))
        error = self.fail.get(call)
        if error and not self.after:
            raise error
        out = self.answer(call, query, body)
        if error:
            raise error
        return out

    def answer(self, call, query, body):
        if call == "GET /album":
            rg = query.split("=")[1]
            return [self.albums[rg]] if rg in self.albums else []
        if call == "GET /artist":
            return [{"id": 1}]
        if call == "GET /album/lookup":
            return [{"foreignAlbumId": query.split("%3A")[1]}]
        if call == "POST /album":
            self.albums[body["foreignAlbumId"]] = {"id": len(self.albums) + 1, "statistics": {}}
            return self.albums[body["foreignAlbumId"]]
        if call == "GET /queue/details":
            return self.queue
        return {}


@pytest.fixture
def two_albums(tmp_path, monkeypatch):
    """Two approved albums, room for one a day, and Lidarr's real client."""
    server = LidarrServer(monkeypatch)
    g = gate_with(tmp_path, Lidarr(config.LidarrCfg(url="http://lidarr", api_key="k")), per_day=1)
    for i in (1, 2):
        g._save({"id": f"a{i}", "releasegroup": f"rg-{i}", "title": "T", "artist": "A", "artist_mbid": "ar", "type": "Album",
                 "requested_by": ["me"], "tracks": [], "state": "approved", "created": i, "options": []})  # fmt: skip
    return g, server


@pytest.mark.parametrize("call", ["POST /album", "PUT /album/monitor", "POST /command"])
def test_an_album_lidarr_may_have_taken_counts_toward_the_cap(two_albums, call):
    g, server = two_albums
    server.fail[call] = TimeoutError("timed out")
    g.dispatch()
    assert g.usage()["day"]["albums"] == 1 and "rg-2" not in server.albums
    server.fail.clear()
    g.dispatch()  # known now: it goes through on its own place, and the other still waits
    assert g.get("a1")["state"] == "searching" and g.usage()["day"]["albums"] == 1
    assert g.get("a2")["state"] == "approved" and "rg-2" not in server.albums


def test_a_download_that_started_is_followed_not_searched_again(two_albums):
    g, server = two_albums
    server.fail["POST /command"] = TimeoutError("timed out")
    g.dispatch()
    server.fail.clear()
    server.queue, server.calls = [{"albumId": 1, "size": 5}], []
    g.dispatch()
    assert g.get("a1")["state"] == "searching" and g.get("a1")["size"] == 5
    assert ("POST /command", 0) not in server.calls


@pytest.mark.parametrize(
    ("call", "error"),
    [
        ("GET /album/lookup", TimeoutError("timed out")),  # only a question: nothing was changed
        ("POST /album", HttpError(400, "x")),
        ("POST /album", OSError(ConnectionRefusedError("refused"))),
    ],
)
def test_an_album_lidarr_surely_didnt_take_uses_no_room(two_albums, call, error):
    import urllib.error

    g, server = two_albums
    server.after = False
    server.fail[call] = urllib.error.URLError(error.args[0]) if type(error) is OSError else error
    g.dispatch()
    assert g.usage()["day"]["albums"] == 0
    server.fail.clear()
    g.dispatch()
    assert g.usage()["day"]["albums"] == 1


def test_rejecting_a_maybe_sent_album_still_counts_it(two_albums):
    g, server = two_albums
    server.fail["POST /command"] = TimeoutError("timed out")
    g.dispatch()
    g.decide(["a1"], "reject")
    server.fail.clear()
    g.dispatch()
    assert g.usage()["day"]["albums"] == 1 and "rg-2" not in server.albums


def test_a_stop_in_the_middle_of_a_send_still_counts_it(two_albums):
    g, server = two_albums
    server.fail["POST /command"] = KeyboardInterrupt()  # the process ends here
    with pytest.raises(KeyboardInterrupt):
        g.dispatch()
    assert g.usage()["day"]["albums"] == 1


def test_changes_in_lidarr_are_sent_once(two_albums):
    g, server = two_albums
    g.dispatch()
    assert {n for call, n in server.calls if not call.startswith("GET")} == {0}


# -- Qwen's third review (0.16.2) --------------------------------------------------------


def test_a_bot_cant_delete_a_file_nobody_could_be_asked_about(web):  # noqa: F811
    """No Navidrome song known for the file: whether someone likes it can't be told."""
    app, base = web
    key = {"X-Api-Key": app.keys.create("bot")[1]}
    app.jobs._work = lambda item: None
    body = {"tracks": [{"artist": "Example Band", "title": "Night Drive"}]}
    job = json.loads(req(base, "/api/v1/requests", "POST", body, key)[2])["id"]
    app.jobs._exec("UPDATE items SET state = 'fetched', result = ?", ('{"path": "/dl/a.mp3"}',))
    deleted = []
    app.acquirer.reject = lambda *a: deleted.append(a)
    path = f"/api/v1/requests/{job}/tracks/0"
    assert req(base, path, "POST", {"action": "reject"}, key)[0] == 409 and not deleted
    assert req(base, path, "POST", {"action": "reject"}, ADMIN)[0] == 202 and deleted


def test_a_limited_key_doesnt_read_albums_or_the_fetched_list(web):  # noqa: F811
    app, base = web
    key = limited(app)
    for path in ("albums", "loose?since=0", "ui/badges", "lifecycle/removed"):
        assert req(base, f"/api/v1/{path}", headers=key)[0] == 403, path


def test_following_albums_doesnt_read_every_old_request_each_time(tmp_path):
    g = gate_with(tmp_path)
    for i in range(300):
        g._save({"id": f"a{i}", "releasegroup": f"rg-{i}", "title": "T", "artist": "A", "artist_mbid": "ar", "type": "Album",
                 "requested_by": ["me"], "tracks": [], "state": "searching" if i < 10 else "imported", "created": i,
                 "sent": NOW, "size": 1, "options": []})  # fmt: skip
    read = []
    real = g._row
    g._row = lambda r: read.append(1) or real(r)
    g.dispatch()
    g.poll()
    assert len(read) < 700  # one listing and one look at each open one, not 10 x 300
