# How trawlerr is built

For anyone who wants to read, review or change the code. What it does for its users is in the
[README](README.md) and the [guide](docs/guide.md).

trawlerr is one Python process with one SQLite database. It has no web framework, no message queue
and no build step for the page.

```mermaid
flowchart LR
  bot[A bot, or you] -->|asks for songs| api[api.py, cli.py]
  api --> jobs[jobs.py: the queue]
  jobs --> acquire[acquire.py: one song, start to end]
  acquire --> mb[MusicBrainz]
  acquire --> slskd
  acquire --> library[library.py or folder.py]
  library --> nd[Navidrome]
  nd -->|plays, ratings, playlists| lifecycle[lifecycle.py + policy.py]
  lifecycle -->|loved| gate[gate.py: album requests]
  lifecycle -->|not wanted| report[cleanup report]
  gate -->|approved| Lidarr
```

## A song, from request to file

`POST /api/v1/requests` becomes a job with a row for each song (`jobs.py`). A small pool of threads
works through the rows, and each one goes through `Acquirer.acquire` (`acquire.py`):

1. **Blocked?** If the person it's for doesn't want this song, it ends here.
2. **Owned under that name?** Then nothing else is needed, not even MusicBrainz.
3. **Which recording is it?** `musicbrainz.py` decides, by ID, ISRC or name. The first Soulseek search
   already runs meanwhile, as each takes about 15 seconds.
4. **Owned after all?** Asked again, now that the recording is known.
5. **Which file?** `matcher.py` throws out files that can't be right (length, title, artist, another
   version, too small for their length) and ranks the rest. If nothing fits, a few other recordings
   of the same title are tried.
6. **Sure enough?** If the request asked for a review, the song stops here as `awaiting_review`, with
   its candidates saved, until an answer comes or its time runs out.
7. **Download**, best file first, moving on when one fails or stalls. If the only one left is in its
   uploader's queue, the song is set aside (`waiting_for_uploader`) and its thread is free again.
8. **Check** the real length and size of what arrived, as listings can say anything.
9. **Hand over**: the library registers it, Navidrome scans, and the song's Navidrome ID goes back to
   whoever asked.

A song's state is written down at each step, so a restart picks up what was unfinished.

## After that: signals, rules, albums

Once an hour `lifecycle.py` reads Navidrome as each person, with their own key: plays, last play,
rating, star, and the songs in their playlists. `policy.py` is pure: signals and rules go in, a
verdict comes out. Each person gets a verdict on each song, and these are combined into one decision.

- **Upgrade** goes to `gate.py`: one request for each album, however many songs or people want it. The
  gate holds it for approval, sends it to Lidarr within the caps, and follows it until it's there.
- **Purge** only goes on the cleanup report. A person removes songs from it by ID, and at that moment
  the report is made again: a song that's no longer on it is refused.
- **Block** is kept per person and checked at the start of every request for them.

## What must always hold

If you change something, these are what to keep. Most have a test that fails when they don't.

1. **Only trawlerr's own files are ever deleted.** For musefs: registered in the loose store *and*
   inside slskd's downloads. For a folder: carrying trawlerr's mark *and* inside `loose_dir`.
2. **Nothing is judged on half the facts.** While one person's signals can't be read, nothing is
   purged.
3. **Nobody loses what they like.** One person who wants a song is enough to keep it. Before a single
   song makes way for its album copy, everyone's playlists, stars and ratings are moved over, and if
   that fails the song stays.
4. **A bot can't reach the tracker.** Approving albums, removing files and changing settings need the
   admin key or someone signed in. A bot has a fetch key: it can ask for songs and answer about its own,
   which includes deleting a wrong download, but not one that somebody starred or rated 4 or 5.
5. **Sent means counted.** An album counts towards the caps from before it's sent. If Lidarr's answer
   never came, it goes on counting until that's settled.
6. **Private things stay private.** Keys stay out of errors, logs and answers. The bug report is built
   from a list of what may be in it, and isn't cleaned up afterwards.
7. **Originals aren't changed.** musefs keeps tags beside the file. The folder library writes them into
   its own copy.

## Where things are

| Files | What they do |
| --- | --- |
| `acquire.py`, `jobs.py`, `matcher.py` | getting a song: the steps, the queue, choosing a file |
| `musicbrainz.py`, `slskd.py`, `navidrome.py`, `lidarr.py` | one client for each service |
| `library.py`, `folder.py` | the two places songs can go: musefs, or a plain folder |
| `remembered.py` | which file answered a request worded a certain way |
| `lifecycle.py`, `policy.py` | what people think of songs, and what follows from it |
| `gate.py` | album requests, approvals and caps |
| `api.py`, `web.py`, `web/` | the API, and the page's files |
| `auth.py`, `keys.py` | signing in, and API keys |
| `config.py`, `overrides.py` | the settings file and environment, and settings changed on the page |
| `status.py`, `report.py` | health, background tasks, the bug report |
| `app.py`, `cli.py` | putting it all together, and the command line |

A new kind of library needs the methods listed at the top of `library.py`, and a line in
`make_library`.

**Threads**: a pool that works on songs, a second one for early searches, one thread for each web
request, and three loops: reviews and set-aside downloads (every minute), signals (hourly) and album
requests (every 5 minutes).

**The database** is `trawlerr.db`. Each module makes the tables it uses. The folder library keeps
nothing there: the files and their tags are the record.

**The page** is plain JavaScript that only uses the API. Text from outside (file names, tags) is always
put in as text, never as HTML.

## Where a review would help most

Anything that deletes files (`library.py`, `folder.py`, `Lifecycle.remove`), the gate's counting
(`gate.py`), and who may do what (`auth.py`, `keys.py`, `web.py`, `api.py`).

## Working on it

```sh
pip install -e ".[musefs,folder,test]"
pytest            # unit and end-to-end tests (fake slskd; real musefs and Navidrome if available)
ruff check src tests
mypy                # the typed modules listed in pyproject.toml
```

The end-to-end test uses a real `musefs` binary (`MUSEFS_BIN`, or a musefs
checkout in `MUSEFS_REPO`) and `ffmpeg` to make test audio; it is skipped
without them. The folder library is tested with a real Navidrome if `NAVIDROME_BIN` names
its program.
