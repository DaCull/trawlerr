"""The HTTP API (v1). Every route but /health needs the X-Api-Key header (or ?apikey=)."""

import hmac
import json
import logging
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .jobs import Conflict

log = logging.getLogger("trawlerr")


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"trawlerr/{__version__}"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self, query):
            given = self.headers.get("X-Api-Key") or (query.get("apikey") or [""])[0]
            return bool(app.api_key) and hmac.compare_digest(given.encode(), app.api_key.encode())

        def _route(self, method):
            url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(url.query)
            path = url.path.rstrip("/")
            if method == "GET" and path == "/api/v1/health":
                return self._send(200, {"status": "ok", "version": __version__})
            if not self._authorised(query):
                return self._send(401, {"error": "missing or wrong API key"})
            try:
                if method == "POST" and path == "/api/v1/requests":
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 1_000_000:
                        return self._send(413, {"error": "request too large"})
                    body = json.loads(self.rfile.read(length) or b"{}")
                    job_id = app.jobs.submit(
                        body.get("tracks") or [],
                        body.get("client"),
                        bool(body.get("review")),
                        {k: body[k] for k in ("review_window", "on_timeout", "queue_wait", "user") if k in body},
                    )
                    return self._send(202, {"id": job_id})
                m = re.fullmatch(r"/api/v1/requests/([0-9a-f]+)/tracks/(\d+)", path)
                if method == "POST" and m:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 100_000:
                        return self._send(413, {"error": "request too large"})
                    body = json.loads(self.rfile.read(length) or b"{}")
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
                    return self._send(200, job) if job else self._send(404, {"error": "no such request"})
                if method == "GET" and path == "/api/v1/library/check":
                    q = {k: v[0] for k, v in query.items()}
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
                    return self._send(200, {"blocks": app.lifecycle.blocks(user)})
                if method == "POST" and path == "/api/v1/lifecycle/cleanup":
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 100_000:
                        return self._send(413, {"error": "request too large"})
                    body = json.loads(self.rfile.read(length) or b"{}")
                    ids = body.get("remove")
                    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                        raise ValueError('expected {"remove": ["<track id>", ...]} from the cleanup report')
                    return self._send(200, app.lifecycle.remove(ids))
                if method == "GET" and path == "/api/v1/lifecycle/removed":
                    return self._send(200, {"removed": app.lifecycle.removed()})
                if method == "GET" and path == "/api/v1/albums":
                    states = (query.get("state") or [None])[0]
                    reqs = app.gate.requests(tuple(states.split(",")) if states else None)
                    return self._send(200, {"albums": reqs, "room": app.gate.room(), "admin": app.gate.admin()})
                m = re.fullmatch(r"/api/v1/albums/([0-9a-f]+)", path)
                if method == "POST" and m:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(length, 100_000)) or b"{}")
                    if body.get("action") not in ("approve", "reject"):
                        raise ValueError('expected {"action": "approve" | "reject", "option"?: n, "note"?}')
                    ref = m.group(1) + (f"/{int(body['option'])}" if body.get("option") else "")
                    out = app.gate.decide([ref], body["action"], body.get("by") or "admin", body.get("note"))
                    if out["refused"]:
                        return self._send(409, {"error": out["refused"][ref]})
                    return self._send(200, app.gate.get(out["done"][0]))
                if method == "GET" and path == "/api/v1/loose":
                    since = float((query.get("since") or ["0"])[0])
                    return self._send(200, {"tracks": app.jobs.fetched_since(since)})
                return self._send(404, {"error": "not found"})
            except (ValueError, json.JSONDecodeError) as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                log.exception("request failed")
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return Handler


def serve(app, host, port):
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    log.info("trawlerr %s listening on %s:%s", __version__, host, port)
    return httpd
