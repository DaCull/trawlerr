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
  bots the fetch key (`[server] fetch_api_key`), which can only ask for
  tracks, answer their reviews and look songs up. Rejecting a wrong download deletes that file, so a
  bot can't once someone has starred it or rated it 4 or 5. A key limited to some
  users sees only its own requests, and can't act for anyone else.
- **The web UI** uses a password stored hashed (PBKDF2) in trawlerr's database,
  HttpOnly SameSite=Strict session cookies, a header check on every change, and a
  strict Content-Security-Policy. `[web] local_no_auth` is off by default, and never
  applies to requests that came through a reverse proxy or that asked for this machine
  by a public name (so a website can't pose as local). Behind Docker's port
  publishing some outside connections can still look local: leave it off if the port
  can be reached from anywhere you don't trust.
- **Files**: trawlerr only deletes files that are both registered in the loose library
  and inside slskd's downloads folder
  (musefs), or carrying trawlerr's mark and inside `loose_dir` (folder).
- **Keys**: they're left out of errors, logs and the API, and never follow a redirect
  to another server.
- **Known and accepted**: Navidrome's API takes its key in the address, so Navidrome's
  own access log may hold it. `/api/v1/health` tells anyone who can reach the port
  trawlerr's version, and the sign-in page whether a password is set.
- **Transport**: trawlerr speaks plain HTTP. Keep it on a private network, and put
  a reverse proxy or VPN that provides TLS in front of anything reached from
  elsewhere.

Out of scope: problems that need the admin key or a signed-in session (those are
full control by design), and problems in slskd, Navidrome, Lidarr or musefs
themselves (report those to their projects).
