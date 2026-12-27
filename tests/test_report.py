"""Why a song wasn't found, in words; the bug report, which must hold nothing private; and
what trying songs has come to."""

import json
import logging

import pytest

from trawlerr import matcher, report
from trawlerr.acquire import ending, in_words, why_none
from trawlerr.app import App
from trawlerr.config import Config, User
from trawlerr.musicbrainz import Recording
from trawlerr.util import HttpError

SONG = Recording("mbid", "Night Drive", "Example Band", length_s=245.0)


def files(*names, user="u", **more):
    return [{"username": user, "files": [{"filename": n, "extension": n.rsplit(".", 1)[-1], **more} for n in names]}]


def survey(responses, rejected=()):
    return matcher.survey(responses, SONG.title, matcher.name_list(SONG.artist), SONG.length_s, rejected=set(rejected))


def test_every_file_is_accounted_for():
    good = "Example Band/Night Drive.flac"
    responses = [
        *files(good, length=192),
        *files(good, length=192, user="b"),
        *files(good, length=340, user="c"),
        *files(
            "Example Band/Night Drive (Live).flac", "Example Band/Other.flac", "Someone/Night Drive.mp3", length=245
        ),
        *files("Example Band/Night Drive.wma", length=245),
        *files(good, length=245, user="d", isLocked=True),
        *files(good, length=245, user="e"),
        *files(good, length=245, user="f"),
        *files(good, length=192),  # the same file in another search
    ]
    found = survey(responses, rejected=[("e", good)])
    assert found == {"files": 10, "length": 3, "version": 1, "song": 2, "format": 1, "locked": 1, "rejected": 1, "fits": 1,
                     "lengths": {192: 2, 340: 1}}  # fmt: skip
    # what it calls fitting is what's picked
    picked = matcher.candidates(responses, SONG.title, matcher.name_list(SONG.artist), SONG.length_s)
    assert {c.username for c in picked} == {"e", "f"}  # (turned down ones are left out afterwards)


def test_in_words():
    assert "nobody online shares it right now" in why_none(survey([]), SONG)
    assert "check how it's written" in why_none(survey([]), Recording(None, "Night Drive", "Example Band"))
    assert why_none(survey(files("Someone/Else.flac")), SONG) == "the searches found 1 file, but none is this song"
    said = why_none(survey(files("Example Band/Night Drive.flac", "x/y.mp3", length=192)), SONG)
    assert said == "1 of the 2 files found is this song, but it can't be used: another length (3:12; it should be 4:05)"
    both = [*files("Example Band/Night Drive.flac", length=192), *files("Example Band/Night Drive (Live).flac")]
    assert why_none(survey(both), SONG) == (
        "2 of the 2 files found are this song, but none can be used: 1 another length (3:12; it should be 4:05), "
        "1 another version (live, a remix ...)"
    )
    assert ending("Completed, Rejected") == "the uploader refused" and ending("Completed, New") == "completed, new"
    slskd = "http://slskd:5030/api/v0/searches"
    assert "isn't logged in to Soulseek" in in_words(HttpError(409, slskd, "must be connected and logged in"))
    assert "turned down trawlerr's key" in in_words(HttpError(401, slskd))
    assert in_words(ValueError("x")) == "ValueError: x"
    assert "isn't running" in in_words(ConnectionRefusedError("Connection refused"))


PRIVATE = ["Secret Song", "Hidden Artist", "Quiet Album", "peer-name", "listener-name", "private.example.org",
           "10.9.8.7", "key-0123456789abcdef", "/mnt/hidden", "me@example.net", "Personal Library", "admin-name"]  # fmt: skip


@pytest.fixture
def app(tmp_path):
    cfg = Config()
    cfg.server.api_key = cfg.navidrome.api_key = cfg.slskd.api_key = "key-0123456789abcdef"
    cfg.server.database = str(tmp_path / "t.db")
    cfg.slskd.url, cfg.navidrome.url = "http://10.9.8.7:1", "http://private.example.org:1"
    cfg.slskd.downloads_dir, cfg.library.loose_db = "/mnt/hidden", str(tmp_path / "none.db")
    cfg.musicbrainz.contact, cfg.gate.admin, cfg.gate.per_day = "me@example.net", "admin-name", 3
    cfg.lifecycle.judge_libraries = ["Personal Library"]
    cfg.users = [User("listener-name", "key-0123456789abcdef"), User("admin-name", "key-0123456789abcdef")]
    app = App(cfg)
    app.recent_log = report.RecentLog()
    yield app
    app.jobs.shutdown()


def add(app, state, **result):
    rec = {"artist": "Hidden Artist", "title": "Secret Song", "album": "Quiet Album"}
    request = json.dumps({"artist": "Hidden Artist", "title": "Secret Song"})
    app.jobs._exec("INSERT OR IGNORE INTO jobs (id, created, client) VALUES ('j', 1, 'x')")
    app.jobs._exec(
        "INSERT INTO items (job_id, position, request, state, result, updated) VALUES ('j', 0, ?, ?, ?, ?)",
        (request, state, json.dumps({"recording": rec, **result}), app.jobs.now()),
    )


def test_the_report_holds_nothing_private(app):
    add(app, "fetched", path="/mnt/hidden/Secret Song.flac", source={"user": "peer-name"}, timings={"search": 12.5})
    add(app, "not_found", reason="peer-name: x", misses={"files": 9, "song": 5, "length": 4, "lengths": {"192": 4}})
    add(app, "not_found", misses={"files": 0})
    add(app, "not_found", misses={"downloads": {"the uploader refused": 2, "Secret Song: peer-name": 1,
                                                "slskd refused to queue it (500: peer-name)": 1}})  # fmt: skip
    add(app, "failed", reason="HttpError: HTTP 500 for http://10.9.8.7:1/api/v0/searches: Secret Song")
    add(app, "failed", reason="Secret Song went wrong")
    ours, theirs = logging.getLogger("trawlerr.test_report"), logging.getLogger("elsewhere")
    for log in (ours, theirs):
        log.addHandler(app.recent_log)
    ours.warning("asking about %s failed: %s", "Secret Song", OSError("Connection refused by 10.9.8.7"))
    theirs.warning("Secret Song at 10.9.8.7")
    try:
        raise RuntimeError("Secret Song timed out")
    except RuntimeError:
        ours.exception("track %s failed", "peer-name")
    ours.info("not a warning")
    for log in (ours, theirs):
        log.removeHandler(app.recent_log)
    text = report.build(app)
    assert [x for x in PRIVATE if x.lower() in text.lower()] == []
    for said in ("- not_found 3, failed 2, fetched 1", "found no file at all: 1", "not the song 5, another length 4",
                 "the uploader refused 2, other 1, slskd refused to queue it 1", "HttpError, HTTP 500 1, other 1",
                 "search 12.5", "gate.per_day: 3", "slskd.url: set", "users: 2", "slskd: error",
                 "asking about %s failed: %s [OSError: Connection refused]", "(from elsewhere)",
                 "track %s failed [RuntimeError: timed out; at test_report.py:"):  # fmt: skip
        assert said in text, (said, text)
    assert "not a warning" not in text and "couldn't be read" not in text


def test_an_empty_one(app):
    text = report.build(app)
    assert "## Latest warnings and errors\n- none" in text and "couldn't be read" not in text


def test_songs_tried(app, tmp_path):
    assert report.tried(app)["songs"] == 0
    add(app, "fetched", path="a")
    add(app, "fetched", path="b")
    add(app, "fetched", path="b")  # asked for again after it was removed
    add(app, "not_found")
    with app.gate.lock, app.gate.conn:
        for i, (state, size) in enumerate((("imported", 300), ("held", None), ("rejected", None))):
            app.gate.conn.execute(
                "INSERT INTO album_requests (id, releasegroup, requested_by, tracks, state, created, size) "
                "VALUES (?, ?, '[]', '[]', ?, 1, ?)",
                (str(i), str(i), state, size),
            )
    app.library.loose_tracks = lambda: [{"path": str(tmp_path / "a")}, {"path": str(tmp_path / "gone")}]
    (tmp_path / "a").write_bytes(b"12345")
    assert report.tried(app) == {"songs": 2, "songs_30_days": 2, "albums_of_songs": 1, "kept": 2, "kept_bytes": 5,
                                 "albums_asked": 3, "albums_got": 1, "albums_bytes": 300}  # fmt: skip
