"""What the network throws at it: files that aren't what they say, and slskd without a
connection."""

import subprocess
import threading

import pytest
from conftest import make_flac

from trawlerr import acquire, matcher
from trawlerr.acquire import Acquirer, Stopping, fault_in, why_none
from trawlerr.config import Config
from trawlerr.musicbrainz import Recording
from trawlerr.util import HttpError

SONG = Recording("m", "Night Drive", "Example Band", length_s=245.0)
OUT = HttpError(409, "http://slskd/api/v0/searches", "The server connection must be connected and logged in to search")


def share(name, size, user="u", length=245):
    file = {"filename": f"Example Band/{name}", "extension": name.rsplit(".", 1)[-1], "length": length, "size": size}
    return {"username": user, "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 9e6, "files": [file]}


def test_silence_isnt_picked():
    shared = [share("Night Drive.flac", 300_000, "silent"), share("Night Drive.mp3", 200_000, "silent too"),
              share("Night Drive.flac", 25_000_000, "real"), share("Night Drive.mp3", 4_000_000, "real too"),
              share("Night Drive.flac", 0, "says no size")]  # fmt: skip
    picked = matcher.candidates(shared, "Night Drive", ["example band"], 245)
    assert {c.username for c in picked} == {"real", "real too", "says no size"}
    found = matcher.survey(shared[:2], "Night Drive", ["example band"], 245)
    assert found["hollow"] == 2 and "too small to hold a song" in why_none(found, SONG)


def test_a_download_is_measured(tmp_path):
    good = make_flac(str(tmp_path / "a/good.flac"), seconds=20)
    silent = str(tmp_path / "a/silent.flac")
    source = "anullsrc=r=44100:cl=stereo:d=20"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source, silent], check=True)
    song = lambda s: Recording("m", "x", "y", length_s=s)
    assert fault_in(good, song(20)) is None and fault_in(good, song(None)) is None and fault_in(good, song(28)) is None
    assert "0:20 long, not 1:00" in fault_in(good, song(60)) and fault_in(good, song(60), chosen=True) is None
    assert "silent" in fault_in(silent, song(20)) and "silent" in fault_in(silent, song(20), chosen=True)
    (tmp_path / "a/text.flac").write_text("no")
    assert fault_in(str(tmp_path / "a/text.flac"), song(20)) is None  # registering says so


class Slskd:
    """Without a connection for a number of asks."""

    def __init__(self, out):
        self.out, self.asked = out, []

    def _maybe(self):
        if self.out:
            self.out -= 1
            raise OUT

    def search(self, q):
        self.asked.append(q)
        self._maybe()
        return [share("Night Drive.flac", 25_000_000)]


class MB:
    def identify(self, *a):
        return SONG

    def alternatives(self, *a, **kw):
        return []


def acquirer(slskd, monkeypatch, wait=3600):
    monkeypatch.setattr(acquire, "OFFLINE_POLL_S", 1)
    cfg = Config()
    cfg.acquire.offline_wait_s = wait
    lib = type("L", (), {"find": lambda *a, **kw: None})()
    return Acquirer(cfg, MB(), slskd, lib, None, sleep=lambda s: None)


ASK = {"artist": "Example Band", "title": "Night Drive"}


def test_a_track_waits_for_the_login(monkeypatch):
    slskd, said = Slskd(3), []
    result = acquirer(slskd, monkeypatch).acquire(ASK, said.append, ctx={"review": True})
    assert result.state == "awaiting_review" and len(slskd.asked) == 4 and len(set(slskd.asked)) == 1
    assert "waiting for slskd to log in to Soulseek" in said


def test_not_forever(monkeypatch):
    with pytest.raises(HttpError):
        acquirer(Slskd(10**9), monkeypatch, wait=0).acquire(ASK, ctx={})


def test_shutting_down_meanwhile(monkeypatch):
    a = acquirer(Slskd(10**9), monkeypatch)
    threading.Timer(0.2, a.stopping.set).start()
    with pytest.raises(Stopping):
        a.acquire(ASK, ctx={})


def test_other_errors_dont_wait(monkeypatch):
    slskd = Slskd(0)
    slskd.search = lambda q: (_ for _ in ()).throw(HttpError(500, "http://slskd/api/v0/searches", "broken"))
    with pytest.raises(HttpError):
        acquirer(slskd, monkeypatch).acquire(ASK, ctx={})
