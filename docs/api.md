# API (v1)

Every route except `/api/v1/health` needs the `X-Api-Key` header (or `?apikey=`), or a web UI session (whose changes must also send the header `X-Trawlerr-Request: 1`).

There are two keys. `[server] api_key` is the admin key: it can do everything.
`[server] fetch_api_key` (optional) is for bots: it can ask for tracks
(`POST /api/v1/requests`), follow and answer them (`/api/v1/requests/{id}`, including
rejecting a wrong download), and look things up (`/library/check`, `/recordings`,
`/lifecycle/blocks`). Everything else, such as the queue, the history, the albums and who
plays what, answers `403` to it.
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
