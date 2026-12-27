import io

"""The whole service over HTTP, with fake slskd and Navidrome servers and the real musefs."""

import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import make_flac, make_store

from trawlerr.api import serve
from trawlerr.app import App
from trawlerr.config import Config
from trawlerr.musicbrainz import Recording

MBID_OWNED = "aaaaaaaa-0000-0000-0000-000000000001"
MBID_FETCH = "aaaaaaaa-0000-0000-0000-000000000002"


class FakeMB:
    def identify(self, artist=None, title=None, mbid=None, length_s=None, album=None, isrc=None):
        if title == "Owned Song":
            return Recording(MBID_OWNED, "Owned Song", "Known Artist", length_s=200)
        if title == "Maple Leaf Rag":
            return Recording(
                MBID_FETCH,
                "Maple Leaf Rag",
                "Scott Joplin",
                ["pa1"],
                3.0,
                "Classic Rags, Vol. 1 & 2",
                "rel1",
                "rg1",
                "Scott Joplin",
                "2013",
            )
        return None


def start(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def fake_slskd(downloads, responses_for):
    state = {"transfers": {}, "cancelled": [], "enqueued": [], "polls": {}}
    lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj=None):
            body = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"null")

        def do_POST(self):
            assert self.headers["X-API-Key"] == "slskd-key"
            if self.path == "/api/v0/searches":
                b = self._body()
                state.setdefault("searches", {})[b["id"]] = b["searchText"]
                return self._json(200, {"id": b["id"]})
            m = re.fullmatch(r"/api/v0/transfers/downloads/(.+)", self.path)
            user = urllib.request.unquote(m.group(1))
            for f in self._body():
                state["enqueued"].append((user, f["filename"]))
                state["transfers"][(user, f["filename"])] = {
                    "id": f"t-{user}",
                    "filename": f["filename"],
                    "state": "Queued, Remotely",
                    "bytesTransferred": 0,
                }
            return self._json(201)

        def do_GET(self):
            m = re.fullmatch(r"/api/v0/searches/([^/]+)(/responses)?", self.path)
            if m:
                text = state["searches"][m.group(1)]
                return self._json(200, responses_for(text) if m.group(2) else {"isComplete": True})
            m = re.fullmatch(r"/api/v0/transfers/downloads/(.+)", self.path)
            user = urllib.request.unquote(m.group(1))
            files = []
            with lock:  # two polls at once mustn't deliver a file twice
                for (u, fn), t in state["transfers"].items():
                    if u != user:
                        continue
                    n = state["polls"][(u, fn)] = state["polls"].get((u, fn), 0) + 1
                    if user == "good-user":
                        if n == 2:
                            t.update(state="InProgress", bytesTransferred=10)
                        elif n >= 3 and t["state"] != "Completed, Succeeded":
                            parts = fn.split("\\")
                            make_flac(os.path.join(downloads, parts[-2], parts[-1]))
                            t["state"] = "Completed, Succeeded"
                    files.append(t)
            return self._json(200, {"username": user, "directories": [{"directory": "x", "files": files}]})

        def do_DELETE(self):
            if "/transfers/" in self.path:
                state["cancelled"].append(self.path)
            return self._json(204)

    srv, url = start(H)
    return srv, url, state


def fake_navidrome(loose_db):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            name = self.path.split("?")[0].rsplit("/", 1)[-1]
            ok = {"status": "ok"}
            if name == "getScanStatus":
                ok["scanStatus"] = {"scanning": False}
            if name == "search3":
                songs = []
                conn = sqlite3.connect(loose_db)
                for (v,) in conn.execute("SELECT value FROM tags WHERE key = 'musicbrainz_trackid'"):
                    songs.append(
                        {
                            "id": "nd-" + v[-4:],
                            "title": "Maple Leaf Rag",
                            "artist": "Scott Joplin",
                            "musicBrainzId": v,
                        }
                    )
                ok["searchResult3"] = {"song": songs}
            body = json.dumps({"subsonic-response": ok}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    return start(H)


def call(base, method, path, key="api-key-0123456789", body=None):
    req = urllib.request.Request(
        base + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Api-Key": key, "Content-Type": "application/json"} if key else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_full_flow(tmp_path, musefs_bin):
    downloads = str(tmp_path / "soulseek")
    os.makedirs(downloads)
    main_db = make_store(
        str(tmp_path / "library.db"),
        [("/m/owned.flac", {"title": "Owned Song", "artist": "Known Artist", "musicbrainz_trackid": MBID_OWNED})],
    )
    loose_db = str(tmp_path / "loose.db")

    def responses_for(text):
        # like the real server's blocked phrases: any search naming the artist is dropped
        if "maple leaf rag" not in text or "joplin" in text:
            return []
        base = "Music\\Scott Joplin\\Classic Rags\\08 - Maple Leaf Rag"
        return [  # the stuck FLAC ranks first, the good MP3 second, a wrong-length file never
            {
                "username": "stuck-user",
                "hasFreeUploadSlot": True,
                "queueLength": 0,
                "uploadSpeed": 2_000_000,
                "files": [{"filename": base + ".flac", "extension": "flac", "size": 30_000, "length": 3}],
            },
            {
                "username": "good-user",
                "hasFreeUploadSlot": True,
                "queueLength": 0,
                "uploadSpeed": 900_000,
                "files": [{"filename": base + ".flac", "extension": "flac", "size": 0, "length": 3, "bitRate": None}],
            },
            {  # same title by someone else: fast and FLAC, but the artist isn't in the path
                "username": "other-artist",
                "hasFreeUploadSlot": True,
                "queueLength": 0,
                "uploadSpeed": 9_000_000,
                "files": [
                    {
                        "filename": "Music\\Someone Else\\Maple Leaf Rag.flac",
                        "extension": "flac",
                        "size": 1,
                        "length": 3,
                    }
                ],
            },
            {
                "username": "wrong-user",
                "hasFreeUploadSlot": True,
                "queueLength": 0,
                "uploadSpeed": 9_000_000,
                "files": [{"filename": base + ".flac", "extension": "flac", "size": 1, "length": 400}],
            },
        ]

    s_srv, s_url, s_state = fake_slskd(downloads, responses_for)
    n_srv, n_url = fake_navidrome(loose_db)

    cfg = Config()
    cfg.server.api_key = "api-key-0123456789"
    cfg.server.database = str(tmp_path / "trawlerr.db")
    cfg.slskd.url, cfg.slskd.api_key, cfg.slskd.downloads_dir = s_url, "slskd-key", downloads
    cfg.slskd.search_interval_s = 0
    cfg.library.musefs_binary, cfg.library.loose_db, cfg.library.other_dbs = musefs_bin, loose_db, [main_db]
    cfg.navidrome.url, cfg.navidrome.api_key = n_url, "nd-key"
    cfg.acquire.start_timeout_s = 0.3
    app = App(cfg, mb=FakeMB(), sleep=lambda s: time.sleep(0.02))
    httpd = serve(app, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert call(base, "GET", "/api/v1/health", key=None)[0] == 200
        assert call(base, "GET", "/api/v1/loose", key="wrong")[0] == 401
        assert call(base, "POST", "/api/v1/requests", body={"tracks": [{"title": "no artist"}]})[0] == 400

        code, job = call(
            base,
            "POST",
            "/api/v1/requests",
            body={
                "client": "test",
                "tracks": [
                    {"artist": "Known Artist", "title": "Owned Song"},
                    {"artist": "Scott Joplin", "title": "Maple Leaf Rag"},
                    {"artist": "Nobody", "title": "Nothing Here"},
                ],
            },
        )
        assert code == 202
        for _ in range(300):
            _, status = call(base, "GET", f"/api/v1/requests/{job['id']}")
            if status["done"]:
                break
            time.sleep(0.1)
        owned, fetched, missing = status["tracks"]
        assert status["done"] and owned["state"] == "in_library"
        assert fetched["state"] == "fetched", fetched
        assert fetched["source"]["user"] == "good-user" and fetched["navidrome_id"] == "nd-0002"
        assert missing["state"] == "not_found"
        # the stuck download was cancelled; the wrong-length file was never tried
        assert any("stuck-user" in c for c in s_state["cancelled"])
        assert all(u not in ("wrong-user", "other-artist") for u, _ in s_state["enqueued"])
        # the artist searches came back empty, so the title-only search found it
        assert "maple leaf rag" in s_state["searches"].values()
        # tags went into the loose store from MusicBrainz, not from the file
        conn = sqlite3.connect(loose_db)
        tags = dict(conn.execute("SELECT key, value FROM tags WHERE key IN ('title', 'album', 'musicbrainz_trackid')"))
        assert tags == {
            "title": "Maple Leaf Rag",
            "album": "Classic Rags, Vol. 1 & 2",
            "musicbrainz_trackid": MBID_FETCH,
        }
        # read endpoints
        _, loose = call(base, "GET", "/api/v1/loose")
        assert [t["request"]["title"] for t in loose["tracks"]] == ["Maple Leaf Rag"]
        _, chk = call(base, "GET", "/api/v1/library/check?artist=Scott+Joplin&title=Maple+Leaf+Rag")
        assert chk["in_library"] and chk["navidrome_id"] == "nd-0002"
    finally:
        httpd.shutdown()
        app.jobs.shutdown()
        s_srv.shutdown()
        n_srv.shutdown()


def test_resume_after_restart(tmp_path):
    cfg = Config()
    cfg.server.database = str(tmp_path / "t.db")

    class Slow:
        def acquire(self, req, progress, ctx=None):
            from trawlerr.acquire import Result

            return Result("not_found", "test")

    from trawlerr.jobs import Jobs

    j = Jobs(cfg.server.database, Slow(), 1)
    j._exec("INSERT INTO jobs (id, created) VALUES ('abc', 0)")
    j._exec(
        "INSERT INTO items (job_id, position, request, state, updated) VALUES ('abc', 0, '{\"mbid\": \"x\"}', 'working', 0)"
    )
    assert j.resume() == 1
    for _ in range(50):
        if j.get("abc")["done"]:
            break
        time.sleep(0.05)
    assert j.get("abc")["tracks"][0]["state"] == "not_found"
    j.shutdown()


def test_cli_parse_track():
    from trawlerr.cli import parse_track

    assert parse_track("Ada Lark & Ben Finch - Finch Lark") == {
        "artist": "Ada Lark & Ben Finch",
        "title": "Finch Lark",
    }
    assert parse_track("AAAAAAAA-0000-0000-0000-000000000001") == {"mbid": "aaaaaaaa-0000-0000-0000-000000000001"}
    with pytest.raises(ValueError):
        parse_track("just a title")


def test_duo_name_is_searched_and_matched_whole():
    from trawlerr.acquire import Acquirer
    from trawlerr.config import Config

    duo = Recording("m1", "The Lamplighter", "Quill & Vellum", length_s=300, artist_names=["Quill & Vellum"])
    files = {
        "paul": r"Music\Paul Quill\Live\The Lamplighter.flac",
        "duo": r"Music\Quill & Vellum\Second Album\05 The Lamplighter.mp3",
    }

    class S:
        def __init__(self):
            self.searched = []

        def search(self, q):
            self.searched.append(q)
            return [
                {
                    "username": u,
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 1_000_000,
                    "files": [
                        {"filename": fn, "extension": fn[-4:].strip("."), "bitRate": 320, "length": 300, "size": 9}
                    ],
                }
                for u, fn in files.items()
            ]

    s = S()
    acq = Acquirer(Config(), None, s, None, None)
    cands = acq._search(duo, "Quill & Vellum", "The Lamplighter", lambda m: None)
    assert s.searched == ["quill vellum the lamplighter"]
    assert [c.username for c in cands] == ["duo"]  # Paul Quill's FLAC isn't the duo's recording


def test_owned_by_typed_name_skips_musicbrainz_and_early_search_is_reused():
    from trawlerr.acquire import Acquirer
    from trawlerr.config import Config

    class MB:
        calls = 0

        def identify(self, *a):
            MB.calls += 1
            return Recording("m2", "Lanterns", "Night Owls", length_s=220, artist_names=["Night Owls"])

    class Lib:
        def find(self, artist, title, mbid=None):
            if (artist, title) == ("Owned Artist", "Owned Song"):
                return type("Owned", (), {"how": "name", "path": "/x.flac", "title": title, "artist": artist})()
            return None

    class Nav:
        def find_song(self, *a):
            return "nd-1"

    class S:
        def __init__(self):
            self.searched = []

        def search(self, q):
            self.searched.append(q)
            fn = r"Music\Night Owls\First Album\05 Lanterns.flac"
            return [
                {
                    "username": "u",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 1_000_000,
                    "files": [{"filename": fn, "extension": "flac", "length": 220, "size": 9}],
                }
            ]

    s = S()
    acq = Acquirer(Config(), MB(), s, Lib(), Nav())
    owned = acq.acquire({"artist": "Owned Artist", "title": "Owned Song"})
    assert owned.state == "in_library" and owned.navidrome_id == "nd-1" and MB.calls == 0
    assert "total" in owned.timings

    # the search started with the typed words is used once MusicBrainz has answered: one search only
    rec = acq.mb.identify()
    cands = acq._search(
        rec,
        "The Night Owls feat. Nobody",
        "Lanterns",
        lambda m: None,
        {},
        ("the night owls lanterns", acq._pool.submit(s.search, "the night owls lanterns")),
    )
    assert [c.username for c in cands] == ["u"] and s.searched == ["the night owls lanterns"]


def test_quick_retries_and_lead_name():
    from trawlerr import matcher
    from trawlerr.util import retry_pause

    assert retry_pause(None, 0, lambda n: n + 1) == 1 and retry_pause(None, 2, lambda n: n + 1) == 3
    assert retry_pause("2", 0, lambda n: n + 1) == 2.0  # the server's Retry-After wins
    assert retry_pause(None, 0) == 5  # other services keep the old pauses
    assert matcher.lead_name("Example Duo feat. Guest Singer") == "Example Duo"
    assert matcher.lead_name("Quill & Vellum") == "Quill & Vellum"


def test_musicbrainz_retries_wait_at_least_two_seconds(monkeypatch):
    import urllib.error

    from trawlerr import util

    pauses, calls = [], []

    def fake_urlopen(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {"Retry-After": "1"}, io.BytesIO(b""))
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(util._opener, "open", fake_urlopen)
    monkeypatch.setattr(util.time, "sleep", pauses.append)
    assert util.http_json("GET", "http://mb/x", retries=6, backoff=lambda n: n + 2, min_pause=2.0) == {"ok": True}
    assert pauses == [2.0, 2.0]  # Retry-After: 1 is raised to the 2 s floor


MBID_LIVE = "aaaaaaaa-0000-0000-0000-000000000003"


class ReviewMB(FakeMB):
    def alternatives(self, artist, title, length_s=None, limit=6, album=None):
        studio = self.identify(artist, title)
        if studio is None:
            return []
        live = Recording(MBID_LIVE, "Maple Leaf Rag", "Scott Joplin", length_s=290.0)
        live.disambiguation = "live, 2015-08-01: Summer Festival"
        return [studio, live]


def review_service(tmp_path, musefs_bin, clock):
    downloads = str(tmp_path / "soulseek")
    os.makedirs(downloads)
    loose_db = str(tmp_path / "loose.db")
    base = "Music\\Scott Joplin\\Classic Rags\\08 - Maple Leaf Rag"

    def responses_for(text):
        if "maple leaf rag" not in text:
            return []
        return [
            {
                "username": user,
                "hasFreeUploadSlot": True,
                "queueLength": 0,
                "uploadSpeed": speed,
                "files": [{"filename": base + ".flac", "extension": "flac", "size": 0, "length": 3}],
            }
            for user, speed in (("stuck-user", 2_000_000), ("good-user", 900_000))
        ]

    s_srv, s_url, s_state = fake_slskd(downloads, responses_for)
    n_srv, n_url = fake_navidrome(loose_db)
    cfg = Config()
    cfg.server.api_key = "api-key-0123456789"
    cfg.server.database = str(tmp_path / "trawlerr.db")
    cfg.slskd.url, cfg.slskd.api_key, cfg.slskd.downloads_dir = s_url, "slskd-key", downloads
    cfg.slskd.search_interval_s = 0
    cfg.library.musefs_binary, cfg.library.loose_db, cfg.library.other_dbs = musefs_bin, loose_db, []
    cfg.navidrome.url, cfg.navidrome.api_key = n_url, "nd-key"
    cfg.acquire.start_timeout_s = 0.3
    app = App(cfg, mb=ReviewMB(), sleep=lambda s: time.sleep(0.02), now=lambda: clock[0])
    httpd = serve(app, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    s_state["app"] = app

    def stop():
        httpd.shutdown()
        app.jobs.shutdown()
        s_srv.shutdown()
        n_srv.shutdown()

    return url, loose_db, s_state, stop


def wait_settled(base, job_id):
    for _ in range(300):
        _, status = call(base, "GET", f"/api/v1/requests/{job_id}")
        if status["settled"] and all(t["state"] not in ("queued", "working") for t in status["tracks"]):
            return status
        time.sleep(0.05)
    raise AssertionError(status)


def test_review_flow(tmp_path, musefs_bin):
    clock = [1_000_000.0]
    base, loose_db, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    track = {"artist": "Scott Joplin", "title": "Maple Leaf Rag"}
    try:
        _, job = call(base, "POST", "/api/v1/requests", body={"review": True, "tracks": [track]})
        status = wait_settled(base, job["id"])
        (t,) = status["tracks"]
        assert t["state"] == "awaiting_review" and status["needs_review"] == [0] and not status["done"]
        review = t["review"]
        assert [c["user"] for c in review["candidates"]] == ["stuck-user", "good-user"]
        assert review["candidates"][0]["length_matches"] is True and review["expires_at"] == clock[0] + 3600
        alts = review["alternatives"]
        assert [(a["mbid"], a["chosen"], a["version"]) for a in alts] == [
            (MBID_FETCH, True, None),
            (MBID_LIVE, False, "Live"),
        ]
        assert s_state["enqueued"] == []  # nothing downloaded before the requester says so
        tr = f"/api/v1/requests/{job['id']}/tracks/0"

        # wrong answers for the state are refused
        assert call(base, "POST", tr, body={"action": "reject"})[0] == 409
        assert call(base, "POST", tr, body={"action": "pick", "candidate": 7})[0] == 400
        assert call(base, "POST", tr, body={"action": "dance"})[0] == 400
        assert call(base, "POST", f"/api/v1/requests/{job['id']}/tracks/5", body={"action": "accept"})[0] == 404

        # "another": the top choice is wrong, show the next
        assert call(base, "POST", tr, body={"action": "another"})[0] == 202
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "awaiting_review" and [c["user"] for c in t["review"]["candidates"]] == ["good-user"]

        # pick it: fetched
        assert call(base, "POST", tr, body={"action": "pick", "candidate": 0})[0] == 202
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "fetched" and t["source"]["user"] == "good-user"
        path = os.path.join(str(tmp_path / "soulseek"), "Classic Rags", "08 - Maple Leaf Rag.flac")
        assert os.path.exists(path)
        assert call(base, "POST", tr, body={"action": "accept"})[0] == 409

        # heard it, it's wrong: rejected, deleted, and never offered again
        assert call(base, "POST", tr, body={"action": "reject"})[0] == 202
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert not os.path.exists(path) and not os.path.exists(os.path.dirname(path))
        assert sqlite3.connect(loose_db).execute("SELECT count(*) FROM tracks").fetchone()[0] == 0
        assert t["state"] == "not_found"  # both uploaders are now rejected

        # retry with other wording starts the track over
        body = {"action": "retry", "artist": "Nobody", "title": "Nothing Here"}
        assert call(base, "POST", tr, body=body)[0] == 202
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "not_found" and t["request"] == {"artist": "Nobody", "title": "Nothing Here"}

        # an unanswered review expires after an hour; the requester starts over
        _, job2 = call(base, "POST", "/api/v1/requests", body={"tracks": [{**track, "review": True}]})
        wait_settled(base, job2["id"])
        clock[0] += 3601
        _, status = call(base, "GET", f"/api/v1/requests/{job2['id']}")
        assert status["tracks"][0]["state"] == "expired" and status["done"]
        tr2 = f"/api/v1/requests/{job2['id']}/tracks/0"
        code, err = call(base, "POST", tr2, body={"action": "accept"})
        assert code == 409 and "start over" in err["error"]
        assert call(base, "POST", tr2, body={"action": "retry", "title": "Maple Leaf Rag", "review": True})[0] == 202
        (t,) = wait_settled(base, job2["id"])["tracks"]
        assert t["state"] == "awaiting_review"  # a fresh review (good-user stays rejected only in job 1)
        assert call(base, "POST", tr2, body={"action": "cancel"})[0] == 202
        assert call(base, "GET", f"/api/v1/requests/{job2['id']}")[1]["tracks"][0]["state"] == "cancelled"

        # accept, 16 minutes later: searched again first (uploaders come and go), then
        # the best file, falling back down the list when the first is stuck
        _, job3 = call(base, "POST", "/api/v1/requests", body={"review": True, "tracks": [track]})
        wait_settled(base, job3["id"])
        searches = len(s_state["searches"])
        clock[0] += 16 * 60
        assert call(base, "POST", f"/api/v1/requests/{job3['id']}/tracks/0", body={"action": "accept"})[0] == 202
        (t,) = wait_settled(base, job3["id"])["tracks"]
        assert t["state"] == "fetched" and t["source"]["user"] == "good-user"
        assert len(s_state["searches"]) > searches
        assert any("stuck-user" in c for c in s_state["cancelled"])

        # the lookup endpoint
        _, recs = call(base, "GET", "/api/v1/recordings?artist=Scott+Joplin&title=Maple+Leaf+Rag")
        assert [r["version"] for r in recs["recordings"]] == [None, "Live"]
        assert call(base, "GET", "/api/v1/recordings?artist=x")[0] == 400
    finally:
        stop()


def test_cli_review(tmp_path, musefs_bin, monkeypatch, capsys):
    from trawlerr import cli

    clock = [1_000_000.0]
    base, _loose, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    answers = iter(["x", "n", "0", "y"])  # a typo (asked again), next file, pick it, keep it
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    real_sleep = time.sleep
    monkeypatch.setattr(cli.time, "sleep", lambda s: real_sleep(0.05))
    try:
        argv = ["--config", str(tmp_path / "none.toml"), "get", "--url", base, "--api-key", "api-key-0123456789"]
        cli.main([*argv, "--review", "--json", "Scott Joplin - Maple Leaf Rag"])
        out = capsys.readouterr().out
        assert "waiting for you" in out and "m0) Maple Leaf Rag (live, 2015-08-01" in out
        status = json.loads(out[out.index("\n{") :])
        (t,) = status["tracks"]
        assert t["state"] == "fetched" and t["source"]["user"] == "good-user"
        assert [u for u, _ in s_state["enqueued"]] == ["good-user"]  # never tried the rejected first choice
    finally:
        stop()


def test_other_recordings_tried_when_none_of_the_files_fit():
    from trawlerr.acquire import Acquirer

    edit = Recording("edit", "Again Tonight", "Example Duo", length_s=255, artist_names=["Example Duo"])
    album = Recording(
        "album", "Again Tonight", "Example Duo", length_s=320, artist_names=["Example Duo"], album="Second Album"
    )
    live = Recording("live", "Again Tonight", "Example Duo", length_s=400, disambiguation="live, 1997")

    class MB:
        def identify(self, *a):
            return edit

        def alternatives(self, artist, title, **kw):
            return [edit, live, album]

    class Lib:
        def __init__(self):
            self.asked = []

        def find(self, artist, title, mbid=None):
            self.asked.append(title)

    class S:
        def __init__(self):
            self.searched = []

        def search(self, q):
            self.searched.append(q)
            fn = r"Music\Example Duo\Second Album\01 Again Tonight.flac"
            return [
                {
                    "username": "u",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 1_000_000,
                    "files": [{"filename": fn, "extension": "flac", "length": 320, "size": 9}],
                }
            ]

    s, lib = S(), Lib()
    acq = Acquirer(Config(), MB(), s, lib, None)
    result = acq.acquire({"artist": "Example Duo", "title": "Again Tonight"}, ctx={"review": True})
    assert result.state == "awaiting_review" and result.proposal["rec"]["mbid"] == "album"
    # the live one was skipped (not asked for), and the Soulseek results were reused, not searched again
    assert s.searched.count("example duo again tonight") == 1

    # a live recording only counts as owned by name as "Song (Live)"
    lib2 = Lib()
    acq2 = Acquirer(Config(), None, s, lib2, None)
    acq2._owned(live, {})
    assert lib2.asked == ["Again Tonight (Live)"]


def test_enqueue_retried_when_slskd_times_out_connecting():
    from trawlerr.acquire import Acquirer
    from trawlerr.matcher import Candidate
    from trawlerr.util import HttpError

    class S:
        tries = 0

        def enqueue(self, user, filename, size):
            S.tries += 1
            if S.tries < 3:
                raise HttpError(500, "http://slskd/x", '"The wait timed out after 5000 milliseconds"')

        def transfer(self, user, filename):
            return {"id": "t", "state": "Completed, Succeeded"}

        def local_path(self, filename, size=None):
            return "/dl/x.flac"

    acq = Acquirer(Config(), None, S(), None, None, sleep=lambda s: None)
    cand = Candidate("u", r"A\B\x.flac", 9, "flac", 3.0, True, 0, 1)
    assert acq._download(cand, deadline=acq.clock() + 60) == ("/dl/x.flac", None)
    assert S.tries == 3


def test_unreadable_download_is_deleted_and_the_next_tried(tmp_path):
    from trawlerr.acquire import Acquirer
    from trawlerr.matcher import Candidate

    bad, good = tmp_path / "bad" / "x.mp3", tmp_path / "good" / "x.flac"
    for f in (bad, good):
        f.parent.mkdir()
        f.write_bytes(b"x")

    class S:
        downloads_dir = str(tmp_path)

        def enqueue(self, *a):
            pass

        def transfer(self, user, filename):
            return {"id": "t", "state": "Completed, Succeeded"}

        def local_path(self, filename, size=None):
            return str(bad if "bad" in filename else good)

    class Lib:
        def register(self, path, tags):
            if "bad" in path:
                raise RuntimeError("musefs did not ingest it: no parseable audio metadata")

    class Nav:
        def scan(self):
            pass

        def find_song(self, *a):
            return "nd-9"

    acq = Acquirer(Config(), None, S(), Lib(), Nav(), sleep=lambda s: None)
    rec = Recording("m", "Again Tonight", "Example Duo", length_s=320)
    cands = [Candidate(u, rf"A\{u}\x.flac", 9, "flac", 320.0, True, 0, 1) for u in ("bad", "good")]
    result = acq._fetch(rec, cands, lambda m: None, {})
    assert result.state == "fetched" and result.source["user"] == "good"
    assert not bad.exists() and not bad.parent.exists() and good.exists()


def test_fetched_track_found_under_the_title_it_was_stored_as(tmp_path):
    # unidentified request "Song (Single Version)"; the file's own tags say "Song"
    # and are kept, so Navidrome only knows it as "Song"
    from trawlerr.acquire import Acquirer
    from trawlerr.config import Config
    from trawlerr.matcher import Candidate
    from trawlerr.musicbrainz import Recording

    good = tmp_path / "A" / "x.mp3"
    good.parent.mkdir()
    good.write_bytes(b"x")

    class S:
        downloads_dir = str(tmp_path)

        def enqueue(self, *a):
            pass

        def transfer(self, user, filename):
            return {"id": "t", "state": "Completed, Succeeded"}

        def local_path(self, filename, size=None):
            return str(good)

    class Lib:
        def register(self, path, tags):
            # the file's tags agree, so they're kept (trawlerr remembers the request's words)
            assert tags({"title": ["Night Drive"], "artist": ["Example Band"]}) == []

    asked = []

    class Nav:
        def scan(self):
            pass

        def find_song(self, title, artist, mbid=None):
            asked.append((title, artist))
            return "nd-7" if title == "Night Drive" else None

    acq = Acquirer(Config(), None, S(), Lib(), Nav(), sleep=lambda s: None)
    rec = Recording(None, "Night Drive (Single Version)", "EXAMPLE BAND", length_s=227)
    cands = [Candidate("u", r"A\u\x.mp3", 9, "mp3", 227.0, True, 0, 1)]
    result = acq._fetch(rec, cands, lambda m: None, {})
    assert result.state == "fetched" and result.navidrome_id == "nd-7"
    assert asked[0] == ("Night Drive", "Example Band")  # as stored: the file's own title and artist spelling


def test_song_lookup_falls_back_to_the_plain_title_but_not_for_a_version():
    from trawlerr.acquire import Acquirer
    from trawlerr.config import Config
    from trawlerr.musicbrainz import Recording

    class Nav:
        def find_song(self, title, artist, mbid=None):
            return "nd-plain" if title == "Night Drive" else None

    acq = Acquirer(Config(), None, None, None, Nav(), sleep=lambda s: None)
    assert acq._song_id(Recording(None, "Night Drive (2011 Remaster)", "Example Band")) == "nd-plain"
    assert acq._song_id(Recording(None, "Night Drive (Live)", "Example Band")) is None
    assert acq._song_id(Recording(None, "Night Drive (Someone Remix)", "Example Band")) is None


def test_review_window_and_timeouts(tmp_path, musefs_bin):
    clock = [1_000_000.0]
    base, _, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    app = s_state["app"]
    track = {"artist": "Scott Joplin", "title": "Maple Leaf Rag"}
    try:
        # bad settings are refused
        for bad in ({"review_window": 10}, {"review_window": 8 * 86400}, {"on_timeout": "maybe"}):
            body = {"review": True, "tracks": [track], **bad}
            assert call(base, "POST", "/api/v1/requests", body=body)[0] == 400
        assert call(base, "POST", "/api/v1/requests", body={"tracks": [{**track, "review_window": "1h"}]})[0] == 400

        # skipped: the track ends, with the reason
        body = {"review": True, "tracks": [{**track, "review_window": 120, "on_timeout": "skip"}]}
        _, job2 = call(base, "POST", "/api/v1/requests", body=body)
        (t,) = wait_settled(base, job2["id"])["tracks"]
        assert t["state"] == "awaiting_review"
        clock[0] += 121
        assert app.jobs.sweep() == 1
        (t,) = call(base, "GET", f"/api/v1/requests/{job2['id']}")[1]["tracks"]
        assert t["state"] == "cancelled" and t["reason"] == "no answer within 2 minutes; skipped"

        # the default: expires, and says after how long
        _, job3 = call(
            base, "POST", "/api/v1/requests", body={"review": True, "review_window": 7200, "tracks": [track]}
        )
        wait_settled(base, job3["id"])
        clock[0] += 7201
        (t,) = call(base, "GET", f"/api/v1/requests/{job3['id']}")[1]["tracks"]
        assert t["state"] == "expired" and t["reason"] == "the review wasn't answered within 2 hours"
        assert app.jobs.sweep() == 1  # the sweeper records it
        assert call(base, "GET", f"/api/v1/requests/{job3['id']}")[1]["tracks"][0]["state"] == "expired"
        # a bot asking for a person's answer: two days, then trawlerr's pick is taken
        body = {"review": True, "review_window": 2 * 86400, "on_timeout": "accept", "tracks": [track]}
        _, job = call(base, "POST", "/api/v1/requests", body=body)
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["review"]["expires_at"] == clock[0] + 2 * 86400 and t["review"]["on_timeout"] == "accept"
        clock[0] += 3601
        assert app.jobs.sweep() == 0  # the old one-hour limit doesn't apply
        assert call(base, "GET", f"/api/v1/requests/{job['id']}")[1]["tracks"][0]["state"] == "awaiting_review"
        clock[0] += 2 * 86400
        # past the window, still waiting (not expired) until the sweeper acts
        assert call(base, "GET", f"/api/v1/requests/{job['id']}")[1]["tracks"][0]["state"] == "awaiting_review"
        assert app.jobs.sweep() == 1
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "fetched" and t["source"]["user"] == "good-user"  # searched again, stuck one skipped
        path = os.path.join(str(tmp_path / "soulseek"), "Classic Rags", "08 - Maple Leaf Rag.flac")
        assert app.remembered.lookup("scott joplin", "Maple Leaf Rag!") == [path]

    finally:
        stop()


def test_owned_as_an_earlier_request_worded_it(tmp_path):
    # the file's own tags say "Night Drive (Single Edit)"; the playlist asks for
    # "Night Drive (Single Version)": found because that request fetched it
    from trawlerr.acquire import Acquirer
    from trawlerr.config import Config
    from trawlerr.library import Owned
    from trawlerr.remembered import Remembered

    class Lib:
        def find(self, artist, title, mbid=None):
            return None

        def owned_at(self, path):
            return (
                Owned("loose", path, "earlier request", "Night Drive (Single Edit)", "EXAMPLE BAND")
                if path == "/dl/kept.mp3"
                else None
            )

    acq = Acquirer(Config(), None, None, Lib(), None)
    assert acq.find_owned("Example Band", "Night Drive (Single Version)") is None
    acq.remembered = Remembered(str(tmp_path / "t.db"))
    acq.remembered.remember("Example Band", "Night Drive (Single Version)", "/dl/kept.mp3", 1.0)
    acq.remembered.remember("Example Band", "Night Drive (Single Version)", "/dl/deleted.mp3", 2.0)  # newer, gone
    owned = acq.find_owned("example band", "Night Drive - Single Version")  # tidied the same way
    assert owned.path == "/dl/kept.mp3" and owned.title == "Night Drive (Single Edit)"


def test_earlier_downloads_are_remembered_on_upgrade(tmp_path):
    from trawlerr.jobs import Jobs
    from trawlerr.remembered import Remembered

    db = str(tmp_path / "t.db")
    old = Jobs(db, None)
    old._exec("INSERT INTO jobs (id, created) VALUES ('j', 1)")
    for pos, (title, state, path) in enumerate(
        [("Night Drive (Single Version)", "fetched", "/dl/a.mp3"), ("Other", "not_found", None)]
    ):
        old._exec(
            "INSERT INTO items (job_id, position, request, state, result, updated) VALUES ('j', ?, ?, ?, ?, ?)",
            (pos, json.dumps({"artist": "Example Band", "title": title}), state, json.dumps({"path": path}), 5.0),
        )
    old.shutdown()
    rem = Remembered(db)
    Jobs(db, None, remembered=rem).shutdown()
    assert rem.lookup("Example Band", "Night Drive (Single Version)") == ["/dl/a.mp3"]
    assert rem.lookup("Example Band", "Other") == []


def _park(base, clock, wait=3600):
    """A reviewed track whose only file (picked) stays queued by its uploader."""
    body = {"review": True, "queue_wait": wait, "tracks": [{"artist": "Scott Joplin", "title": "Maple Leaf Rag"}]}
    _, job = call(base, "POST", "/api/v1/requests", body=body)
    wait_settled(base, job["id"])
    call(base, "POST", f"/api/v1/requests/{job['id']}/tracks/0", body={"action": "pick", "candidate": 0})
    for _ in range(200):
        st = call(base, "GET", f"/api/v1/requests/{job['id']}")[1]
        if st["tracks"][0]["state"] == "waiting_for_uploader":
            return job["id"], st
        time.sleep(0.02)
    raise AssertionError(f"never set aside: {st}")


def test_last_file_waits_in_the_uploaders_queue_and_arrives(tmp_path, musefs_bin):
    clock = [1_000_000.0]
    base, _, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    app = s_state["app"]
    try:
        for bad in (-1, 8 * 86400, "2d"):
            body = {"queue_wait": bad, "tracks": [{"artist": "Scott Joplin", "title": "Maple Leaf Rag"}]}
            assert call(base, "POST", "/api/v1/requests", body=body)[0] == 400

        job, st = _park(base, clock)
        (t,) = st["tracks"]
        assert st["settled"] and not st["done"] and st["waiting_for_uploader"] == [0]
        assert t["waiting_until"] == clock[0] + 3600 and t["source"]["user"] == "stuck-user"
        assert not any("stuck-user" in c for c in s_state["cancelled"])  # left in their queue
        assert app.jobs.sweep() == 0
        assert call(base, "GET", f"/api/v1/requests/{job}")[1]["tracks"][0]["progress"] == "queued by stuck-user"

        # the uploader gets to it
        fn = "Music\\Scott Joplin\\Classic Rags\\08 - Maple Leaf Rag.flac"
        make_flac(os.path.join(str(tmp_path / "soulseek"), "Classic Rags", "08 - Maple Leaf Rag.flac"))
        s_state["transfers"][("stuck-user", fn)]["state"] = "Completed, Succeeded"
        assert app.jobs.sweep() == 1
        (t,) = wait_settled(base, job)["tracks"]
        assert t["state"] == "fetched" and t["source"]["user"] == "stuck-user" and t["navidrome_id"]
    finally:
        stop()


def test_waiting_for_an_uploader_runs_out_or_is_cancelled(tmp_path, musefs_bin):
    clock = [1_000_000.0]
    base, _, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    app = s_state["app"]
    try:
        job, _ = _park(base, clock, wait=7200)
        clock[0] += 7201
        assert app.jobs.sweep() == 1
        (t,) = call(base, "GET", f"/api/v1/requests/{job}")[1]["tracks"]
        assert t["state"] == "not_found" and "stuck-user: still in the uploader's queue after 2 hours" in t["reason"]
        assert any("stuck-user" in c for c in s_state["cancelled"])

        s_state["cancelled"].clear()
        job2, _ = _park(base, clock)
        assert call(base, "POST", f"/api/v1/requests/{job2}/tracks/0", body={"action": "cancel"})[0] == 202
        (t,) = call(base, "GET", f"/api/v1/requests/{job2}")[1]["tracks"]
        assert t["state"] == "cancelled" and any("stuck-user" in c for c in s_state["cancelled"])
        assert app.jobs.sweep() == 0
    finally:
        stop()


def test_requests_and_checks_for_a_user_respect_their_blocks(tmp_path, musefs_bin):
    clock = [1_000_000.0]
    base, _, s_state, stop = review_service(tmp_path, musefs_bin, clock)
    app = s_state["app"]
    with app.lifecycle.lock, app.lifecycle.conn:
        app.lifecycle.conn.execute(
            "INSERT INTO blocks (user, artist, title, mbid, rule, at) VALUES ('me', 'scott joplin', 'maple leaf rag', '', 'rated 1', 1)"
        )
    track = {"artist": "Scott Joplin", "title": "Maple Leaf Rag"}
    try:
        assert call(base, "POST", "/api/v1/requests", body={"user": "", "tracks": [track]})[0] == 400
        _, job = call(base, "POST", "/api/v1/requests", body={"user": "me", "tracks": [track]})
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "blocked" and t["reason"] == "blocked for me (rated 1)"
        _, found = call(base, "GET", "/api/v1/library/check?artist=Scott+Joplin&title=Maple+Leaf+Rag&user=me")
        assert found["blocked"] and found["blocked_reason"] == "blocked for me (rated 1)"
        _, found = call(base, "GET", "/api/v1/library/check?artist=Scott+Joplin&title=Maple+Leaf+Rag&user=guest")
        assert "blocked" not in found
        # someone else's request goes ahead
        _, job = call(base, "POST", "/api/v1/requests", body={"user": "guest", "tracks": [track]})
        (t,) = wait_settled(base, job["id"])["tracks"]
        assert t["state"] == "fetched"
    finally:
        stop()
