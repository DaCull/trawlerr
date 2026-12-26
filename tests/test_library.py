import os
import sqlite3

import pytest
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


def test_find_falls_back_to_the_plain_title_unless_a_version_is_asked(tmp_path):
    l = lib(
        tmp_path,
        [
            ("/m/a.flac", {"title": "The Entertainer", "artist": "Scott Joplin"}),
            ("/m/b.flac", {"title": "Solace (Single Version)", "artist": "Scott Joplin"}),
            ("/m/c.flac", {"title": "Solace", "artist": "Scott Joplin"}),
        ],
    )
    hit = l.find("Scott Joplin", "The Entertainer (Single Version)")
    assert hit.path == "/m/a.flac" and hit.title == "The Entertainer" and hit.artist == "Scott Joplin"
    assert l.find("Scott Joplin", "The Entertainer (feat. Somebody)").path == "/m/a.flac"
    assert l.find("Scott Joplin", "The Entertainer (Live)") is None
    assert l.find("Scott Joplin", "The Entertainer (Radio Edit)") is None
    assert l.find("Scott Joplin", "The Entertainer (Someone Remix)") is None
    # the full title wins over the plain one
    assert l.find("Scott Joplin", "Solace (Single Version)").path == "/m/b.flac"


def test_register_waits_out_a_locked_store(tmp_path, monkeypatch):
    pytest.importorskip("musefs_common")
    from trawlerr import library

    l = lib(tmp_path, [])
    calls, slept = [], []

    def flaky(*a):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("musefs: scanning x: database is locked: Error code 5")
        return 7

    monkeypatch.setattr(l, "_register", flaky)
    monkeypatch.setattr(library.time, "sleep", slept.append)
    assert l.register("/dl/x.flac", []) == "/dl/x.flac"
    assert len(calls) == 3 and slept == [5, 10]

    def broken(*a):
        raise RuntimeError("musefs did not ingest /dl/x.flac")

    monkeypatch.setattr(l, "_register", broken)
    try:
        l.register("/dl/x.flac", [])
        raise AssertionError("other errors aren't retried")
    except RuntimeError as e:
        assert "did not ingest" in str(e)


def test_navidrome_find_song_tolerates_artist_spelling():
    from trawlerr.navidrome import Navidrome

    nav = Navidrome.__new__(Navidrome)
    songs = [
        {"id": "nd-1", "title": "Night Drive", "artist": "Example Band • Guest Singer", "displayArtist": ""},
        {"id": "nd-2", "title": "Night Drive (Live)", "artist": "Example Band"},
    ]
    nav._call = lambda *a, **kw: {"searchResult3": {"song": songs}}
    assert nav.find_song("Night Drive", "Example Band & Guest Singer") == "nd-1"
    assert nav.find_song("Night Drive", "Example Band") == "nd-1"
    assert nav.find_song("Night Drive", "Other Band") is None


def test_owned_at_reads_the_loose_track(tmp_path):
    l = lib(tmp_path, [], [("/dl/x.mp3", {"title": "Night Drive (Single Edit)", "artist": "Example Band"})])
    o = l.owned_at("/dl/x.mp3")
    assert o.how == "earlier request" and o.title == "Night Drive (Single Edit)" and o.artist == "Example Band"
    assert l.owned_at("/dl/gone.mp3") is None
