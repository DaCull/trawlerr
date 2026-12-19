from trawlerr.config import MusicBrainz as MBConfig
from trawlerr.musicbrainz import MusicBrainz, first_album


def rel(title, date, ptype="Album", status="Official", secondary=None, rid="r", rgid="rg"):
    return {
        "id": rid,
        "title": title,
        "date": date,
        "status": status,
        "release-group": {"id": rgid, "primary-type": ptype, "secondary-types": secondary or []},
    }


def test_first_album_prefers_official_original_album():
    rels = [
        rel("Greatest Hits", "1990", secondary=["Compilation"], rid="c"),
        rel("Single", "1984", ptype="Single", rid="s"),
        rel("The Album", "1985", rid="a"),
        rel("The Album (Deluxe)", "2010", rid="d"),
        rel("Bootleg", "1983", status="Bootleg", rid="b"),
    ]
    assert first_album(rels)["id"] == "a"


def make(results):
    mb = MusicBrainz(MBConfig(contact="test@example.com", interval_s=0))
    calls = []

    def fake_get(path, params):
        calls.append((path, params))
        return results(path, params)

    mb._get = fake_get
    return mb, calls


REC = {
    "id": "11111111-1111-1111-1111-111111111111",
    "title": "Finch Lark",
    "score": 100,
    "length": 200000,
    "artist-credit": [
        {"name": "Ada Lark", "joinphrase": " & ", "artist": {"id": "a1", "name": "Ada Lark"}},
        {"name": "Ben Finch", "artist": {"id": "a2", "name": "Ben Finch"}},
    ],
    "releases": [rel("Finch Lark", "2024-01-01", rid="r1", rgid="g1")],
}


def test_find_collaboration_and_tags():
    other = {**REC, "id": "22222222-2222-2222-2222-222222222222", "title": "Finch Lark (Live)"}
    mb, _calls = make(lambda p, q: {"recordings": [other, REC]})
    rec = mb.find("Ada Lark & Ben Finch", "Finch Lark")
    assert rec.mbid == REC["id"] and rec.artist == "Ada Lark & Ben Finch"
    assert rec.artist_names == ["Ada Lark", "Ben Finch"]
    assert rec.album_titles == ["Finch Lark"]
    assert rec.length_s == 200.0 and rec.album == "Finch Lark" and rec.album_mbid == "r1"
    tags = dict(rec.tags())
    assert tags["musicbrainz_trackid"] == REC["id"] and tags["musicbrainz_releasegroupid"] == "g1"
    assert "trawlerr/" in mb.headers["User-Agent"] and "test@example.com" in mb.headers["User-Agent"]


def test_find_rejects_wrong_artist_and_length():
    mb, _ = make(lambda p, q: {"recordings": [REC]})
    assert mb.find("Someone Else", "Finch Lark") is None
    assert mb.find("Ada Lark", "Finch Lark", length_s=400) is None
    assert mb.find("Ada Lark", "Finch Lark").mbid == REC["id"]


def test_identify_by_mbid_uses_lookup():
    mb, calls = make(lambda p, q: REC)
    rec = mb.identify(mbid=REC["id"].upper())
    assert rec.mbid == REC["id"] and calls[0][0] == f"/ws/2/recording/{REC['id']}"


def test_typo_found_by_fuzzy_search():
    right = {
        **REC,
        "id": "33333333-3333-3333-3333-333333333333",
        "title": "Sunflower Slow Drag",
        "artist-credit": [
            {"name": "Scott Hayden", "joinphrase": " & ", "artist": {"id": "a3", "name": "Scott Hayden"}},
            {"name": "Scott Joplin", "artist": {"id": "a4", "name": "Scott Joplin"}},
        ],
    }
    live = {**right, "id": "44444444-4444-4444-4444-444444444444", "title": "Sunflower Slow Drag (Live)"}
    other = {**right, "id": "55555555-5555-5555-5555-555555555555", "title": "Sunflower"}

    def answer(path, q):
        return {"recordings": [live, other, right] if "~" in q["query"] else []}

    mb, calls = make(answer)
    rec = mb.find("scott hayden, scott joplin", "sunflower slow dragg")
    assert rec.mbid == right["id"] and rec.title == "Sunflower Slow Drag"
    exact, fuzzy = calls[0][1]["query"], calls[-1][1]["query"]
    assert len(calls) == 3  # exact without live/demo recordings, exact with them, then typo-tolerant
    assert "NOT comment:(" in exact
    assert 'recording:"sunflower slow dragg"' in exact or "dragg" in exact
    assert "dragg~" in fuzzy and "artistname:(scott~ joplin~)" in fuzzy
    # a typo search never turns a title into a different one, or a version of it
    mb, _ = make(lambda p, q: {"recordings": [live, other]})
    assert mb.find("Scott Hayden", "Sunflower Slow Dragg") is None


def test_unidentified_tracks_keep_tidy_file_tags():
    from trawlerr.acquire import unidentified_tags
    from trawlerr.musicbrainz import Recording

    rec = Recording(None, "sunflower slow drag", "scott hayden, scott joplin")
    own = {"title": ["Sunflower Slow Drag"], "artist": ["Scott Joplin & Scott Hayden"]}
    assert unidentified_tags(rec, own) == []  # the file agrees: keep its tidier tags
    junk = {"title": ["Track 05"], "artist": ["Unknown"]}
    assert dict(unidentified_tags(rec, junk))["title"] == "sunflower slow drag"


def test_studio_recording_preferred_over_live_and_edits():
    def recording(rid, disamb="", secondary=None, video=False):
        return {
            **REC,
            "id": rid,
            "title": "Northern Lights",
            "disambiguation": disamb,
            "video": video,
            "artist-credit": [{"name": "Rowan Hale", "artist": {"id": "bd", "name": "Rowan Hale"}}],
            "releases": [rel("X", "1976", secondary=secondary, rid="r-" + rid)],
        }

    live = recording("live1", "live, 1975-12-08: Madison Square Garden", secondary=["Live"])
    video = recording("vid1", video=True)
    studio = recording("studio1")
    mb, calls = make(lambda p, q: {"recordings": [live, video, studio]})
    assert mb.find("Rowan Hale", "Northern Lights").mbid == "studio1"
    assert "NOT comment:(" in calls[0][1]["query"] and "live" in calls[0][1]["query"]
    # asked for live: no exclusion, and the live recording is fine
    mb, calls = make(lambda p, q: {"recordings": [studio, live]})
    mb.find("Rowan Hale", "Northern Lights (Live)")
    assert "NOT comment" not in calls[0][1]["query"]


def test_other_versions_are_marked_in_the_loose_title():
    from trawlerr.acquire import unidentified_tags
    from trawlerr.musicbrainz import Recording

    live = Recording("m", "Night Drive", "The Example Band", disambiguation="live, 1993-11-18: Unplugged at the Hall")
    assert live.version == "Live" and dict(live.tags())["title"] == "Night Drive (Live)"
    edit = Recording("m", "Bright Hour", "Example Duo", disambiguation="radio edit")
    assert dict(edit.tags())["title"] == "Bright Hour (Radio Edit)"
    already = Recording("m", "Song (Live)", "X", disambiguation="live")
    assert dict(already.tags())["title"] == "Song (Live)"
    assert dict(Recording("m", "Song", "X").tags())["title"] == "Song"
    # unidentified: a requested "(Live)" stays in the title even when the file's tags are kept
    req = Recording(None, "Night Drive (Live)", "The Example Band")
    assert unidentified_tags(req, {"title": ["Night Drive"], "artist": ["The Example Band"]}) == [
        ("title", "Night Drive (Live)")
    ]
    assert unidentified_tags(req, {"title": ["Night Drive (Live)"], "artist": ["The Example Band"]}) == []


def test_unmarked_bootleg_and_artist_typo():
    def recording(rid, length, secondary=None, artist="Example Band"):
        return {
            **REC,
            "id": rid,
            "title": "Evening",
            "length": length * 1000,
            "disambiguation": "",
            "artist-credit": [{"name": artist, "artist": {"id": "pj", "name": artist}}],
            "releases": [rel("X", "2005", secondary=secondary, rid="r-" + rid)],
        }

    bootleg = recording("boot", 570, secondary=["Live"])  # an official bootleg, no note on the recording
    studio = recording("ten", 343)
    mb, calls = make(lambda p, q: {"recordings": [bootleg, studio]})
    assert mb.find("Example Band", "Evening").mbid == "ten"
    q = calls[0][1]
    assert "NOT secondarytype:live" in q["query"] and q["limit"] == 25
    # a typo in the artist's name is forgiven in the typo-tolerant pass
    smith = {
        **studio,
        "id": "es",
        "title": "Maple Leaf Rag",
        "artist-credit": [{"name": "Scott Joplin", "artist": {"id": "e", "name": "Scott Joplin"}}],
    }
    mb, calls = make(lambda p, q: {"recordings": [smith] if "joplin~" in q["query"] else []})
    rec = mb.find("Scot Joplin", "Mapel Leaf Rag")
    assert rec.mbid == "es" and rec.artist == "Scott Joplin"


def test_album_hint_and_room_for_live_versions():
    def recording(rid, disamb="", secondary=None):
        return {
            **REC,
            "id": rid,
            "title": "Glass Harbor",
            "disambiguation": disamb,
            "artist-credit": [{"name": "The Example Band", "artist": {"id": "n", "name": "The Example Band"}}],
            "releases": [rel("X", "1991", secondary=secondary, rid="r-" + rid)],
        }

    studio = [recording(f"s{i}") for i in range(10)]
    live = [recording(f"l{i}", "live, 1992", ["Live"]) for i in range(4)]

    def answer(path, q):
        if "release:" in q["query"]:
            return {"recordings": [studio[3]]}
        return {"recordings": studio if "NOT secondarytype" in q["query"] else live + studio}

    mb, calls = make(answer)
    assert mb.find("The Example Band", "Glass Harbor", album="Open Water").mbid == "s3"
    assert 'release:"open water"' in calls[0][1]["query"].lower()
    alts = mb.alternatives("The Example Band", "Glass Harbor", limit=6)
    assert [a.mbid for a in alts] == ["s0", "s1", "s2", "s3", "l0", "l1"]  # a third kept for live versions
    assert [a.mbid for a in mb.alternatives("The Example Band", "Glass Harbor", album="Open Water")] == ["s3"]


def test_isrc_lookup():
    def recording(rid, length, disamb=""):
        return {
            **REC,
            "id": rid,
            "title": "Maple Leaf Rag",
            "length": length * 1000,
            "disambiguation": disamb,
            "artist-credit": [{"name": "Scott Joplin", "artist": {"id": "sj", "name": "Scott Joplin"}}],
        }

    edit = recording("edit", 150, "radio edit")
    far = recording("far", 300)
    close = recording("close", 190)

    def answer(path, q):
        assert path == "/ws/2/isrc/USAB10000001" and "releases" in q["inc"]
        return {"recordings": [edit, far, close]}

    mb, _ = make(answer)
    rec = mb.identify("Scott Joplin", "Maple Leaf Rag", isrc="us-ab1-00-00001", length_s=188)
    assert rec.mbid == "close" and rec.identified_by == "isrc"
    assert mb.by_isrc("not an isrc") is None


def test_answers_are_cached(tmp_path, monkeypatch):
    from trawlerr import musicbrainz
    from trawlerr.musicbrainz import Cache

    hits = []

    def fake_http(method, url, **kw):
        hits.append(url)
        if "/ws/2/recording/" in url:
            return {**REC}
        return {"recordings": [{**REC, "score": 100}]} if "finch" in url.lower() else {"recordings": []}

    monkeypatch.setattr(musicbrainz, "http_json", fake_http)
    clock = [1000.0]
    cache = Cache(str(tmp_path / "t.db"), now=lambda: clock[0])
    mb = MusicBrainz(MBConfig(contact="x", interval_s=0), cache)
    first = mb.find("Ada Lark & Ben Finch", "Finch Lark")
    n = len(hits)
    assert mb.find("Ada Lark & Ben Finch", "Finch Lark").mbid == first.mbid and len(hits) == n  # from the cache
    assert mb.lookup(first.mbid).mbid == first.mbid and len(hits) == n  # filled in by the search
    clock[0] += 31 * 86400
    mb.find("Ada Lark & Ben Finch", "Finch Lark")
    assert len(hits) > n  # expired after 30 days
    # nothing found: remembered for 3 days only
    mb.find("Nobody", "Nothing")
    m = len(hits)
    clock[0] += 2 * 86400
    mb.find("Nobody", "Nothing")
    assert len(hits) == m
    clock[0] += 2 * 86400
    mb.find("Nobody", "Nothing")
    assert len(hits) > m
