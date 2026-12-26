"""The folder library with a real Navidrome: a song from Soulseek to clean-up. Runs when
NAVIDROME_BIN names its program."""

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request

import pytest
from conftest import make_flac
from test_end_to_end import MBID_FETCH, FakeMB, call, fake_slskd

from trawlerr.api import serve
from trawlerr.app import App
from trawlerr.config import Config
from trawlerr.musicbrainz import Recording

mutagen = pytest.importorskip("mutagen")
BINARY = os.environ.get("NAVIDROME_BIN")
pytestmark = pytest.mark.skipif(not BINARY, reason="no Navidrome (NAVIDROME_BIN)")
PREFIX = "nds_"  # of its API keys
KEY = "api-key-0123456789"


def tagged(path, **tags):
    audio = mutagen.File(make_flac(path), easy=True)
    for k, v in tags.items():
        audio[k] = v
    audio.save()
    return path


class Server:
    """A Navidrome of its own, with a main library and one for loose tracks."""

    def __init__(self, root):
        self.main, self.loose = str(root / "music"), str(root / "loose")
        os.makedirs(self.loose)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        env = {
            "PATH": os.environ["PATH"], "HOME": str(root), "ND_MUSICFOLDER": self.main, "ND_DATAFOLDER": str(root / "nd"),
            "ND_PORT": str(self.port), "ND_ADDRESS": "127.0.0.1", "ND_SCANNER_SCANONSTARTUP": "false",
            "ND_ENABLEINSIGHTSCOLLECTOR": "false", "ND_LOGLEVEL": "error", "ND_ENABLEEXTERNALSERVICES": "false",
        }  # fmt: skip
        self.process = subprocess.Popen(
            [BINARY], env=env, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        for _ in range(200):
            try:
                self.ask("GET", "/ping")
                break
            except OSError:
                time.sleep(0.1)
        self.token = self.ask("POST", "/auth/createAdmin", {"username": "me", "password": "secret"})["token"]
        self.ask("POST", "/api/library", {"name": "Loose tracks", "path": self.loose})
        self.key = self._key()

    def ask(self, method, path, body=None):
        head = {"Content-Type": "application/json", "X-ND-Authorization": f"Bearer {getattr(self, 'token', '')}"}
        data = None if body is None else json.dumps(body).encode()
        with urllib.request.urlopen(
            urllib.request.Request(self.url + path, data, head, method=method), timeout=20
        ) as r:
            said = r.read()
        return json.loads(said) if said.startswith((b"{", b"[")) else said

    def _key(self):
        """An API key, made as its web page does."""
        key = PREFIX + "A1b2C3d4E5f6G7h8I9j0K1"
        self.ask("POST", "/api/player", {"name": "trawlerr", "apiKey": key})
        return key

    def stop(self):
        self.process.terminate()
        self.process.wait(10)


class MB(FakeMB):
    def identify(self, artist=None, title=None, mbid=None, length_s=None, album=None, isrc=None):
        if title == "Rag to Drop":
            return Recording("aaaaaaaa-0000-0000-0000-000000000003", title, "Scott Joplin", length_s=3.0, album="Drops")
        return super().identify(artist, title, mbid, length_s, album, isrc)

    def lookup(self, mbid):
        return Recording(mbid, "Maple Leaf Rag", "Scott Joplin", length_s=3.0)

    def album_for(self, mbid):
        if mbid == MBID_FETCH:
            return {"releasegroup": "rg1", "title": "Classic Rags, Vol. 1 & 2", "artist": "Scott Joplin",
                    "artist_mbid": "pa1", "type": "Album"}  # fmt: skip
        return None


@pytest.fixture
def world(tmp_path):
    nav = Server(tmp_path)
    tagged(f"{nav.main}/Known/Known/1.flac", title="Owned Song", artist="Known Artist", album="Known")
    tagged(f"{nav.main}/Known/Show/1.flac", title="Stage Song", artist="Known Artist", album="Show",
           releasetype=["album", "live"])  # fmt: skip
    tagged(f"{nav.main}/Two/Two/1.flac", title="Duet", artist=["Ada Lark", "Ben Finch"], album="Two")
    downloads = str(tmp_path / "soulseek")
    os.makedirs(downloads)

    def responses(text):
        title = next((t for t in ("maple leaf rag", "rag to drop") if t in text), None)
        file = f"Music\\Scott Joplin\\Rags\\08 - {(title or '').title()}.flac"
        one = {"filename": file, "extension": "flac", "size": 0, "length": 3}
        return (
            [{"username": "good-user", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 9, "files": [one]}]
            if title
            else []
        )

    slskd, url, _ = fake_slskd(downloads, responses)
    cfg = Config()
    cfg.server.api_key, cfg.server.database = KEY, str(tmp_path / "trawlerr.db")
    cfg.slskd.url, cfg.slskd.api_key, cfg.slskd.downloads_dir = url, "slskd-key", downloads
    cfg.slskd.search_interval_s = 0
    cfg.library.backend, cfg.library.loose_dir = "folder", nav.loose
    cfg.navidrome.url, cfg.navidrome.api_key = nav.url, nav.key
    app = App(cfg, mb=MB(), sleep=lambda s: time.sleep(0.05))
    app.navidrome.scan()
    httpd = serve(app, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield nav, app, f"http://127.0.0.1:{httpd.server_address[1]}", downloads
    httpd.shutdown()
    app.jobs.shutdown()
    slskd.shutdown()
    nav.stop()


def fetch(base, *titles, artist="Scott Joplin"):
    _, job = call(base, "POST", "/api/v1/requests", body={"tracks": [{"artist": artist, "title": t} for t in titles]})
    for _ in range(600):
        _, status = call(base, "GET", f"/api/v1/requests/{job['id']}")
        if status["done"]:
            return status["tracks"]
        time.sleep(0.1)
    raise AssertionError(status)


def test_from_soulseek_to_an_album(world):
    nav, app, base, downloads = world
    single, drop = fetch(base, "Maple Leaf Rag", "Rag to Drop")
    assert (single["state"], drop["state"]) == ("fetched", "fetched"), (single, drop)
    song = single["navidrome_id"]
    assert song and [f for _, _, files in os.walk(downloads) for f in files] == []
    assert os.listdir(downloads) == []
    path = f"{nav.loose}/Scott Joplin/Classic Rags, Vol. 1 & 2/Maple Leaf Rag.flac"
    assert os.path.exists(path)
    assert fetch(base, "Maple Leaf Rag")[0]["state"] == "in_library"

    # the listener's side: a star, a rating and a playlist for one, one star out of five for the other
    me = app.navidrome
    me.mark(song, starred=True, rating=5)
    me.mark(drop["navidrome_id"], rating=2)
    playlist = me._call("createPlaylist", name="Rags", songId=[song])["playlist"]["id"]

    # a corrected ID keeps the song, and what the listener thinks of it
    (track,) = [t for t in app.library.loose_tracks() if t["path"] == path]
    from trawlerr.lifecycle import track_id

    app.identify(track_id(track["path"]), MBID_FETCH)
    assert me.marks(song) == (True, 5)

    app.lifecycle.sync()
    report = app.lifecycle.decide()
    assert [t["title"] for t in report["upgrade"]] == ["Maple Leaf Rag"]
    assert [t["title"] for t in report["purge"]] == ["Rag to Drop"]
    done = app.lifecycle.remove([report["purge"][0]["id"]])
    assert len(done["removed"]) == 1 and not os.path.exists(f"{nav.loose}/Scott Joplin/Drops")

    # the album arrives through Lidarr
    (request,) = app.gate.requests()
    assert request["state"] == "held"
    album = f"{nav.main}/Scott Joplin/Classic Rags/03.flac"
    tagged(album, title="Maple Leaf Rag", artist="Scott Joplin", album="Classic Rags, Vol. 1 & 2",
           musicbrainz_trackid=MBID_FETCH, tracknumber="3")  # fmt: skip
    app.gate._save(request | {"state": "imported", "imported": time.time()})
    me.scan()
    app.lifecycle.sync()
    (old,) = app.lifecycle.decide()["superseded"]
    assert app.lifecycle.remove([old["id"]])["refused"] == {}
    assert not os.path.exists(path) and os.path.exists(album) and os.listdir(nav.loose) == []
    assert me.marks(old["new_song"]) == (True, 5)
    assert next(p for p in me.playlists() if p["id"] == playlist)["songs"] == [old["new_song"]]


def test_what_navidrome_already_has(world):
    _, app, _, _ = world
    owned = lambda a, t: bool(app.library.find(a, t))
    assert owned("Known Artist", "Owned Song") and owned("known artist", "Owned Song (feat. Guest)")
    assert not owned("Known Artist", "Owned Song (Live)") and not owned("Somebody", "Owned Song")
    assert not owned("Known Artist", "Stage Song") and owned("Known Artist", "Stage Song (Live)") is False
    assert owned("Ada Lark & Ben Finch", "Duet")
    check = app.check("Known Artist", "Owned Song")
    assert check["in_library"] and re.fullmatch(r"\w+", check["navidrome_id"])
