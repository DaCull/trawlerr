import os
import sqlite3

from conftest import make_flac, make_store

from trawlerr.config import Library as LibConfig
from trawlerr.library import MusefsLibrary


def lib(tmp_path, main_tracks, loose_tracks=(), binary="musefs"):
    main = make_store(str(tmp_path / "library.db"), main_tracks)
    loose = make_store(str(tmp_path / "loose.db"), loose_tracks)
    return MusefsLibrary(LibConfig(musefs_binary=binary, loose_db=loose, other_dbs=[main]))


def test_find_by_mbid_and_name(tmp_path):
    l = lib(
        tmp_path,
        [
            ("/m/a.flac", {"title": "Maple Leaf Rag", "artist": "Scott Joplin", "MUSICBRAINZ_TRACKID": "ABC"}),
            ("/m/b.flac", {"title": "Canción (Live)", "artist": "Somebody"}),
        ],
    )
    assert l.find("x", "y", "abc").path == "/m/a.flac"  # ID match, case-insensitive key and value
    hit = l.find("scott joplin", "Maple Leaf Rag!")
    assert hit.path == "/m/a.flac" and hit.how == "name"
    assert l.find("Somebody", "Canción") is None  # a live version is a different recording
    assert l.find("Somebody", "Canción (Live)").path == "/m/b.flac"
    assert l.find("Other Artist", "Maple Leaf Rag") is None


def test_register_real_file(tmp_path, musefs_bin):
    loose = str(tmp_path / "loose.db")
    lib_ = MusefsLibrary(LibConfig(musefs_binary=musefs_bin, loose_db=loose, other_dbs=[]))
    flac = make_flac(str(tmp_path / "dl" / "Folder" / "track.flac"))
    lib_.register(
        flac,
        [
            ("title", "Maple Leaf Rag"),
            ("artist", "Scott Joplin"),
            ("musicbrainz_trackid", "00000000-0000-0000-0000-000000000001"),
        ],
    )
    conn = sqlite3.connect(loose)
    tags = dict(conn.execute("SELECT key, value FROM tags WHERE key IN ('title', 'artist', 'musicbrainz_trackid')"))
    assert tags["title"] == "Maple Leaf Rag" and tags["artist"] == "Scott Joplin"
    assert lib_.find("Scott Joplin", "Maple Leaf Rag").path == os.path.realpath(flac)
    with open(flac, "rb") as fh:  # the file itself is untouched: its own tags are still the uploader's
        assert b"uploader junk" in fh.read()


def test_register_with_the_files_own_tags(tmp_path, musefs_bin):
    loose = str(tmp_path / "loose.db")
    lib_ = MusefsLibrary(LibConfig(musefs_binary=musefs_bin, loose_db=loose, other_dbs=[]))
    flac = make_flac(str(tmp_path / "dl" / "Folder" / "track.flac"))
    seen = {}

    def choose(own):
        seen.update(own)
        return []  # keep the file's own tags

    lib_.register(flac, choose)
    assert seen["title"] == ["uploader junk"]
    conn = sqlite3.connect(loose)
    assert conn.execute("SELECT value FROM tags WHERE key = 'title'").fetchone()[0] == "uploader junk"


def test_live_album_doesnt_pass_for_the_studio_song(tmp_path):
    db = make_store(
        str(tmp_path / "library.db"),
        [
            (
                "/m/unplugged/about.flac",
                {"title": "Night Drive", "artist": "The Example Band", "releasetype": "album; live"},
            )
        ],
    )
    lib_ = MusefsLibrary(LibConfig(loose_db=str(tmp_path / "none.db"), other_dbs=[db]))
    assert lib_.find("The Example Band", "Night Drive") is None  # the studio song isn't owned
    assert lib_.find("The Example Band", "Night Drive (Live)") is None  # titles still have to match in full
    db2 = make_store(
        str(tmp_path / "library2.db"),
        [("/m/firstlight/about.flac", {"title": "Night Drive", "artist": "The Example Band", "releasetype": "album"})],
    )
    lib2 = MusefsLibrary(LibConfig(loose_db=str(tmp_path / "none.db"), other_dbs=[db2]))
    assert lib2.find("The Example Band", "Night Drive").how == "name"
