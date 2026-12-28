<picture>
  <source media="(prefers-color-scheme: dark)" srcset="src/trawlerr/web/logo.svg">
  <img src="assets/logo-light.svg" alt="trawlerr's logo: a record in a fishing net" width="120">
</picture>

# trawlerr

Gets single songs from Soulseek for your playlists, then lets your listening decide: the ones you
love earn their whole album, the ones you never play are cleaned up.

1. **A song is wanted.** A playlist bot asks for it (or you do), by name or MusicBrainz ID.
2. **trawlerr finds it**: which recording it is, whether you have it, and otherwise the best file on
   Soulseek, through [slskd](https://github.com/slskd/slskd). It lands in a library of its own in
   Navidrome, apart from your music.
3. **You listen**, in any app. Plays, ratings, stars and playlists are read from Navidrome, for each
   person who uses it.
4. **The song is judged**, by rules you can change. Loved songs become a request for the album, which
   waits for your approval and then goes to Lidarr. Songs nobody plays are proposed for removal.

**It leaves your own music alone.** trawlerr never changes, moves or deletes a file in your main
library. What it fetches goes into a separate library, and that's the only place it can remove
songs from. By default even that waits for you to say so.

**You control what comes from your trackers.** Single songs only ever come from Soulseek. A tracker
comes into it for whole albums, by way of Lidarr, and you decide how many albums and how much data
that may be, with defaults of 5 albums and 15 GB a day, and 25 albums and 60 GB a week. Each album
also waits for your approval unless you turn that off, and the bots that ask for songs can't approve
anything. trawlerr doesn't know your ratio or your trackers' rules, so set the limits to suit them.

trawlerr decides *how* to get a song, never *what* to get. That's up to whatever asks it, such as
[reckonerr](https://github.com/DaCull/reckonerr), which makes playlists and radios.

Status: v0.22, personal use. Navidrome is the only media server it works with. Lidarr is optional.

**Keep trawlerr on a private network.** It speaks plain HTTP, and its admin key and sign-in can
delete files and send albums to a tracker account (see [SECURITY.md](SECURITY.md)).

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

[ARCHITECTURE.md](ARCHITECTURE.md) is the place to start reading.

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

## Using it

- **The web page**, on port 7979, is laid out like the *arr apps: the queue and history, songs and
  albums waiting for an answer, every fetched song with what became of it, and the settings.
- **The command line**: `trawlerr get "Artist - Title"`, `trawlerr cleanup`, `trawlerr albums`. In a
  container, put `docker compose exec trawlerr` in front.
- **The API**, for bots: [docs/api.md](docs/api.md).

What it does by default, and can be told to do otherwise:

| | |
| --- | --- |
| Starred, rated 4 or 5, or played 5 times | the album is requested, and the song kept |
| Played at all, or in a playlist you play | kept |
| Rated 1 or 2, or never played in 60 days | proposed for removal; a 1 is never fetched for you again |

If several people listen, one who likes a song is enough to keep it.

## Documentation

- [docs/guide.md](docs/guide.md): how a file is chosen, where songs go, reviews, the rules, the
  album requests, the web page, the settings
- [docs/api.md](docs/api.md): keys, and every request
- [ARCHITECTURE.md](ARCHITECTURE.md): how it's built, for reading or changing the code
- [config.example.toml](config.example.toml): every setting
- [CHANGELOG.md](CHANGELOG.md): what changed

## Something's wrong?

A song that wasn't found says why, in History: nobody online shares it, there are only other
versions or lengths of it, or every uploader refused. Often it's there another day.

For anything else, open an issue with what you did, what happened, and the text from **System >
Status > Bug report** (or `trawlerr report`). It's made for posting in public: it has versions,
counts and kinds of errors, and no songs, people, file names, addresses or keys.

## Similar projects

I started trawlerr, and then reckonerr, because none of the other projects in this space did quite
what I was looking for. One of them may well suit you better:
[Aurral](https://github.com/lklynet/aurral),
[DroppedNeedle](https://github.com/HabiRabbu/DroppedNeedle),
[Explo](https://github.com/LumePart/Explo), [Octo](https://github.com/winters27/octo),
[Soulbeet](https://github.com/terry90/soulbeet) and
[SoulSync](https://github.com/Nezreka/SoulSync). They find or fetch music for a self-hosted server
too, and most do more in one app than trawlerr does. trawlerr is a part for a setup you already
have: something else picks the songs, any app plays them, and it takes care of what's in between.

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
