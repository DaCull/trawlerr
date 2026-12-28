"""The HTTP API (v1), and the web UI. Every API route but /health needs the X-Api-Key
header (or ?apikey=), or the web UI's session; the UI's own files are public."""

import json
import logging
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, overrides, status, web
from .jobs import Conflict
from .keys import may_act_for
from .lifecycle import track_id
from .report import build, tried

log = logging.getLogger("trawlerr")


class TooLarge(Exception):
    """A request body past the route's limit (413)."""


class BadRequest(ValueError):
    """A request that can't be read at all (400, connection closed)."""


def _no_constant(name):
    raise BadRequest(f"{name} isn't a number trawlerr can use")


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "trawlerr", ""
        timeout = 30  # seconds a connection may sit without sending: idle ones don't pile up

        def log_message(self, fmt, *args):
            # never the query string: ?apikey= would put a key in the log
            log.debug("%s %s", self.address_string(), re.sub(r"\?\S*", "", fmt % args))

        def _body(self, limit=100_000):
            """The JSON body, always an object; TooLarge (413, connection closed) past
            `limit` bytes, so nothing is left half-read on a kept-alive connection."""
            if self.headers.get("Transfer-Encoding"):  # its length couldn't be told
                raise BadRequest("send the body with a Content-Length")
            given = (self.headers.get("Content-Length") or "0").strip()
            if not (given.isascii() and given.isdigit()):  # -1 would read until the client hangs up
                raise BadRequest("bad Content-Length")
            if int(given) > limit:
                raise TooLarge
            body = json.loads(self.rfile.read(int(given)) or b"{}", parse_constant=_no_constant)
            if not isinstance(body, dict):
                raise BadRequest("the body must be a JSON object")
            return body

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _route(self, method):
            url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(url.query)
            path = url.path.rstrip("/") or "/"
            if method == "GET" and not path.startswith("/api/"):
                return web.serve_static(self, app, path)
            if method == "GET" and path == "/api/v1/health":
                return self._send(200, {"status": "ok", "version": __version__})
            if path in ("/api/v1/me", "/api/v1/login", "/api/v1/logout"):
                return web.auth_route(self, app, method, path, query)
            name, how = web.who(self, app, query)
            if not name:
                return self._send(401, {"error": "missing or wrong API key, or not signed in"})
            rec = getattr(self, "key_rec", None)  # a named key: its name is the client, its users the limit
            # which key makes a request: a fetch key may only answer its own
            owner = f"key:{rec['id']}" if rec else {"fetch": "fetch", "key": "admin"}.get(how, f"user:{name}")

            def owns(job):
                if job.get("owner"):
                    return job["owner"] == owner
                # made before owners were recorded (0.14): a named key by its client name;
                # the config's fetch key keeps answering those (it may have made them)
                return job.get("client") == rec["name"] if rec else True

            if how == "fetch" and not web.fetch_may(method, path):
                return self._send(
                    403, {"error": "the fetch key can't do this: it needs the admin key or a signed-in user"}
                )
            if rec and rec.get("users") and method == "GET" and not web.LIMITED_GETS.fullmatch(path):
                return self._send(403, {"error": f"this key only sees its own requests, for {', '.join(rec['users'])}"})
            if method == "POST" and how in ("session", "local") and self.headers.get(web.CSRF_HEADER) != "1":
                return self._send(403, {"error": f"changes from the web UI need the {web.CSRF_HEADER} header"})
            try:
                if method == "GET" and path == "/api/v1/queue":
                    return self._send(200, {"tracks": app.jobs.active()})
                if method == "GET" and path == "/api/v1/history":
                    before = (query.get("before") or [""])[0] or None
                    limit = max(1, min(500, int((query.get("limit") or ["100"])[0])))
                    return self._send(200, {"tracks": app.jobs.history(limit, before)})
                if method == "GET" and path == "/api/v1/system/status":
                    return self._send(
                        200, {"health": status.health(app), "tasks": status.tasks(app), "about": status.about(app)}
                    )
                if method == "GET" and path == "/api/v1/system/report":
                    return self._send(200, {"text": build(app)})
                if method == "GET" and path == "/api/v1/system/tried":
                    return self._send(200, tried(app))
                m = re.fullmatch(r"/api/v1/system/tasks/([a-z]+)", path)
                if method == "POST" and m:
                    if not status.run_task(app, m.group(1)):
                        return self._send(409, {"error": "no such task, or it's running already"})
                    return self._send(202, {"started": m.group(1)})
                if method == "GET" and path == "/api/v1/ui/badges":
                    return self._send(200, status.badges(app))
                if method == "POST" and path == "/api/v1/requests":
                    body = self._body(1_000_000)
                    if rec:
                        tracks = body.get("tracks") if isinstance(body.get("tracks"), list) else []
                        named = [t["user"] for t in tracks if isinstance(t, dict) and t.get("user") is not None]
                        if not all(may_act_for(rec, u) for u in (body.get("user"), *named)):
                            return self._send(403, {"error": f"this key may only act for {', '.join(rec['users'])}"})
                        body["client"] = rec["name"]
                    job_id = app.jobs.submit(
                        body.get("tracks") or [],
                        body.get("client"),
                        bool(body.get("review")),
                        {k: body[k] for k in ("review_window", "on_timeout", "queue_wait", "user") if k in body},
                        owner=owner,
                    )
                    return self._send(202, {"id": job_id})
                m = re.fullmatch(r"/api/v1/requests/([0-9a-f]+)/tracks/(\d+)", path)
                if method == "POST" and m and how == "fetch":
                    job = app.jobs.get(m.group(1))
                    if job and not owns(job):
                        return self._send(403, {"error": "this key can only answer requests it made"})
                if method == "POST" and m:
                    body = self._body(100_000)
                    if how == "fetch" and body.get("action") == "reject":
                        n = int(m.group(2))
                        song = next((t.get("navidrome_id") for t in (job or {}).get("tracks", []) if t["n"] == n), None)
                        fetched = any(t["n"] == n and t["state"] == "fetched" for t in (job or {}).get("tracks", []))
                        if fetched and not song:  # whether someone likes it can't be told
                            return self._send(
                                409, {"error": "its Navidrome song isn't known: only an admin can reject it"}
                            )
                        fans = app.lifecycle.liked_by(song)
                        if fans:  # rejecting deletes the file: not a bot's call once someone likes it
                            return self._send(409, {"error": f"{', '.join(fans)} starred or rated it: it stays"})
                    try:
                        app.jobs.decide(m.group(1), int(m.group(2)), body)
                    except KeyError:
                        return self._send(404, {"error": "no such track"})
                    except Conflict as e:
                        return self._send(409, {"error": str(e)})
                    return self._send(202, {"id": m.group(1), "track": int(m.group(2)), "action": body.get("action")})
                m = re.fullmatch(r"/api/v1/requests/([0-9a-f]+)", path)
                if method == "GET" and m:
                    job = app.jobs.get(m.group(1))
                    if job and rec and rec.get("users") and not owns(job):
                        return self._send(403, {"error": "this key can only see requests it made"})
                    return self._send(200, job) if job else self._send(404, {"error": "no such request"})
                if method == "GET" and path == "/api/v1/library/check":
                    q = {k: v[0] for k, v in query.items()}
                    if not may_act_for(rec, q.get("user")):
                        return self._send(403, {"error": f"this key may only act for {', '.join(rec['users'])}"})
                    length = float(q["length"]) if q.get("length") else None
                    found = app.check(
                        q.get("artist"),
                        q.get("title"),
                        q.get("mbid"),
                        q.get("isrc"),
                        length,
                        q.get("album"),
                        q.get("user"),
                    )
                    return self._send(200, found)
                if method == "GET" and path == "/api/v1/recordings":
                    q = {k: v[0] for k, v in query.items()}
                    if not (q.get("artist") and q.get("title")):
                        raise ValueError("artist and title are required")
                    limit = max(1, min(25, int(q.get("limit") or 10)))
                    recs = app.recordings(q["artist"], q["title"], limit, q.get("album"))
                    return self._send(200, {"recordings": recs})
                if method == "GET" and path == "/api/v1/lifecycle/signals":
                    return self._send(200, {"syncs": app.lifecycle.last_syncs(), "tracks": app.lifecycle.judged()})
                if method == "POST" and path == "/api/v1/lifecycle/sync":
                    return self._send(200, {"users": app.lifecycle.sync()})
                if method == "GET" and path == "/api/v1/lifecycle/cleanup":
                    return self._send(200, app.lifecycle.decide())
                if method == "GET" and path == "/api/v1/lifecycle/policy":
                    return self._send(200, app.lifecycle.describe())
                if method == "GET" and path == "/api/v1/lifecycle/blocks":
                    user = (query.get("user") or [None])[0]
                    if not may_act_for(rec, user):
                        return self._send(403, {"error": f"this key may only act for {', '.join(rec['users'])}"})
                    return self._send(200, {"blocks": app.lifecycle.blocks(user)})
                if method == "POST" and path == "/api/v1/lifecycle/cleanup":
                    body = self._body(100_000)
                    ids = body.get("remove")
                    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                        raise ValueError('expected {"remove": ["<track id>", ...]} from the cleanup report')
                    return self._send(200, app.lifecycle.remove(ids))
                if method == "GET" and path == "/api/v1/library/loose/tracks":
                    report = app.lifecycle.decide(every=True)
                    tracks = [t for t in report.get("tracks", []) if t.get("path")]
                    if "note" in report:  # no signals yet: the store's list, unjudged
                        tracks = [
                            {**t, "id": track_id(t["path"]), "status": "unjudged", "why": report["note"]}
                            for t in app.library.loose_tracks()
                        ]
                    return self._send(200, {"tracks": tracks, "signals_read": report.get("signals_read")})
                m = re.fullmatch(r"/api/v1/library/loose/tracks/([0-9a-f]+)", path)
                if method == "POST" and m:
                    body = self._body(10_000)
                    try:
                        return self._send(200, app.identify(m.group(1), body.get("mbid")))
                    except KeyError:
                        return self._send(404, {"error": "no such loose track"})
                if method == "POST" and path == "/api/v1/lifecycle/blocks":
                    body = self._body(10_000)
                    if body.get("action") != "unblock" or not all(body.get(k) for k in ("user", "artist", "title")):
                        raise ValueError('expected {"action": "unblock", "user", "artist", "title"}')
                    if not app.lifecycle.unblock(body["user"], body["artist"], body["title"]):
                        return self._send(404, {"error": "no such block"})
                    return self._send(200, {"unblocked": True})
                if path.startswith("/api/v1/keys") and not web.may_manage(how):
                    return self._send(403, {"error": "sign in (or use the admin key) to manage keys"})
                if method == "GET" and path == "/api/v1/keys":
                    cfg_keys = {"admin": bool(app.api_key), "fetch": bool(app.cfg.server.fetch_api_key)}
                    return self._send(200, {"keys": app.keys.list(), "config": cfg_keys})
                if method == "POST" and path == "/api/v1/keys":
                    body = self._body(10_000)
                    made, secret = app.keys.create(body.get("name"), body.get("scope") or "fetch", body.get("users"))
                    return self._send(201, {"key": made, "secret": secret})
                m = re.fullmatch(r"/api/v1/keys/([0-9a-f]+)", path)
                if method == "POST" and m:
                    body = self._body(10_000)
                    if body.get("action") != "revoke":
                        raise ValueError('expected {"action": "revoke"}')
                    if not app.keys.revoke(m.group(1)):
                        return self._send(404, {"error": "no such key, or it's revoked already"})
                    return self._send(200, app.keys.get(m.group(1)))
                if method == "GET" and path == "/api/v1/settings":
                    ov = app.overrides
                    form = overrides.rules_form()
                    return self._send(200, {"settings": ov.view(), "problems": ov.problems, "rules_form": form})
                if method == "POST" and path == "/api/v1/settings":
                    if not web.may_manage(how):
                        return self._send(403, {"error": "sign in (or use the admin key) to change settings"})
                    body = self._body(100_000)
                    section, key = body.get("section"), body.get("key")
                    if not isinstance(section, str) or not isinstance(key, str):
                        raise ValueError('expected {"section", "key", "value"} or {"section", "key", "reset": true}')
                    if body.get("reset"):
                        value = app.overrides.reset(section, key)
                    elif "value" in body:
                        by = name if how in ("session", "local") else "API key"
                        value = app.overrides.set(section, key, body["value"], by)
                    else:
                        raise ValueError('expected "value", or "reset": true')
                    return self._send(200, {"section": section, "key": key, "value": value})
                if method == "GET" and path == "/api/v1/system/settings":
                    return self._send(200, app.settings())
                if method == "GET" and path == "/api/v1/lifecycle/removed":
                    return self._send(200, {"removed": app.lifecycle.removed()})
                if method == "GET" and path == "/api/v1/albums":
                    states = (query.get("state") or [None])[0]
                    reqs = app.gate.requests(tuple(states.split(",")) if states else None)
                    return self._send(
                        200,
                        {
                            "albums": reqs,
                            "room": app.gate.room(),
                            "usage": app.gate.usage(),
                            "admin": app.gate.admin(),
                            "risks": app.gate.risks(),
                        },
                    )
                m = re.fullmatch(r"/api/v1/albums/([0-9a-f]+)", path)
                if method == "POST" and m:
                    body = self._body(100_000)
                    if body.get("action") not in ("approve", "reject", "send_now"):
                        raise ValueError(
                            'expected {"action": "approve" | "reject" | "send_now", "option"?: n, "note"?}'
                        )
                    if body["action"] == "send_now" and not web.is_admin(how):
                        return self._send(403, {"error": "only an admin can send an album past the caps"})
                    option = body.get("option")
                    if option is not None and (not isinstance(option, int) or isinstance(option, bool) or option < 1):
                        raise ValueError("option must be the number of an alternative, from 1")
                    ref = m.group(1) + (f"/{option}" if option else "")
                    by = name if how in ("session", "local") else "API key"  # who, not what the body says
                    out = app.gate.decide([ref], body["action"], by, body.get("note"))
                    if out["refused"]:
                        return self._send(409, {"error": out["refused"][ref]})
                    return self._send(200, app.gate.get(out["done"][0]))
                if method == "GET" and path == "/api/v1/loose":
                    since = float((query.get("since") or ["0"])[0])
                    return self._send(200, {"tracks": app.jobs.fetched_since(since)})
                return self._send(404, {"error": "not found"})
            except TooLarge:
                raise
            except ValueError as e:  # a bad body too
                return self._send(400, {"error": str(e)})

        def _handle(self, method):
            try:
                self._route(method)
            except TooLarge:
                self.close_connection = True  # the rest of the body is still unread
                self._send(413, {"error": "request too large"})
            except ValueError as e:  # outside the routes: a bad address, or signing in
                self.close_connection = True
                self._send(400, {"error": str(e)})
            except (ConnectionError, TimeoutError):  # the client left, or never finished asking
                self.close_connection = True
            except Exception as e:
                log.exception("request failed")
                self.close_connection = True
                # the details are for the log: they can name paths and addresses inside
                self._send(500, {"error": f"trawlerr hit an unexpected {type(e).__name__}: see its log"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


def serve(app, host, port):
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    log.info("trawlerr %s listening on %s:%s", __version__, host, port)
    if web.open_to_local(app.cfg):
        log.warning("%s", web.OPEN_TO_LOCAL)
    return httpd
