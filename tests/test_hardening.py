"""Guards added after the 0.8.0 review: request limits, identities, paths, stuck work."""

import inspect
import json
import logging
import os
import re
import socket
import sqlite3
from types import SimpleNamespace

import pytest
from test_web import KEY, req, web  # noqa: F401 - fixture

from trawlerr import api, status
from trawlerr.acquire import Acquirer
from trawlerr.config import Config, Library
from trawlerr.jobs import Jobs
from trawlerr.library import MusefsLibrary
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


def seed(jobs, items):
    """Tracks straight into the store (no worker picks them up): [(state, ctx text)]."""
    jobs._exec("INSERT INTO jobs (id, created, client) VALUES ('j1', ?, 'test')", (jobs.now(),))
    for n, (state, ctx) in enumerate(items, 1):
        jobs._exec(
            "INSERT INTO items (job_id, position, request, state, updated, ctx) VALUES ('j1', ?, ?, ?, ?, ?)",
            (n, json.dumps({"artist": "Example Band", "title": f"Track {n}"}), state, jobs.now(), ctx),
        )


def test_a_track_that_breaks_is_failed_not_left_working(tmp_path):
    class Boom:
        def acquire(self, *a):
            raise AssertionError("never reached")

    jobs = Jobs(str(tmp_path / "j.db"), Boom(), 1)
    jobs.shutdown()
    jid = "j1"
    seed(jobs, [("working", "{not json")])  # a damaged context just reads as empty...
    jobs._exec("UPDATE items SET request = '{not json'")  # ...but a damaged request can't run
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
    # allowed: asking, answering, looking songs up
    assert req(base, "/api/v1/library/check?artist=A&title=T", headers=bot)[0] != 403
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
    # every route that reads is closed to a bot, unless it's one of these
    source = inspect.getsource(api.make_handler)
    reads = set(re.findall(r'method == "GET" and path == "(/api/v1/[^"]+)"', source)) - {"/api/v1/health"}
    assert len(reads) > 12
    may = {path for path in reads if req(base, path, headers=bot)[0] != 403}
    assert may == {"/api/v1/library/check", "/api/v1/recordings", "/api/v1/lifecycle/blocks"}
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


def test_saved_reviews_and_parked_downloads_from_other_versions(tmp_path):
    """A proposal or parked download saved in a shape this version can't read ends
    the track with a reason; an extra field from a newer shape is just ignored."""
    from trawlerr.acquire import Result

    class Acq:
        def poll_parked(self, parked):
            from trawlerr import matcher
            from trawlerr.util import revive

            revive(matcher.Candidate, parked.get("cand"))  # what the real one does first
            return "wait", ""

        def parked_failed(self, parked, detail):
            return Result("not_found", detail)

    jobs = Jobs(str(tmp_path / "j.db"), Acq(), 1)
    jobs.shutdown()
    old_review = {"proposal": {"searched_at": jobs.now(), "candidates": "not a list"}}
    old_parked = {"parked": {"cand": {"username": "u"}, "until": jobs.now() + 999}}
    rec = {"mbid": "", "title": "Newer Review", "artist": "Example Band", "a_field_from_later": 1}
    cand = {"username": "u", "filename": "f.flac", "size": 1, "fmt": "flac", "length": 200.0, "free_slot": True}
    cand |= {"queue_length": 0, "upload_speed": 1, "something_new": True}
    newer = {"proposal": {"searched_at": jobs.now(), "rec": rec, "candidates": [cand], "alternatives": []}}
    seed(
        jobs,
        [
            ("awaiting_review", json.dumps(old_review)),
            ("waiting_for_uploader", json.dumps(old_parked)),
            ("awaiting_review", json.dumps(newer)),
        ],
    )
    job = "j1"
    t = jobs.get(job)["tracks"]
    assert t[0]["state"] == "expired" and "another trawlerr version" in t[0]["reason"]
    assert t[2]["state"] == "awaiting_review" and t[2]["review"]["candidates"][0]["format"] == "FLAC"
    jobs._sweep_parked()
    t = jobs.get(job)["tracks"]
    assert t[1]["state"] == "not_found" and "another trawlerr version" in t[1]["reason"]
    from trawlerr import matcher
    from trawlerr.musicbrainz import Recording
    from trawlerr.util import StoredStateError, revive

    assert revive(Recording, rec).title == "Newer Review" and revive(matcher.Candidate, cand).username == "u"
    with pytest.raises(StoredStateError):
        revive(Recording, {"title": "no artist or mbid"})


def test_old_history_and_cache_are_pruned(tmp_path):
    from trawlerr.musicbrainz import Cache

    clock = [1_000_000_000.0]
    jobs = Jobs(str(tmp_path / "j.db"), object(), 1, now=lambda: clock[0])
    jobs.shutdown()
    jobs._exec("INSERT INTO jobs (id, created, client) VALUES ('j1', ?, 'test')", (clock[0],))
    for n, state in enumerate(("fetched", "not_found", "queued"), 1):
        jobs._exec(
            "INSERT INTO items (job_id, position, request, state, updated) VALUES ('j1', ?, '{}', ?, ?)",
            (n, state, clock[0]),
        )
    cache = Cache(str(tmp_path / "j.db"), now=lambda: clock[0])
    cache.put("old", {"x": 1})
    jobs.housekeeping.append(cache.prune)
    assert jobs.prune() == 0  # nothing old yet
    clock[0] += 181 * 86400
    cache.put("new", {"x": 2})
    assert jobs.prune() == 1  # only the miss
    assert sorted(r["state"] for r in jobs._query("SELECT state FROM items")) == ["fetched", "queued"]
    assert cache.get("old") is None and cache.conn.execute("SELECT count(*) FROM mb_cache").fetchone()[0] == 1
    jobs.keep_history_days = 0
    jobs._exec("UPDATE items SET state = 'failed'")
    assert jobs.prune() == 0  # 0 keeps everything


def test_the_remembered_backfill_runs_once(tmp_path):
    from trawlerr.remembered import Remembered

    calls = []

    class Rem(Remembered):
        def remember(self, *a):
            calls.append(a)

    db = str(tmp_path / "j.db")
    jobs = Jobs(db, object(), 1, remembered=Rem(db))
    jobs.shutdown()
    seed(jobs, [("fetched", "{}")])
    jobs._exec("UPDATE items SET result = ?", (json.dumps({"path": "/dl/a.flac"}),))
    jobs._exec("DELETE FROM jobs_meta")
    Jobs(db, object(), 1, remembered=Rem(db)).shutdown()  # first start of 0.14 on an old database
    Jobs(db, object(), 1, remembered=Rem(db)).shutdown()  # every start after that
    assert len(calls) == 1


def test_fetched_paths_are_kept_in_their_own_table(tmp_path):
    db = str(tmp_path / "j.db")
    jobs = Jobs(db, object(), 1)
    jobs.shutdown()
    seed(jobs, [("fetched", "{}"), ("fetched", "{}"), ("not_found", "{}")])
    ids = [r["id"] for r in jobs._query("SELECT id FROM items ORDER BY position")]
    for i, (path, sid) in zip(ids, (("/dl/a.flac", "n1"), ("/dl/a.flac", "n2"), ("/dl/b.flac", None)), strict=True):
        jobs._exec(
            "UPDATE items SET result = ?, updated = ? WHERE id = ?",
            (json.dumps({"path": path, "navidrome_id": sid}), ids.index(i), i),
        )
    jobs._exec("DELETE FROM jobs_meta")
    jobs = Jobs(db, object(), 1)  # an older database: filled once from the history
    jobs.shutdown()
    assert jobs.song_ids_by_path() == {"/dl/a.flac": "n2"}  # the newest fetch of a path wins; misses don't count
    plan = jobs._query("EXPLAIN QUERY PLAN SELECT * FROM items WHERE state = 'fetched' AND updated >= 0")
    assert any("items_state_updated" in r["detail"] for r in plan)


def test_deleting_needs_to_know_where(tmp_path):
    song, inside = tmp_path / "mine.flac", tmp_path / "downloads" / "them" / "a.flac"
    inside.parent.mkdir(parents=True)
    for f in (song, inside):
        f.write_text("x")
    library = MusefsLibrary(Library(loose_db=str(tmp_path / "l.db"), other_dbs=[]))
    with pytest.raises(RuntimeError, match="isn't known"):
        library.unregister(str(song))
    one = Acquirer.__new__(Acquirer)
    for where in (None, str(tmp_path / "downloads")):
        one.slskd = SimpleNamespace(downloads_dir=where)
        one._discard(str(song))
        assert song.exists()
    one._discard(str(inside))
    assert not inside.parent.exists() and song.exists()


def test_what_goes_out_with_an_answer(web):  # noqa: F811
    app, base = web
    app.auth.set_password("me", "a long enough password")
    head = req(base, "/api/v1/queue", headers={"X-Api-Key": KEY})[1]
    assert head["Cache-Control"] == "no-store" and head["Server"].strip() == "trawlerr"
    login = {"username": app.auth.username(), "password": "a long enough password"}
    ours = {"X-Trawlerr-Request": "1"}
    assert "Secure" not in req(base, "/api/v1/login", "POST", login, ours)[1]["Set-Cookie"]
    tls = ours | {"X-Forwarded-Proto": "https"}
    assert req(base, "/api/v1/login", "POST", login, tls)[1]["Set-Cookie"].endswith("; Secure")
    odd = {"X-Api-Key": KEY, "Transfer-Encoding": "chunked"}
    assert req(base, "/api/v1/requests", "POST", {}, odd)[0] == 400


def test_open_to_the_network_is_said(web, caplog):  # noqa: F811
    app, _ = web
    assert "Sign-in" not in [c["name"] for c in status.health(app)]
    app.cfg.web.local_no_auth = True
    (said,) = [c for c in status.health(app) if c["name"] == "Sign-in"]
    assert said["state"] == "warn" and "without signing in" in said["detail"]
    api.serve(app, "127.0.0.1", 0).server_close()
    assert "local_no_auth is on" in caplog.text
