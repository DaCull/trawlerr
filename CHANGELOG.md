# What's new in trawlerr

## 0.22.0 (2026-12-28)

- The bots' fetch key no longer reads the queue, the history, the albums, file paths or what
  people play: only its requests and what it needs to make them. reckonerr needs nothing more. A
  bot that reads those needs an admin key.
- A file is only ever deleted if it's certain that it's in the downloads folder. (Nothing was
  deleted elsewhere before; now it can't happen by a mistake in the settings either.)
- `[web] local_no_auth` gets a warning: in the log, in `check-config` and on the Status page.
- Behind a reverse proxy with TLS, the sign-in cookie is only sent over TLS. Answers aren't kept
  by caches in between.
- The Status page is lighter on a big library, and on a service that doesn't answer.

## 0.21.0 (2026-12-26)

- Silent files aren't taken for songs: some people share them under real names, with the right
  length. Files too small to hold music are passed over, and every download's own length and
  size are checked before it's kept.
- When slskd loses its Soulseek login, tracks wait for it (6 hours at most,
  `[acquire] offline_wait_s`) instead of failing.
- Searches start 7 seconds apart instead of 5, so the Soulseek server is less likely to turn
  you away. If your config file has `search_interval_s = 5.0`, take it out to get this.

## 0.20.0 (2026-12-26)

- A song that wasn't found says why: nobody shares it right now, the files found are other
  versions, lengths or formats of it, or how each uploader's download ended.
- A bug report to paste into an issue (System > Status, or `trawlerr report`), with nothing
  private in it.
- System > Status counts the songs tried, and the albums that then came whole.

## 0.19.0 (2026-12-26)

The first numbered release, with ready-made images (`ghcr.io/dacull/trawlerr`, x86-64 and ARM)
and one compose file that starts Navidrome, slskd, trawlerr and reckonerr.

- Settings can come from the environment (`TRAWLERR__SECTION__KEY`), so the config file is
  optional.
- `trawlerr check-config` tries the connections to slskd, Navidrome and Lidarr, and says if the
  library for fetched songs isn't in Navidrome.
- Fixed: with the folder library (new in 0.18.0) trawlerr didn't start, and said slskd's key was
  missing.
- Fixed: the gate's size budgets can be fractions, such as `size_per_day_gb = 7.5`.

Earlier versions weren't released; the commits tell their story.
