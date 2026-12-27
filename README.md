<picture>
  <source media="(prefers-color-scheme: dark)" srcset="src/trawlerr/web/logo.svg">
  <img src="assets/logo-light.svg" alt="trawlerr's logo: a record in a fishing net" width="120">
</picture>

# trawlerr

Fetches individual tracks from Soulseek for bots and playlists.

A bot (or you, from the command line) asks trawlerr to make sure some recordings
are playable. For each one trawlerr identifies the recording on MusicBrainz,
checks whether it is already in the library, and otherwise finds the best file
on Soulseek through [slskd](https://github.com/slskd/slskd), downloads it,
registers it in the library with MusicBrainz tags, has the media server pick it
up, and reports the media server's track ID back.

trawlerr decides *how* to get a track, never *what* to get: that is the bots'
job, and bots talk to trawlerr only through its API.

Status: v0.21, personal use. Media server: Navidrome. Fetched songs go into a plain folder,
or stay untouched behind [musefs](https://github.com/DaCull/musefs): see
[Where the songs go](#where-the-songs-go).

**Keep trawlerr on a private network.** It speaks plain HTTP, and its admin key and
sign-in can delete files and send albums to a tracker account (see SECURITY.md).

## Written mostly by AI: human review wanted

This code is written primarily by AI models (Claude and Qwen). I steer the project,
decide how it should behave, and run it on my own server, and I'm doing my best to
make it a quality product. But I'm an idiot who barely knows enough Python to follow
along on a good day. I've read most of the code, and even understood a lot of it, but
I'm far from having the skills to write it or thoroughly review it.

It has automated tests, and AI models have reviewed it, but as far as I know no
experienced developer has. trawlerr can delete files from its
loose-tracks library, and it can send album downloads to a private-tracker account.
Read the defaults before you change them, and decide for yourself whether to trust it
with yours.

If you do know what you're doing, a review would be very much appreciated, whether
it's one function or the whole design. The places where a mistake would hurt most are
sign-in and API keys (`auth.py`, `keys.py`, `web.py`), anything that deletes
files (`library.py`, `lifecycle.py`) and the tracker gate (`gate.py`). Please open an issue or a pull request; blunt is
fine. For security problems, see [SECURITY.md](SECURITY.md).

## Install

You need Docker with Compose, and a [Soulseek](https://www.slsknet.org) account (a name nobody
has yet makes one). [compose.yaml](compose/compose.yaml) starts four things: Navidrome, which
plays your music; slskd, which talks to Soulseek; trawlerr; and
[reckonerr](https://github.com/DaCull/reckonerr), which makes playlists and asks trawlerr for
their songs. The images are for x86-64 and ARM.

**1. Get the two files**, in a folder of their own:

```sh
mkdir trawlerr && cd trawlerr
curl -fLO https://github.com/DaCull/trawlerr/releases/latest/download/compose.yaml
curl -fL -o .env https://github.com/DaCull/trawlerr/releases/latest/download/env.example
chmod 600 .env
```

**2. Fill in the first part of `.env`**, then let this make up the keys:

```sh
for k in SLSKD_WEB_PASSWORD SLSKD_API_KEY TRAWLERR_API_KEY TRAWLERR_FETCH_API_KEY; do
  sed -i "s|^$k=\$|$k=$(openssl rand -hex 24)|" .env
done
```

**3. Make the folders**, and the one you gave as `LOOSE_DIR`, as the user in `PUID` (Docker would
make them too, but as root, and then nothing can write to them):

```sh
mkdir -p data/navidrome data/slskd data/trawlerr data/reckonerr data/downloads data/share
```

**4. Start Navidrome and slskd**, and set Navidrome up at `http://<your server>:4533`:

```sh
docker compose up -d navidrome slskd
```

- Make your account, with the name you put in `NAVIDROME_USER`.
- Settings > Libraries: add one called `Loose tracks`, with the path `/loose`.
- Your name, top right > Players & API keys: make a key, and put it in `.env` as
  `NAVIDROME_API_KEY`.

**5. Start the rest**, and check it:

```sh
docker compose up -d
docker compose exec trawlerr trawlerr check-config
docker compose exec reckonerr reckonerr check-config
docker compose exec trawlerr trawlerr set-password       # for trawlerr's web page
```

trawlerr's web page is on port 7979, reckonerr's on 7980 (sign in with your Navidrome account),
slskd's on 5030. To try it: `docker compose exec trawlerr trawlerr get "Scott Joplin - Maple Leaf Rag"`.
Soulseek works much better if port 50300 can be reached from outside: forward that one in your
router, and none of the others.

**To update**: `docker compose pull && docker compose up -d`. What changed is in
[CHANGELOG.md](CHANGELOG.md).

You run Navidrome, slskd or Lidarr already? Take what you have out of `compose.yaml`; the comments
there and in `.env` say what to set instead. trawlerr has to see slskd's downloads folder.

## How a track is chosen

- The file's duration must be within a few seconds of the MusicBrainz length,
  its file name must contain the title and its path one of the credited artists,
  and it must not be an unrequested Live/Remix/Acoustic/... variant.
- If no file fits the recording MusicBrainz picked (often a radio edit or an
  unmarked bootleg among many same-titled recordings), the next likely
  recordings with a different length are tried, reusing the same search results.
- Survivors are ranked by format (FLAC, then MP3 V0, MP3 320, other MP3) plus
  how soon the uploader can start (free slot, queue, speed). The FLAC preference
  is weak on purpose: an MP3 that starts now beats a FLAC stuck in a queue.
- A download that hasn't started (or stalls) within `start_timeout_s` is
  cancelled and the next candidate is tried; a track gives up after
  `track_timeout_s`.
- Only the same recording counts as already owned (by MusicBrainz recording ID,
  or by artist and full title): a live version is not the studio track. Tracks
  from releases tagged as live don't count for a studio request, and loose
  tracks MusicBrainz marks as another version get it in their title ("Song (Live)").

## Where the songs go

Fetched songs are kept apart from your own music, in a library of their own ("Loose
tracks"), so they can be tried, judged and cleaned up without touching it. Two ways:

**A folder** (`[library] backend = "folder"`), for most people. Each download is copied to
`loose_dir` as `Artist/Album/Title.flac`, with its MusicBrainz tags written into that copy,
and then removed from slskd's downloads. To set it up:

1. Make a folder for it, outside your main music folder and slskd's downloads, writable
   by UID 1000.
2. Mount it in trawlerr's container (writable) and in Navidrome's (read-only is enough), and
   put trawlerr's path for it in `loose_dir`.
3. In Navidrome, add it as a second library called "Loose tracks" (Settings > Libraries), and
   let each user see it.

trawlerr marks its files with a tag (`FETCHEDBY=trawlerr`) and only ever judges or deletes
files with that mark; take the tag out of one to keep it for good. Your main library is never
read or changed: Navidrome is asked what's in it, so the user of `[navidrome] api_key` must be
able to see all of it.

**musefs** (`backend = "musefs"`), if you run it: the downloaded file stays where it is and is
never changed, and its tags live in a musefs store. It needs FUSE and an x86-64 machine.

There's no way yet to move songs from one to the other.

## Exact versions: MusicBrainz IDs and review

Matching by "Artist - Title" is good but not perfect: trawlerr can't know which
live version, remaster or cover you meant. Two ways to take control:

- **Name the album** (`"album": "Open Water"`): MusicBrainz is searched on that release first.
- **Ask for a MusicBrainz recording ID** (`mbid`) instead of a name. Use
  `GET /api/v1/recordings` to find one; it lists live and other versions too.
- **Review**: send `"review": true` (for the whole request or one track). After
  searching, the track stops at `awaiting_review` with what trawlerr would fetch
  (`review.candidates`, best first, with length checks), the MusicBrainz
  recording it settled on and the others it considered (`review.alternatives`).
  Answer within the review window (an hour by default), or the track ends as
  `expired` and you start over.
- **Review window and timeout**: a requester whose reviews go to a person who
  isn't watching (a scheduled bot, say) can set `"review_window"` (seconds, from
  60 up to `review_window_max_s`, 7 days by default) and `"on_timeout"`:
  `expire` (the default), `accept` (fetch trawlerr's pick; its list is searched
  again first) or `skip` (the track ends as `cancelled`, with the reason). Both
  can be set for the whole request or per track. Each review shows
  `expires_at` and `on_timeout`.

- **Waiting for an uploader**: when the last file left is held in its uploader's
  queue, the track is set aside as `waiting_for_uploader` instead of failing after
  `start_timeout_s`. It's checked every minute until the file arrives (then it's
  registered as usual), fails, or `"queue_wait"` runs out (seconds; 48 hours unless
  the request or `queue_wait_s` says otherwise, at most `queue_wait_max_s`; 0 gives
  up after `start_timeout_s` as before). Waiting doesn't hold up other tracks, and
  survives restarts. `cancel` or `retry` stop the wait. A request is `settled` once
  every track is final, awaiting review or waiting for an uploader
  (`waiting_for_uploader` lists them).

A re-request with the same words finds a file trawlerr fetched earlier even when
the file's own tags word the track differently ("Song (Single Edit)" for "Song
(Single Version)"): trawlerr remembers which request fetched which file.

Answers, `POST /api/v1/requests/{id}/tracks/{n}` with `{"action": ...}`:

| Action | When | What happens |
| --- | --- | --- |
| `accept` | awaiting_review | Fetch the best file, falling back down the list. A list older than 15 minutes is searched again first. |
| `pick` + `"candidate": n` | awaiting_review | Fetch that file. If it fails, fresh choices are shown. |
| `another` | awaiting_review | The top choice is wrong: show the next (never offered again). |
| `retry` + `artist`/`title`/`album` or `mbid` (+ optional `review`) | any finished or waiting state | Start the track over with the new request. |
| `cancel` | awaiting_review | End the track (`cancelled`). |
| `reject` | fetched | It's the wrong recording: removed from the library and deleted, never offered again, and the track runs again (stopping for review if it was reviewed). Works without review mode too. |

A late or misplaced answer gets `409` with the reason; a bad one `400`.

## Library lifecycle: signals, policy and cleanup

trawlerr reads what each user thinks of tracks from Navidrome, as that user (their
own API key): every song with their play count, last play, rating and star, the
songs in their playlists, and which libraries they can see. This runs when the
service starts and then hourly (`[lifecycle] signals_every_s`). With no
`[[users]]` listed, the user `[navidrome].api_key` belongs to is the only one.

**The policy** is data, in the config, so it can be tuned (and one day shown as a
matrix in a settings page). Per user, rules are checked in order; the first whose
conditions all hold gives that user's verdict on a track: `upgrade` (worth the
whole album; implies keep), `keep`, `purge`, `block` (purge, and don't fetch it
again for this user) or `none`. Conditions: `starred`, `rating_min`, `rating_max`,
`unrated`, `plays_min`, `plays_max`, `never_played`, `days_added_min`,
`days_added_max`, `days_since_played_min`, and `in_playlist` (`any`, `active`,
`none`, `no_active`; a playlist is active when something in it was played within
`playlist_active_days`). A user can have their own rules instead of the default
ones.

The verdicts of the users who can see a track are then combined, per verdict
(`[lifecycle] combine`): by default keep and upgrade win if any user says so,
purge needs every one of them (block counts as purge), and blocks are kept per
user, never combined, so one user's dislike doesn't stop another getting a song.
While a user's signals can't be read, nothing is purged.

The default rules, in order: starred or rated 4+: upgrade; rated 1: block; rated
2: purge (no block); played 5+ times: upgrade; in a playlist played lately, or
played at all: keep; never played in 60 days: purge. `trawlerr cleanup --policy` shows what's in effect.

**Libraries**: tracks in `judge_libraries` (the loose library by default) are
judged, and each user's signals are read from those libraries, or from
`read_libraries` if it names others. A playlist's activity comes from its own
entries' last plays, so the main library isn't read per user; its songs are only
skimmed once per round (when the tracker gate is in use), to find an upgraded
album's copy of a loose track. A name matches the
library spelt exactly so, else the only one differing just in capitals ("Loose
tracks" finds "Loose Tracks"); if several differ only in capitals ("music" and
"MUSIC"), spell it exactly: the report flags names that match none or several. Only loose tracks
(trawlerr's own downloads) can ever be removed; other judged libraries are
reported only. Loose tracks not in Navidrome yet are listed as unjudged.

**Duplicates**: copies of one song with the same tags can't be told apart in
Navidrome (unless trawlerr noted one copy's song ID when it fetched it, which
settles both). When none of their songs has any plays, rating, star or playlist
entry, it doesn't matter which file goes, so all but the oldest are proposed for
removal; otherwise they're listed for you to sort out by hand.

**Acting**: nothing is removed until you name tracks from the report by ID, and
only tracks it currently proposes purging; removing takes the track out of the
loose library, deletes the file, rescans Navidrome and is logged.

**Blocks** are per user. A request or library check that names a `user` (reckonerr
sends its user) skips tracks that user has blocked: matched by MusicBrainz ID, or
by title and any one credited artist, as tagged or as the requests that fetched the
file worded it. A blocked track comes back as `blocked` and is never fetched for
them; `/library/check` says `blocked`, so their playlists leave it out even when
another user keeps the file. A block is lifted only by the song that caused it
(the user changes their rating), and outlives a removed file.

## The tracker gate: album upgrades

Loose tracks the policy marks `upgrade` become album requests, one per album
however many tracks or users want it. The album is one the exact recording is on
(per MusicBrainz), preferring the artist's own releases (so an unmarked Various
Artists compilation isn't picked), then studio albums and EPs, then any other
release that isn't live or a compilation, then live albums; a compilation only when
nothing else has that recording. A live or compilation pick is flagged (`LIVE`,
`COMPILATION`) and offered with the artist's studio album the song first appears
on, when MusicBrainz has one: approve `<id>/1` to take that instead. Flagged
requests wait for the admin whatever `hold` says (`hold_flagged`, on by default).

> **Private trackers.** Album requests go to Lidarr and so to your private trackers,
> on the tracker account holder's account. Their rules forbid sharing an account,
> and a flood of downloads can hurt its ratio. That's why every request waits for
> the admin by default; loosen `[gate] hold` and the caps with care.

`[gate] hold`: `all` (every request waits for approval; the default), `others`
(requests the admin's own signals didn't trigger wait) or `none`. Approved requests
go to Lidarr within `per_day` (5) and `per_week` (25) albums, and within a size
budget (an admin can send one waiting album past both with **Send now** on the
Albums page, `trawlerr albums --send-now ID` or `{"action": "send_now"}`; it still
counts toward them): once the albums Lidarr has grabbed in the last 24 hours add up to
`size_per_day_gb` (15), or in 7 days to `size_per_week_gb` (60), nothing more goes
until older ones leave the window (0 turns a budget off). The size is only known
once Lidarr has picked a release, so the budget can be overshot by the album that
reaches it; Lidarr's quality profile sizes limit each album. An artist Lidarr
doesn't have is added unmonitored (no new albums, no search) with only that album
monitored, and refreshed so Lidarr lists its albums; the album is then searched
for. Approved requests are sent, and sent ones followed, every `poll_minutes` (5). A request is followed until the album
is imported, or given up after `search_timeout_days` (14); an album Lidarr already
has complete counts as `owned`. Without `[lidarr]` settings requests are only
collected.

Once the album is in Navidrome, the loose copy is superseded (`loose_after_upgrade`):
`propose` (the default: listed in the cleanup report, removed by ID), `remove`
(automatically) or `keep`. Removing it first moves every user's favourite and rating
to the album copy, and re-points their own playlists to it, in the same place.

```sh
trawlerr albums                        # what's waiting at the gate, and the room left under the caps
trawlerr albums --approve 1a2b3c4d     # (or --reject); --all includes finished ones
trawlerr albums --approve 1a2b3c4d/1   # its alternative (the studio album) instead
```

```sh
trawlerr cleanup             # the report: to purge, worth the album, blocked, unjudged
trawlerr cleanup --sync      # read Navidrome first
trawlerr cleanup --policy    # the rules and settings in effect
trawlerr cleanup --remove 1a2b3c4d5e 6f7a8b9c0d
```

## Web UI

trawlerr serves a web UI on the same port as its API (7979): open
`http://<trawlerr's address>:7979/`. It follows the layout of the *arr apps
(Lidarr, Sonarr): a sidebar of sections, a top bar with **Add New**.

Pages: **Queue** (what trawlerr is working on or waiting for), **History**
(finished tracks, filterable), **Wanted → Review** (tracks held for you: fetch the
best file, pick another, try a different MusicBrainz recording, or cancel),
**Wanted → Albums** (the tracker gate: approve, reject, or approve the studio
alternative to a live or compilation pick; one at a time or ticked in bulk;
approved albums waiting for room under the caps say so), **Library → Loose
Tracks** (every loose track with its signals and lifecycle status, filterable;
**Find on MusicBrainz** attaches the right recording to a track nobody could
identify, writing only its MusicBrainz ID so Navidrome keeps the song, its plays
and playlists, and the album request follows), **Library → Cleanup** (the
lifecycle report: tick tracks to purge, superseded loose copies and duplicates,
and remove them after a confirmation; read Navidrome's signals now),
**Library → Blocks** (per-user blocks, with Unblock), **Settings → General,
Lifecycle, Gate** (the settings in effect, read-only, with the lifecycle rules
as a matrix; keys are only shown as set or not) and **System → Status** (whether
slskd, Navidrome, Lidarr and MusicBrainz answer, the background tasks with
**Run now**, and the version). Album decisions made in the page are recorded
under the signed-in name.

Click a column heading to sort by it, again to reverse it, and a third time for the
page's own order. Track and album columns also sort by artist. Each browser remembers
its own choices. History sorts the tracks loaded so far.

**Settings → Gate** and **Settings → Lifecycle** can be changed in the page (as
in the *arr apps), the lifecycle rules matrix included (add, remove and reorder
rules, add condition columns; users' own rules stay in the file): **Save Changes** stores them in trawlerr's database, over
`trawlerr.toml`, and they take effect at once. Each one changed there shows the
file's value and **Reset to file**. If a later edit of the file makes a stored
change invalid (say, the user named as admin is gone), trawlerr uses the file's
value, says so on the page and in the log, and keeps running. Connections, keys
and users stay in the file. API: `GET /api/v1/settings`, and `POST
/api/v1/settings` with `{"section", "key", "value"}` or `{"section", "key",
"reset": true}` (admins only).

Sign in with a username and password. Set them on the server (the password is
stored hashed in trawlerr's database, never in the config):

```sh
docker exec -it trawlerr trawlerr set-password            # username "admin"
docker exec -it trawlerr trawlerr set-password --username sam
docker exec -it trawlerr trawlerr set-password --clear    # nobody can sign in
```

A new password signs everyone out. Five wrong passwords from one address in
five minutes pause signing in from it for five minutes. Sessions last
`[web] session_days` (30). API keys keep working for bots and scripts.
`[web] local_no_auth = true` skips signing in from private-network addresses
(off by default). Anyone on that network then has full control, including
approving tracker downloads and deleting files, so only use it on a network
nobody else is on. Requests that came through a reverse proxy (with a
`Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host` or `X-Real-IP` header) never
count as local, since the address trawlerr sees is the proxy's. Neither do
requests that asked for trawlerr by a public name: use its IP address, a plain
name, or one ending in `.lan`, `.local`, `.home`, `.home.arpa`, `.internal` or
`.localdomain`. `[web] enabled = false` turns the UI off and leaves the API.

trawlerr speaks plain HTTP. On a private Docker network that's fine; anything
reached from elsewhere should go through a reverse proxy or VPN that provides
TLS. Prefer the `X-Api-Key` header to `?apikey=`: URLs end up in proxy logs
(trawlerr's own log leaves query strings out).

## API (v1)

Every route except `/api/v1/health` needs the `X-Api-Key` header (or `?apikey=`), or a web UI session (whose changes must also send the header `X-Trawlerr-Request: 1`).

There are two keys. `[server] api_key` is the admin key: it can do everything.
`[server] fetch_api_key` (optional) is for bots: it can read anything except the
settings, ask for tracks (`POST /api/v1/requests`) and answer them (`POST
/api/v1/requests/{id}/tracks/{n}`, including rejecting a wrong download).
Approving albums onto the tracker account, removing files, unblocking, attaching
recordings, reading signals and running tasks answer `403` to it. Give bots the
fetch key, so a bot can never get past the tracker gate.

Better still, give each client a **named key** of its own (Settings → Security in
the web UI, or `trawlerr keys --add NAME [--scope fetch|admin] [--user NAME ...]`).
A named key's requests are recorded under its name, whatever the request says; a
fetch-scope one can only answer requests it made; one limited to some users must
name one of them on every request, check and block lookup, and sees only its own
requests (no queue, history, signals or reports); and each can be revoked on its own (`trawlerr keys --revoke ID`). Keys are stored hashed and shown once,
when made. `GET /api/v1/keys`, `POST /api/v1/keys` (`{"name", "scope"?, "users"?}`,
answers with the key) and `POST /api/v1/keys/{id}` (`{"action": "revoke"}`) are for
admins. The two keys in the config keep working beside named keys. Every request
records which key made it, and a fetch key (the config's or a named one) can only
answer requests it made. Rejecting a download deletes its file, so a fetch key gets
`409` for one that someone has starred or rated 4 or 5, or whose Navidrome song isn't
known (then nobody can tell). Only fetch keys can be
limited to users.

Making or revoking keys and changing settings need someone signed in, or an admin
key: never `local_no_auth`, or any device on the network could make a key that
works from elsewhere. When the tracker gate is set looser than its defaults
(approvals off, live and compilation picks not held, no album cap or no size
budget), the Albums and Gate pages say so and trawlerr logs it at startup.

| Method and path | What it does |
| --- | --- |
| `GET /api/v1/health` | `{"status": "ok", "version": ...}` |
| `POST /api/v1/requests` | Body `{"client": "my-bot", "review": false, "review_window"?: 3600, "on_timeout"?: "expire", "queue_wait"?: 172800, "user"?: "name", "tracks": [{"artist", "title", "mbid"?, "isrc"?, "album"?, "length"?, "review"?, "review_window"?, "on_timeout"?, "queue_wait"?}]}` (each track needs an `mbid`, an `isrc`, or an `artist` and `title`; an ISRC, as in streaming-service exports, finds the exact recording). Returns `202 {"id": ...}`. |
| `GET /api/v1/requests/{id}` | Status: `done` (all finished), `settled` (nothing left for trawlerr to do), `needs_review` (track numbers), `progress`; per track `n`, `state` (`queued`, `working`, `awaiting_review`, `in_library`, `fetched`, `not_found`, `failed`, `expired`, `cancelled`), `reason`, `navidrome_id`, `recording` (with `identified` and `version`), `source`, `timings`, and `review` while awaiting review. |
| `POST /api/v1/requests/{id}/tracks/{n}` | A decision for one track (see above). |
| `GET /api/v1/recordings?artist=&title=&album=&limit=` | MusicBrainz recordings that fit, best first, with a third of the list kept for live and other versions; `album` narrows it to that release (the surest way to get the album version among hundreds of reissues). |
| `GET /api/v1/library/check?artist=&title=&album=&length=&isrc=&mbid=&user=` | Which recording is it (`recording`, with `identified_by`: mbid, isrc or name), is it already playable (`in_library`, `navidrome_id`), and has `user` blocked it (`blocked`, `blocked_reason`)? Downloads nothing; for planning. |
| `GET /api/v1/loose?since=<unix time>` | Tracks fetched since then. |
| `GET /api/v1/lifecycle/signals` | Each user's last signals read (`syncs`, with the libraries they see), and every judged track with its Navidrome song. |
| `POST /api/v1/lifecycle/sync` | Read signals from Navidrome now. |
| `GET /api/v1/lifecycle/cleanup` | The report: `purge`, `upgrade` and `blocked` (each track with every user's `verdicts` and the rule behind them, and the combined `decision`), `duplicates` (`kept`, `removable` or `check by hand`), `unjudged`, and counts `kept` and `undecided`. |
| `GET /api/v1/lifecycle/policy` | The rules, combining and libraries in effect, and the condition vocabulary. |
| `GET /api/v1/lifecycle/blocks?user=` | The block list (per user). |
| `POST /api/v1/lifecycle/cleanup` | Body `{"remove": ["<id>", ...]}`: removes those loose tracks, if they're still proposed for purging or are removable duplicates; returns `removed` and `refused`. |
| `GET /api/v1/lifecycle/removed` | What was removed, when, and why. |
| `GET /api/v1/albums?state=` | Album requests (`held`, `approved`, `adding`, `searching`, `imported`, `owned`, `rejected`, `not_found`, `failed`), the `room` left under the caps, and the `admin`. `unsure`: Lidarr's answer to the send never came, so the album counts toward the caps until a later try settles it. |
| `POST /api/v1/albums/{id}` | Body `{"action": "approve" \| "reject", "option"?: 1, "note"?}`; `option` approves that alternative instead (merged into another request for the same album, if there is one). Approving one that's `rejected`, `not_found` or `failed` tries it again. |
| `GET /api/v1/library/loose/tracks` | Every loose track with its lifecycle `status` (kept, upgrade, purge, undecided, unjudged, duplicate) and each user's `signals` (plays, rating, starred). |
| `POST /api/v1/library/loose/tracks/{id}` | Body `{"mbid": "<recording ID>"}`: attach that MusicBrainz recording to the loose track (only its recording ID tag is written). |
| `POST /api/v1/lifecycle/blocks` | Body `{"action": "unblock", "user", "artist", "title"}`: lift one block (a song still rated into a block is blocked again at the next judging). |
| `GET /api/v1/system/settings` | The settings in effect (keys only as true/false), the lifecycle policy and the admin. |
| `GET /api/v1/queue` | Tracks not yet finished, oldest first, each with `job`, `client`, `user` and `updated`. |
| `GET /api/v1/history?before=&limit=` | Finished tracks, newest first (`before` is the last track's `cursor`, for paging; an `updated` time works too). |
| `GET /api/v1/system/status` | `health` (each service: `name`, `state` ok/warn/error/off, `detail`), `tasks` (`name`, `every_s`, `last`, `next`, `enabled`, `running`) and `about`. |
| `POST /api/v1/system/tasks/{signals\|gate\|sweep}` | Run a background task now: `202`, or `409` if it's unknown or already running. |
| `GET /api/v1/ui/badges` | Counts for the sidebar: `queue`, `review`, `albums` (held). |

## Command line

```sh
trawlerr serve                                   # run the service
trawlerr get "Scott Joplin - Maple Leaf Rag"
trawlerr get --file wanted.txt                   # one "Artist - Title" per line
trawlerr get --review "The Example Band - Night Drive"   # choose the file yourself, then keep or reject it
trawlerr cleanup                                 # what the lifecycle policy makes of tracks
trawlerr albums                                  # album upgrades waiting at the tracker gate
trawlerr set-password                            # for the web UI
trawlerr keys --add reckonerr                    # a named key for one client (shown once)
trawlerr check-config
trawlerr report                                  # a summary to paste into a bug report
```

In a container: `docker exec trawlerr trawlerr get "Artist - Title"` (with
`--review`, use `docker exec -it`, since it asks questions).

## Configuration

See [config.example.toml](config.example.toml). The config lives at
`/config/trawlerr.toml` (or `$TRAWLERR_CONFIG`); keep it `chmod 600`.

It's optional: every setting but the lists of rules and users can also come from the
environment, as `TRAWLERR__SECTION__KEY` (two underscores, as in the *arr apps), and then wins
over the file: `TRAWLERR__GATE__PER_DAY=3` is `per_day = 3` under `[gate]`. A list is written
with commas. The keys have shorter names too, such as `TRAWLERR_API_KEY`.

`trawlerr check-config` says what's missing, and tries each connection.

## Something's wrong?

A song that wasn't found says why, in History: nobody online shares it, there are only other
versions or lengths of it, or every uploader refused. Often it's there another day.

For anything else, open an issue with what you did, what happened, and the text from **System >
Status > Bug report** (or `trawlerr report`). It's made for posting in public: it has versions,
counts and kinds of errors, and no songs, people, file names, addresses or keys.

Set the container's time zone (`TZ=Europe/Berlin`, say, under `environment:` in
compose) so the times in trawlerr's log and command-line output are local; the web
UI shows times in the browser's own time zone.

## Development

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

## License

Copyright (C) 2026 DaCull

trawlerr is free software: you can redistribute it and/or modify it under the
terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. It is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.

If you run a modified trawlerr that other people use over a network, the AGPL
asks you to offer them its source (section 13).
