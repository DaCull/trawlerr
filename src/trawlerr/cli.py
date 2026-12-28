"""Command line: `trawlerr serve`, `trawlerr get`, `trawlerr cleanup`, `trawlerr check-config`."""

import argparse
import builtins
import json
import logging
import signal
import sys
import threading
import time

from . import __version__, config, web

# control characters (but tab and new line): file and user names come from strangers on
# Soulseek, and escape codes in one could rewrite what the terminal shows
CONTROL = {c: None for c in (*range(32), *range(127, 160)) if c not in (9, 10)}


def print(*args, **kw):
    builtins.print(*(a.translate(CONTROL) if isinstance(a, str) else a for a in args), **kw)


class CleanFormatter(logging.Formatter):
    def format(self, record):
        return super().format(record).translate(CONTROL)


def parse_track(text):
    """'Artist - Title' -> {"artist", "title"}; a bare MusicBrainz ID -> {"mbid"}."""
    from .musicbrainz import UUID

    text = text.strip()
    m = UUID.search(text)
    if m and len(text) <= 80 and " - " not in text:
        return {"mbid": m.group(0).lower()}
    if " - " not in text:
        raise ValueError(f"expected 'Artist - Title', got {text!r}")
    artist, title = text.split(" - ", 1)
    return {"artist": artist.strip(), "title": title.strip()}


def cmd_serve(cfg, _args):
    from .api import serve
    from .app import App
    from .report import RecentLog

    missing = config.problems(cfg)
    if missing:
        sys.exit("trawlerr: fix the config first:\n  " + "\n  ".join(missing))
    recent = RecentLog()
    logging.getLogger().addHandler(recent)
    app = App(cfg)
    app.recent_log = recent
    resumed = app.jobs.resume()
    app.jobs.start_sweeper()
    app.lifecycle.start()
    app.gate.start()
    if resumed:
        logging.getLogger("trawlerr").info("resumed %d unfinished tracks", resumed)
    httpd = serve(app, cfg.server.host, cfg.server.port)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        while not stop.is_set():
            stop.wait(1)
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    app.lifecycle.stop()
    app.gate.stop()
    app.jobs.shutdown()


def mmss(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}" if seconds else "?:??"


def track_name(t):
    req = t["request"]
    return f"{req.get('artist', '')} - {req.get('title', '')}".strip(" -") or req.get("mbid")


def status_line(t):
    line = t["state"] + (f" ({t['progress']})" if t.get("progress") else "")
    if t.get("reason"):
        line += f": {t['reason']}"
    if t.get("source"):
        line += f" [{t['source'].get('format')} from {t['source'].get('user')}]"
    if t.get("navidrome_id"):
        line += f" navidrome:{t['navidrome_id']}"
    if t.get("timings"):
        tm = dict(t["timings"])
        total = tm.pop("total", None)
        line += f" ({total}s: " + ", ".join(f"{k} {v}s" for k, v in tm.items()) + ")"
    return line


def show_review(t):
    r, rec = t["review"], t.get("recording") or {}
    until = time.strftime("%H:%M", time.localtime(r["expires_at"]))
    print(f"\n  {track_name(t)}: waiting for you (until {until})" + (f" - {r['note']}" if r.get("note") else ""))
    ident = "identified" if rec.get("identified") else "NOT on MusicBrainz, using your wording"
    album = f" [{rec['album']}]" if rec.get("album") else ""
    print(f"    {ident}: {rec.get('artist')} - {rec.get('title')}{album} {mmss(rec.get('length'))}")
    alts = [a for a in r["alternatives"] if not a.get("chosen")]
    if alts:
        print("    other recordings on MusicBrainz:")
        for i, a in enumerate(alts):
            note = f" ({a['disambiguation']})" if a.get("disambiguation") else ""
            alb = f" [{a['album']}]" if a.get("album") else ""
            print(f"      m{i}) {a['title']}{note}{alb} {mmss(a.get('length'))}")
    print("    files:")
    for c in r["candidates"]:
        ok = {True: "length ok", False: "LENGTH DIFFERS", None: "length ?"}[c["length_matches"]]
        slot = "free slot" if c["free_slot"] else f"queue {c['queue']}"
        print(f"      {c['candidate']}) {c['format']:<7} {mmss(c['length'])} {ok:<14} {slot:<10} {c['user']}")
        print(f"         {c['file']}")
    return alts


def ask_review(t, alts):
    """One answer from the keyboard, as an API decision body (None: leave it waiting)."""
    n = len(t["review"]["candidates"])
    while True:
        a = input("    [Enter] accept, 0-9 pick a file, n next, m0.. that recording, r new wording, c cancel, s skip: ")
        a = a.strip().lower()
        if a == "":
            return {"action": "accept"}
        if a.isdigit() and int(a) < n:
            return {"action": "pick", "candidate": int(a)}
        if a == "n":
            return {"action": "another"}
        if a.startswith("m") and a[1:].isdigit() and int(a[1:]) < len(alts):
            return {"action": "retry", "mbid": alts[int(a[1:])]["mbid"]}
        if a == "r":
            try:
                new = parse_track(input("    new 'Artist - Title' (or a MusicBrainz ID): "))
            except ValueError as e:
                print(f"    {e}")
                continue
            return {"action": "retry", **new}
        if a == "c":
            return {"action": "cancel"}
        if a == "s":
            return None


def cmd_get(cfg, args):
    from .util import HttpError, http_json

    tracks = [parse_track(t) for t in args.tracks]
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            tracks += [parse_track(line) for line in f if line.strip() and not line.startswith("#")]
    if not tracks:
        sys.exit("nothing to fetch")
    if args.review and not sys.stdin.isatty():
        sys.exit(
            "--review asks you questions: run it in a terminal (docker exec -it trawlerr trawlerr get --review ...)"
        )
    base = args.url or f"http://127.0.0.1:{cfg.server.port}"
    headers = {"X-Api-Key": args.api_key or cfg.server.api_key}
    body = {"tracks": tracks, "client": "cli", "review": args.review}
    job = http_json("POST", f"{base}/api/v1/requests", headers=headers, body=body)
    print(f"request {job['id']}: {len(tracks)} track(s)")
    shown, skipped, asked_keep = {}, set(), set()
    while True:
        acted = False
        status = http_json("GET", f"{base}/api/v1/requests/{job['id']}", headers=headers)
        for t in status["tracks"]:
            i, line = t["n"], status_line(t)
            if shown.get(i) != line:
                print(f"  {track_name(t)}: {line}", flush=True)
                shown[i] = line
        for t in status["tracks"]:
            i, decision = t["n"], None
            if t["state"] == "awaiting_review" and i not in skipped:
                decision = ask_review(t, show_review(t))
                if decision is None:
                    skipped.add(i)
            elif args.review and t["state"] == "fetched" and (i, t.get("navidrome_id")) not in asked_keep:
                asked_keep.add((i, t.get("navidrome_id")))
                if input(f"    keep {track_name(t)}? Have a listen first. [Y/n] ").strip().lower() == "n":
                    decision = {"action": "reject"}
            if decision:
                try:
                    http_json("POST", f"{base}/api/v1/requests/{job['id']}/tracks/{i}", headers=headers, body=decision)
                    shown.pop(i, None)
                    acted = True
                except HttpError as e:
                    print(f"    not done: {e.body}")
        waiting = {t["n"] for t in status["tracks"] if t["state"] == "awaiting_review"}
        if not acted and (status["done"] or (status["settled"] and waiting <= skipped)):
            break
        time.sleep(3)
    if skipped & waiting:
        print(f"left waiting for review (answer via the API before it expires): request {job['id']}")
    if args.json:
        print(json.dumps(status, indent=2))


def _verdicts(t):
    return "; ".join(f"{u}: {v['rule'] or v['verdict']}" for u, v in t["verdicts"].items()) or "no users"


def _service(cfg, args):
    """The service's URL and headers, once it answers (it may have just started)."""
    from .util import http_json

    base = args.url or f"http://127.0.0.1:{cfg.server.port}"
    for attempt in range(15):
        try:
            http_json("GET", f"{base}/api/v1/health", retries=0)
            break
        except OSError:
            if attempt == 14:
                sys.exit(f"trawlerr isn't answering at {base} (just started? see: docker logs trawlerr)")
            time.sleep(1)
    return base, {"X-Api-Key": args.api_key or cfg.server.api_key}


def cmd_cleanup(cfg, args):
    from .util import http_json

    base, headers = _service(cfg, args)
    if args.policy:
        print(json.dumps(http_json("GET", f"{base}/api/v1/lifecycle/policy", headers=headers), indent=2))
        return 0
    if args.sync:
        users = http_json("POST", f"{base}/api/v1/lifecycle/sync", headers=headers)["users"]
        for name, u in users.items():
            if "error" in u:
                print(f"{name}: reading Navidrome failed: {u['error']}")
            else:
                print(
                    f"{name}: {u['songs']} songs, {u['with_signals']} played/rated/starred, {u['playlists']} playlists"
                )
    if args.remove:
        out = http_json("POST", f"{base}/api/v1/lifecycle/cleanup", headers=headers, body={"remove": args.remove})
        for t in out["removed"]:
            print(f"removed {t['id']}  {t['artist']} - {t['title']}  ({t['reason']})")
        for i, why in out["refused"].items():
            print(f"not removed {i}: {why}")
        if args.json:
            print(json.dumps(out, indent=2))
        return 1 if out["refused"] else 0
    report = http_json("GET", f"{base}/api/v1/lifecycle/cleanup", headers=headers)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    if report.get("note"):
        print(report["note"] + " (trawlerr cleanup --sync reads them now)")
        return 0
    read = time.strftime("%Y-%m-%d %H:%M", time.localtime(report["signals_read"]))
    print(f"signals read {read}; {report['kept']} kept, {report['undecided']} with no verdict")
    if report.get("missing_libraries"):
        print(f"no Navidrome library called {', '.join(report['missing_libraries'])} (check [lifecycle] in the config)")
    if report.get("ambiguous_libraries"):
        names = ", ".join(report["ambiguous_libraries"])
        print(f"several libraries differ from {names} only in capitals: spell it exactly in [lifecycle]")
    if report.get("waiting_for"):
        print(f"reading signals failed for {', '.join(report['waiting_for'])}: nothing is proposed for purging")
    print("to purge (nothing is removed until you say):")
    for t in report["purge"]:
        print(f"  {t['id']}  {t['artist']} - {t['title']}: {_verdicts(t)}")
    if not report["purge"]:
        print("  (none)")
    if report["upgrade"]:
        print("worth the whole album (see: trawlerr albums):")
        for t in report["upgrade"]:
            album = t.get("album") or {}
            if album.get("id"):
                note = f"  -> {album['title']} [{album['state']}, {album['id']}]"
            else:
                note = f"  (no album: {album['why']})" if album.get("why") else ""
            print(f"  {t['artist']} - {t['title']}: {_verdicts(t)}{note}")
    if report.get("superseded"):
        print("loose copies superseded by an album upgrade (playlists move to the album copy):")
        for t in report["superseded"]:
            print(f"  {t['id']}  {t['artist']} - {t['title']}: now on {t['album']}")
    if report["blocked"]:
        print("blocked (per user: never fetched again for them):")
        for t in report["blocked"]:
            print(f"  {t['artist']} - {t['title']}: for {', '.join(t['decision']['blocked_for'])}")
    extra = [t for t in report.get("duplicates", []) if t["duplicate"] != "kept"]
    if extra:
        print("duplicate copies (the oldest file of each stays):")
        for t in extra:
            mark = f"{t['id']}  " if t["duplicate"] == "removable" else "  (check by hand) "
            print(f"  {mark}{t['artist']} - {t['title']}: {t['why']}")
    if report["unjudged"]:
        print(f"{len(report['unjudged'])} tracks couldn't be judged:")
        for t in report["unjudged"][:20]:
            print(f"  {t['artist']} - {t['title']}: {t['why']}")
    if report["purge"] or report.get("superseded") or any(t["duplicate"] == "removable" for t in extra):
        print("remove some with: trawlerr cleanup --remove <id> [<id> ...]")
    return 0


def cmd_albums(cfg, args):
    from .util import HttpError, http_json

    base, headers = _service(cfg, args)
    code = 0
    plans = (
        ("approve", "approved", args.approve or []),
        ("reject", "rejected", args.reject or []),
        ("send_now", "sent past the caps", getattr(args, "send_now", None) or []),
    )
    for action, done, ids in plans:
        for ref in ids:
            rid, _, option = ref.partition("/")
            body = {"action": action, **({"option": int(option)} if option.isdigit() else {})}
            try:
                r = http_json("POST", f"{base}/api/v1/albums/{rid}", headers=headers, body=body)
                print(f"{done} {ref}: {r['artist']} - {r['title']} ({r['state']})")
            except HttpError as e:
                print(f"not {done} {ref}: {e.body}")
                code = 1
    out = http_json("GET", f"{base}/api/v1/albums", headers=headers)
    if args.json:
        print(json.dumps(out, indent=2))
        return code
    room = "no cap" if out["room"] is None else f"room for {out['room']} more now"
    print(f"album upgrades (admin: {out['admin'] or '?'}; {room}):")
    shown = [r for r in out["albums"] if args.all or r["state"] in ("held", "approved", "adding", "searching")]
    for r in shown:
        who = ", ".join(r["requested_by"]) or "?"
        tracks = "; ".join(t["title"] for t in r["tracks"])
        flag = f" {r['flag'].upper()}" if r.get("flag") else ""
        line = (
            f"  {r['id']}  {r['state']:<9} {r['artist']} - {r['title']} [{r['type'] or '?'}]{flag} for {who} ({tracks})"
        )
        print(line + (f": {r['note']}" if r.get("note") else ""))
        for n, o in enumerate(r.get("options") or [], 1):
            print(f"      or /{n}: {o['artist']} - {o['title']} [{o['type']}], {o['why']}")
    if not shown:
        print("  (none open; --all shows finished ones)")
    if any(r["state"] == "held" for r in shown):
        print("approve with: trawlerr albums --approve <id> [<id> ...]   (<id>/1 for an alternative; or --reject)")
    return code


def cmd_set_password(cfg, args):
    """Set (or clear) the web UI's password, here in trawlerr's database."""
    import getpass

    from .auth import Auth

    auth = Auth(cfg.server.database, cfg.web.session_days)
    if args.clear:
        auth.clear_password()
        print("password cleared: the web UI can't be signed in to until one is set")
        return 0
    if not sys.stdin.isatty():
        sys.exit(
            "set-password asks for the password: run it in a terminal (docker exec -it trawlerr trawlerr set-password)"
        )
    username = args.username or input(f"username [{auth.username()}]: ").strip() or auth.username()
    first = getpass.getpass("new password: ")
    if first != getpass.getpass("again: "):
        sys.exit("the passwords don't match; nothing changed")
    try:
        auth.set_password(username, first)
    except ValueError as e:
        sys.exit(f"not set: {e}")
    print(f"password set for {username}; anyone signed in is signed out")
    return 0


def cmd_keys(cfg, args):
    """Named API keys, one per client, here in trawlerr's database."""
    from .keys import Keys

    keys = Keys(cfg.server.database)
    if args.add:
        made, secret = keys.create(args.add, args.scope, args.user or None)
        print(
            f"key {made['id']} for {made['name']} ({made['scope']}"
            + (f", for {', '.join(args.user)}" if args.user else "")
            + "):"
        )
        print(f"  {secret}")
        print("shown this once: put it in the client's config (and your password manager) now")
        return 0
    if args.revoke:
        if not keys.revoke(args.revoke):
            sys.exit(f"no live key {args.revoke}")
        print(f"key {args.revoke} revoked")
        return 0
    rows = keys.list()
    if not rows:
        print("no named keys (the config's api_key and fetch_api_key still work)")
    for k in rows:
        used = time.strftime("%Y-%m-%d %H:%M", time.localtime(k["last_used"])) if k["last_used"] else "never"
        state = "revoked" if k["revoked"] else f"last used {used}"
        users = f" for {', '.join(k['users'])}" if k["users"] else ""
        print(f"  {k['id']}  {k['name']}  {k['scope']}{users}  ({state})")
    return 0


def cmd_report(cfg, args):
    """The running service's report, to paste into a bug report."""
    from .util import http_json

    base, headers = _service(cfg, args)
    print(http_json("GET", f"{base}/api/v1/system/report", headers=headers)["text"], end="")
    print(
        "Nothing in this names a song, a person, a file or an address. Have a look before you post it.", file=sys.stderr
    )


def cmd_check_config(cfg, _args):
    missing = config.problems(cfg)
    for m in missing:
        print("missing:", m)
    if missing:
        print("config incomplete")
        return 1
    if web.open_to_local(cfg):
        print("warning:", web.OPEN_TO_LOCAL)
    failed = 0
    for name, check in connections(cfg):
        try:
            print(f"{name}: {check()}")
        except Exception as e:  # noqa: BLE001 - said, and the others are still checked
            print(f"{name}: failed ({e})")
            failed += 1
    print("config OK" if not failed else "config has problems")
    return 1 if failed else 0


def connections(cfg):
    """(what, how to check it) for each service in the config."""
    from .lidarr import Lidarr
    from .lifecycle import resolve
    from .navidrome import Navidrome
    from .slskd import Slskd

    def slskd():
        state = (Slskd(cfg.slskd)._call("GET", "/application", timeout=10) or {}).get("server") or {}
        if state.get("isLoggedIn") or "LoggedIn" in str(state.get("state", "")):
            return "the key works, logged in to Soulseek"
        return "the key works; warning: not logged in to Soulseek (are the name and password right? see slskd's log)"

    def navidrome(api_key):
        server = Navidrome(cfg.navidrome).as_user(api_key)
        who, names = server.username(), [x["name"] for x in server.libraries()]
        wanted = cfg.lifecycle.loose_library
        if resolve(wanted, names) is None:
            raise RuntimeError(
                f"the key works, but {who} sees no library called {wanted!r}, only {', '.join(names) or 'none'}: "
                "add it in Navidrome (Settings > Libraries), and let them see it"
            )
        return f"the key works (user {who}), and they see the library {wanted!r}"

    out = [("slskd", slskd), ("navidrome", lambda: navidrome(cfg.navidrome.api_key))]
    out += [(f"navidrome, {u.name}", lambda key=u.navidrome_api_key: navidrome(key)) for u in cfg.users]
    if cfg.lidarr.url:
        out.append(("lidarr", lambda: f"Lidarr {(Lidarr(cfg.lidarr)._get('/system/status') or {}).get('version', '')}"))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trawlerr", description="Fetch individual tracks from Soulseek.")
    ap.add_argument("--config", help=f"config file (default {config.DEFAULT_PATH} or $TRAWLERR_CONFIG)")
    ap.add_argument("--version", action="version", version=f"trawlerr {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the service")
    g = sub.add_parser("get", help="fetch tracks: 'Artist - Title' or a MusicBrainz recording ID")
    g.add_argument("tracks", nargs="*")
    g.add_argument("--file", help="a text file with one 'Artist - Title' per line")
    g.add_argument("--url", help="service URL (default: this machine, configured port)")
    g.add_argument("--api-key", help="API key (default: from the config)")
    g.add_argument("--json", action="store_true", help="print the final status as JSON")
    g.add_argument("--review", action="store_true", help="choose the file yourself before it downloads")
    c = sub.add_parser("cleanup", help="what the lifecycle policy makes of tracks; removes only what you name")
    c.add_argument("--sync", action="store_true", help="read stars, ratings, plays and playlists from Navidrome first")
    c.add_argument("--remove", nargs="+", metavar="ID", help="remove these proposed tracks (IDs from the report)")
    c.add_argument("--policy", action="store_true", help="show the rules and settings in effect")
    c.add_argument("--url", help="service URL (default: this machine, configured port)")
    c.add_argument("--api-key", help="API key (default: from the config)")
    c.add_argument("--json", action="store_true")
    a = sub.add_parser("albums", help="album upgrades waiting at the tracker gate")
    a.add_argument(
        "--approve", nargs="+", metavar="ID", help="let these go to Lidarr (within the caps); ID/1: its alternative"
    )
    a.add_argument("--reject", nargs="+", metavar="ID")
    a.add_argument("--send-now", nargs="+", metavar="ID", help="send approved albums to Lidarr now, past the caps")
    a.add_argument("--all", action="store_true", help="include finished and rejected ones")
    a.add_argument("--url", help="service URL (default: this machine, configured port)")
    a.add_argument("--api-key", help="API key (default: from the config)")
    a.add_argument("--json", action="store_true")
    p = sub.add_parser("set-password", help="set the web UI's username and password (asks for them)")
    p.add_argument("--username", help="the name to sign in with (default: as before, or admin)")
    p.add_argument("--clear", action="store_true", help="remove the password (no one can sign in)")
    p = sub.add_parser("keys", help="list, add or revoke named API keys (one per client)")
    p.add_argument("--add", metavar="NAME", help="make a key for this client (shown once)")
    p.add_argument("--scope", choices=("fetch", "admin"), default="fetch", help="what it may do (default: fetch)")
    p.add_argument("--user", action="append", help="limit it to this user (repeat for several)")
    p.add_argument("--revoke", metavar="ID", help="revoke the key with this ID")
    r = sub.add_parser("report", help="a summary to paste into a bug report, with nothing private in it")
    r.add_argument("--url", help="service URL (default: this machine, configured port)")
    r.add_argument("--api-key", help="API key (default: from the config)")
    sub.add_parser("check-config", help="report missing settings, and try the connections")
    args = ap.parse_args(argv)
    handler = logging.StreamHandler()
    handler.setFormatter(CleanFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        cfg = config.load(args.config)
    except ValueError as e:  # a setting that's wrong, or a file that isn't TOML
        sys.exit(f"trawlerr: {e}")
    commands = {
        "serve": cmd_serve,
        "get": cmd_get,
        "cleanup": cmd_cleanup,
        "albums": cmd_albums,
        "set-password": cmd_set_password,
        "keys": cmd_keys,
        "report": cmd_report,
        "check-config": cmd_check_config,
    }
    return commands[args.cmd](cfg, args) or 0


if __name__ == "__main__":
    sys.exit(main())
