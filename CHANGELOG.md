# What's new in trawlerr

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
