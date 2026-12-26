"""The folder library: fetched songs as ordinary tagged files."""

import os
import shutil
import subprocess

import pytest
from conftest import make_flac

from trawlerr import config
from trawlerr.library import make_library

mutagen = pytest.importorskip("mutagen")
MBID = "aaaaaaaa-0000-0000-0000-000000000002"
TAGS = [
    ("title", "Maple Leaf Rag"), ("artist", "Scott Joplin"), ("album", "Classic Rags: Vol. 1/2"),
    ("albumartist", "Scott Joplin"), ("date", "1899"), ("musicbrainz_trackid", MBID),
    ("musicbrainz_artistid", "a1"), ("musicbrainz_artistid", "a2"), ("musicbrainz_albumid", "rel1"),
    ("musicbrainz_releasegroupid", "rg1"),
]  # fmt: skip


class Server:
    def __init__(self, *songs, live=()):
        self.songs, self.live, self.asked = list(songs), live, []

    def search(self, words):
        self.asked.append(words)
        return self.songs

    def release_types(self, album):
        return ["Album", "Live"] if album in self.live else ["Album"]


@pytest.fixture
def lib(tmp_path):
    (tmp_path / "loose").mkdir()
    (tmp_path / "dl").mkdir()
    out = make_library(config.Library(backend="folder", loose_dir=str(tmp_path / "loose")))
    out.downloads_dir, out.navidrome = str(tmp_path / "dl"), Server()
    return out


def download(lib, name="Some Folder/01 x.flac"):
    path = os.path.join(lib.downloads_dir, name)
    if name.endswith(".flac"):
        return make_flac(path)
    flac = make_flac(path + ".flac")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", flac, "-map_metadata", "-1", path], check=True)
    os.remove(flac)
    return path


@pytest.mark.parametrize("ext", ["flac", "mp3"])
def test_a_download_becomes_a_tagged_file(lib, ext):
    source = download(lib, f"Some Folder/01 x.{ext}")
    path = lib.register(source, TAGS)
    assert os.path.relpath(path, lib.root) == f"Scott Joplin/Classic Rags_ Vol. 1_2/Maple Leaf Rag.{ext}"
    assert not os.path.exists(os.path.dirname(source)) and os.path.isdir(lib.downloads_dir)
    tags = mutagen.File(path, easy=True)
    for key in {k for k, _ in TAGS}:
        assert tags[key] == [v for k, v in TAGS if k == key]
    assert tags["fetchedby"] == ["trawlerr"]
    assert lib.loose_tracks() == [{"path": path, "title": "Maple Leaf Rag", "artist": "Scott Joplin", "mbid": MBID}]
    assert lib.owned_at(path).artist == "Scott Joplin" and lib.owned_at(source) is None
    assert os.stat(path).st_mode & 0o044  # the music server is another user
    assert [f for f in os.listdir(lib.root) if f.startswith(".")] == []


def test_the_files_own_tags_can_be_kept(lib):
    seen = {}
    path = lib.register(download(lib), lambda own: seen.update(own) or [("artist", "Example Band")])
    assert seen["title"] == ["uploader junk"]
    assert os.path.relpath(path, lib.root) == "Example Band/Singles/uploader junk.flac"


def test_the_audio_is_untouched(lib):
    sound = lambda p: (
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", p, "-f", "md5", "-"], check=True, capture_output=True
        ).stdout
    )
    source = download(lib)
    before = sound(source)
    assert sound(lib.register(source, TAGS)) == before


def test_names_that_clash_or_misbehave(lib):
    a, b = lib.register(download(lib), TAGS), lib.register(download(lib), TAGS)
    assert b.endswith("Maple Leaf Rag (2).flac") and os.path.exists(a)
    for title in ("../../etc/passwd", "...", "a\x00b\n", "\u00e9" * 300, "/", "CON: *?"):
        path = lib.register(download(lib), [("title", title), ("artist", ".."), ("album", "../..")])
        assert os.path.realpath(path).startswith(os.path.realpath(lib.root) + os.sep) and os.path.exists(path)
        assert os.path.relpath(path, lib.root).count(os.sep) == 2


def test_what_isnt_audio(lib):
    source = os.path.join(lib.downloads_dir, "bad.flac")
    for content in (b"", b"<html>no</html>", b"fLaC" + b"\0" * 50):
        with open(source, "wb") as f:
            f.write(content)
        with pytest.raises(RuntimeError, match="isn't readable audio"):
            lib.register(source, TAGS)
        assert os.path.exists(source) and os.listdir(lib.root) == []  # the caller throws it away


def test_trouble_with_the_disk_loses_nothing(lib, monkeypatch):
    source = download(lib)
    with monkeypatch.context() as m:
        m.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        with pytest.raises(OSError, match="No space"):
            lib.register(source, TAGS)
    assert os.path.exists(source) and lib.loose_tracks() == []
    assert not [f for f in os.listdir(lib.root) if f.startswith(".")]
    shutil.rmtree(lib.root)  # not mounted
    with pytest.raises(OSError, match="isn't there"):
        lib.register(source, TAGS)
    assert os.path.exists(source) and not os.path.exists(lib.root)


def test_only_its_own_files_are_ever_deleted(lib, tmp_path):
    mine = make_flac(os.path.join(lib.root, "Scott Joplin", "mine.flac"))
    path = lib.register(download(lib), TAGS)
    assert [t["path"] for t in lib.loose_tracks()] == [path]
    outside = make_flac(str(tmp_path / "library" / "x.flac"))
    os.symlink(outside, os.path.join(lib.root, "link.flac"))
    for other in (
        mine,
        outside,
        os.path.join(lib.root, "link.flac"),
        os.path.join(lib.root, "..", "library", "x.flac"),
    ):
        with pytest.raises(RuntimeError, match="isn't in the loose"):
            lib.unregister(other)
        with pytest.raises(RuntimeError, match="isn't in the loose"):
            lib.set_mbid(other, MBID)
    lib.unregister(path)
    assert not os.path.exists(os.path.dirname(path)) and os.path.exists(mine) and os.path.exists(outside)
    os.remove(mine)
    lib.unregister(lib.register(download(lib), TAGS))
    assert sorted(os.listdir(lib.root)) == ["link.flac"]  # empty folders go too, the root never


def test_a_new_id_leaves_the_rest(lib):
    path = lib.register(download(lib), [("title", "Song"), ("artist", "Example Band")])
    lib.set_mbid(path, MBID)
    tags = mutagen.File(path, easy=True)
    assert tags["musicbrainz_trackid"] == [MBID] and tags["title"] == ["Song"] and tags["fetchedby"] == ["trawlerr"]
    assert lib.find("x", "y", MBID).path == path


def test_whats_owned_here(lib):
    path = lib.register(download(lib), TAGS)
    assert lib.find("Scott Joplin", "Maple Leaf Rag").path == path
    assert lib.find("x", "y", MBID.upper()).how == "mbid"
    assert lib.find("Scott Joplin", "Maple Leaf Rag (Live)") is None
    lib.unregister(path)
    assert lib.find("Scott Joplin", "Maple Leaf Rag") is None


def test_whats_owned_elsewhere(lib):
    song = {"id": "1", "title": "Song", "artist": "Example Band", "albumId": "al1"}
    lib.navidrome = Server(song)
    assert lib.find("Example Band", "Song").how == "name" and lib.navidrome.asked[0] == "Song Example Band"
    assert lib.find("Example Band", "Song (Remix)") is None  # another version
    assert lib.find("Example Band", "Song (feat. Guest)").title == "Song"
    assert lib.find("Somebody", "Song") is None and lib.find("Example Band", "Song (Live)") is None
    lib.navidrome.live = ("al1",)  # its album is a live one
    assert lib.find("Example Band", "Song") is None
    song["musicBrainzId"] = MBID
    assert lib.find("Example Band", "Song", MBID).how == "mbid"
    song.update(artist="A • B")
    lib.navidrome.live = ()
    assert lib.find("A & B", "Song") and lib.find("A", "Song") is None


def test_only_changed_files_are_read(lib, monkeypatch):
    paths = [lib.register(download(lib), [("title", f"Song {i}"), ("artist", "A")]) for i in range(3)]
    lib.loose_tracks()
    read, real = [], lib._tags
    monkeypatch.setattr(lib, "_tags", lambda p: read.append(p) or real(p))
    lib.loose_tracks()
    assert read == []
    lib.set_mbid(paths[1], MBID)
    assert lib.loose_tracks()[1]["mbid"] == MBID and set(read) == {paths[1]}


def test_what_the_config_needs(tmp_path):
    cfg = config.Config()
    cfg.library.backend, cfg.slskd.downloads_dir = "folder", str(tmp_path / "dl")
    says = lambda: next((p for p in config.problems(cfg) if "loose_dir" in p), None)
    assert "must be set" in says()
    cfg.library.loose_dir = str(tmp_path / "loose")
    assert "no folder" in says()
    (tmp_path / "loose").mkdir()
    assert says() is None
    cfg.slskd.downloads_dir = str(tmp_path / "loose" / "dl")
    assert "separate" in says()
    cfg.library.backend = "shelf"
    with pytest.raises(ValueError, match="folder / musefs"):
        config.validate(cfg)
