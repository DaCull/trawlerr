from trawlerr import matcher


def resp(user, files, free=True, queue=0, speed=1_000_000):
    return {"username": user, "files": files, "hasFreeUploadSlot": free, "queueLength": queue, "uploadSpeed": speed}


def f(name, ext="flac", br=None, length=242, size=30_000_000, **kw):
    return {"filename": name, "extension": ext, "bitRate": br, "length": length, "size": size, **kw}


def test_formats():
    assert matcher.file_format(f("a.flac")) == "flac"
    assert matcher.file_format(f("a.mp3", "mp3", 320)) == "320"
    assert matcher.file_format(f("a.mp3", "mp3", 245, isVariableBitRate=True)) == "v0"
    assert matcher.file_format(f("a.mp3", "mp3", 251)) == "v0"
    assert matcher.file_format(f("a.mp3", "mp3", 256)) == "mp3"
    assert matcher.file_format(f("a.mp3", "mp3", 96)) is None
    assert matcher.file_format(f("a.m4a", "m4a")) is None


def test_match_rules():
    t, a = "Maple Leaf Rag", "Scott Joplin"
    ok = r"Music\Scott Joplin\Classic Rags\08 - Maple Leaf Rag.flac"
    assert matcher.is_match(t, a, ok)
    assert not matcher.is_match(t, a, r"Music\Someone Else\08 - Maple Leaf Rag.flac")
    assert not matcher.is_match(t, a, r"Music\Scott Joplin\08 - Maple Leaf Rag (Live).flac")
    assert matcher.is_match("Maple Leaf Rag (Live)", a, r"Music\Scott Joplin\Maple Leaf Rag (Live).flac")
    assert not matcher.is_match(t, a, r"Music\Scott Joplin\Maple Leaf Rag Remix.flac")
    # collaborations: either credited artist in the path is enough
    assert matcher.is_match("Finch Lark", "Ada Lark & Ben Finch", r"Music\Ben Finch\Finch Lark.flac")


def test_duration_and_locks():
    rs = [
        resp("u1", [f(r"Scott Joplin\Maple Leaf Rag.flac", length=300)]),
        resp("u2", [f(r"Scott Joplin\Maple Leaf Rag.flac", isLocked=True)]),
        resp("u3", [f(r"Scott Joplin\Maple Leaf Rag.flac", length=243)]),
    ]
    cands = matcher.candidates(rs, "Maple Leaf Rag", "Scott Joplin", 242.0)
    assert [c.username for c in cands] == ["u3"]


def test_weak_flac_preference():
    name = r"Scott Joplin\Maple Leaf Rag"
    queued_flac = resp("q", [f(name + ".flac")], free=False, queue=25, speed=200_000)
    free_mp3 = resp("m", [f(name + ".mp3", "mp3", 320, size=9_000_000)], free=True, speed=1_000_000)
    free_flac = resp("f", [f(name + ".flac")], free=True, speed=1_000_000)
    order = [c.username for c in matcher.candidates([queued_flac, free_mp3], "Maple Leaf Rag", "Scott Joplin", 242)]
    assert order == ["m", "q"]  # a prompt MP3 beats a long-queued FLAC
    order = [c.username for c in matcher.candidates([free_mp3, free_flac], "Maple Leaf Rag", "Scott Joplin", 242)]
    assert order == ["f", "m"]  # all else equal, FLAC wins


def test_one_candidate_per_user_and_search_text():
    name = r"Scott Joplin\Maple Leaf Rag"
    r = resp("u", [f(name + ".mp3", "mp3", 192), f(name + ".flac")])
    cands = matcher.candidates([r], "Maple Leaf Rag", "Scott Joplin", 242)
    assert len(cands) == 1 and cands[0].fmt == "flac"
    assert matcher.search_text("Ada Lark", "Finch Lark (Deluxe)") == "ada lark finch lark"
    assert matcher.first_name("Ada Lark & Ben Finch") == "ada lark"


def test_band_names_with_ampersands():
    duo = ["Quill & Vellum"]  # MusicBrainz credits the duo as one artist
    assert matcher.search_text(duo[0], "The Lamplighter") == "quill vellum the lamplighter"
    assert matcher.is_match("The Lamplighter", duo, r"Music\Quill & Vellum\Bridge\The Lamplighter.flac")
    assert matcher.is_match("The Lamplighter", duo, r"Music\Quill and Vellum\The Lamplighter.flac")
    assert not matcher.is_match("The Lamplighter", duo, r"Music\Paul Quill\The Lamplighter.flac")
    # a collaboration credits each artist separately; either one in the path will do
    collab = ["Ada Lark", "Ben Finch"]
    assert matcher.is_match("Finch Lark", collab, r"Music\Ben Finch\Finch Lark.flac")
    # free text (not on MusicBrainz) can't tell a duo from a collaboration, so it's split as well
    assert matcher.name_list("Quill & Vellum") == ["quill and vellum", "quill", "vellum"]


def test_live_recordings_in_folders():
    hale = ["Rowan Hale"]
    t = "Long Road Home"
    albums = ["Quiet Hours"]
    ok = r"Music\Rowan Hale\2020 - Quiet Hours\01 Long Road Home.flac"
    assert matcher.is_match(t, hale, ok, albums)
    # a plain filename inside a live or bootleg folder is not the studio recording
    assert not matcher.is_match(t, hale, r"Music\Rowan Hale\Live in Milwaukee\03 Long Road Home.flac", albums)
    assert not matcher.is_match(t, hale, r"Bootlegs\Rowan Hale\2021-11-02 Milwaukee\d1t03 Long Road Home.flac")
    assert not matcher.is_match(t, hale, r"Rowan Hale\Remixes\Long Road Home.flac")
    # ... unless the word belongs to the album or the artist
    assert matcher.is_match(
        "Paper Boats",
        ["Quill & Vellum"],
        r"Quill & Vellum\Live Without Fear\03 Paper Boats.flac",
        ["Live Without Fear"],
    )
    assert matcher.is_match("Glass Harbor", ["Live Oak"], r"Live Oak\Copper Fields\Glass Harbor.flac")
    # asking for a live version needs a live marker somewhere in the path
    band = ["The Example Band"]
    assert matcher.is_match("Night Drive (Live)", band, r"The Example Band\Unplugged at the Hall\01 Night Drive.flac")
    assert not matcher.is_match("Night Drive (Live)", band, r"The Example Band\First Light\05 Night Drive.flac")


def test_unknown_length_comes_after_confirmed():
    name = r"Scott Joplin\Maple Leaf Rag"
    no_len = resp("fast", [f(name + ".flac", length=None)], speed=9_000_000)
    with_len = resp("slow", [f(name + ".mp3", "mp3", 320)], free=False, queue=5, speed=60_000)
    users = [c.username for c in matcher.candidates([no_len, with_len], "Maple Leaf Rag", "Scott Joplin", 242)]
    assert users == ["slow", "fast"]


def test_title_must_name_the_track_not_the_album():
    th = ["The Example Band"]
    wrong = r"music\The Example Band\Station Clock - The Best Of (1992)\The Example Band - Station Clock - The Best Of - 12 - (Only) Embers.flac"
    right = r"music\The Example Band\Second Album\The Example Band - Second Album - 04 - Station Clock.flac"
    assert not matcher.is_match("Station Clock", th, wrong)
    assert matcher.is_match("Station Clock", th, right)
    assert not matcher.is_match(
        "Undertow", ["Example Collective"], r"soundtracks\TV Show - Full Main Theme (Undertow) [Example Collective].mp3"
    )
    assert matcher.is_match(
        "Undertow", ["Example Collective"], r"Example Collective\Third Album\03 - Undertow - 2019 Remaster.flac"
    )
    assert matcher.is_match("Northern Lights", ["Rowan Hale"], r"Music\Rowan Hale\Old Roads\01 Northern Lights.mp3")
    radio = r"Example Duo - Bright Hour (Radio Edit) [feat. Guest Singer]\01 - Bright Hour (Radio Edit) [feat. Guest Singer].flac"
    assert not matcher.is_match("Bright Hour", ["Example Duo", "Guest Singer"], radio)


def test_dance_mixes():
    dp = ["Example Duo"]
    t = "Again Tonight"
    assert not matcher.is_match(t, dp, r"zik\Example Duo - Again Tonight (Somebody's Summer Of Love Mix).mp3")
    assert not matcher.is_match(t, dp, r"Example Duo\Example Duo - Again Tonight (Other DJ Rework).mp3")
    assert matcher.is_match(t, dp, r"Example Duo\Second Album\01 - Again Tonight (Original Mix).flac")
    assert matcher.is_match(t, dp, r"Example Duo\Second Album\01 - Again Tonight.flac")


def test_streaming_style_version_titles():
    assert matcher.tidy_title("Night Drive - Someone Remix") == "Night Drive (Someone Remix)"
    assert matcher.tidy_title("Night Drive - Alternative Version") == "Night Drive (Alternative Version)"
    assert matcher.tidy_title("Night Drive - 2011 Remaster") == "Night Drive"
    assert matcher.tidy_title("Night Drive - Remastered 2009") == "Night Drive"
    assert matcher.tidy_title("Movement I - Allegro") == "Movement I - Allegro"  # part of the title
    band = ["Example Band"]
    remix = "Night Drive (Someone Remix)"
    assert matcher.is_match(remix, band, r"Example Band\Singles\Example Band - Night Drive (Someone Remix).mp3")
    # asking for a remix: the plain song won't do
    assert not matcher.is_match(remix, band, r"Example Band\First Album\03 - Night Drive.flac")
    alt = "Night Drive (Alternative Version)"
    assert matcher.is_match(alt, band, r"Example Band\Rarities\Night Drive (Alternative Version).flac")
    assert not matcher.is_match("Night Drive", band, r"Example Band\Rarities\Night Drive (Alternate Take).flac")
