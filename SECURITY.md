# Security

## Reporting a problem

Please report security problems privately, through GitHub's **Report a
vulnerability** button on this repository's Security tab, not in a public issue.
Say what you found, how to reproduce it, and what it lets someone do. You'll get
an answer within a week; fixes go into the next release, with credit if you like.

## Supported versions

Only the latest release is supported. trawlerr is a personal project in early
releases (0.x): there are no backported fixes.

## What trawlerr is built to protect

- **The admin key and the web UI** control everything, including approving album
  downloads onto the tracker account and deleting files in the loose library. Give
  bots the fetch key (`[server] fetch_api_key`), which can only read, ask for
  tracks and answer their reviews.
- **The web UI** uses a password stored hashed (PBKDF2) in trawlerr's database,
  HttpOnly SameSite=Strict session cookies, a header check on every change, and a
  strict Content-Security-Policy. `[web] local_no_auth` is off by default and never
  applies to requests that came through a reverse proxy.
- **Files**: trawlerr only deletes files it registered in the loose library, and
  only paths inside slskd's downloads folder.
- **Transport**: trawlerr speaks plain HTTP. Keep it on a private network, and put
  a reverse proxy or VPN that provides TLS in front of anything reached from
  elsewhere.

Out of scope: problems that need the admin key or a signed-in session (those are
full control by design), and problems in slskd, Navidrome, Lidarr or musefs
themselves (report those to their projects).
