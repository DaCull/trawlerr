"""The web UI's side of the HTTP server: its static files, signing in and out, and
working out who a request is from (an API key, a session cookie, or, if allowed,
a local address)."""

from __future__ import annotations

import hmac
import ipaddress
import json
import re
from http.cookies import SimpleCookie
from importlib import resources
from typing import Any

from .auth import COOKIE

STATIC = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
    "logo.svg": "image/svg+xml",
}
# the page loads only its own files, and nothing may frame it
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
CSRF_HEADER = "X-Trawlerr-Request"  # the page sends it with every change; another site's form can't


def session_token(handler: Any) -> str | None:
    raw = handler.headers.get("Cookie")
    if not raw:
        return None
    try:
        morsel = SimpleCookie(raw).get(COOKIE)
    except Exception:  # noqa: BLE001 - a malformed cookie header is just no session
        return None
    return morsel.value if morsel else None


def is_local(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


LAN_NAMES = (".lan", ".local", ".home", ".internal", ".localdomain", ".home.arpa")


def local_host(host: str | None) -> bool:
    """Was this machine asked for by an address or a name only a local network has?
    A website can point its own name at a local address (DNS rebinding), and a
    browser then treats trawlerr as part of that site: the name gives it away."""
    name = (host or "").strip().lower()
    name = name[1:].split("]")[0] if name.startswith("[") else name.rsplit(":", 1)[0] if ":" in name else name
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and ("." not in name or name.endswith(LAN_NAMES))


def _same(given: str, key: str) -> bool:
    return bool(given and key) and hmac.compare_digest(given.encode(), key.encode())


def who(handler: Any, app: Any, query: dict[str, list[str]]) -> tuple[str | None, str]:
    """(name, how): how is "key" (the admin key), "fetch" (the bots' key), "session",
    "local" or "" (nobody)."""
    given = handler.headers.get("X-Api-Key") or (query.get("apikey") or [""])[0]
    handler.key_rec = None  # a named key's record, for its limits
    if _same(given, app.api_key):
        return "api", "key"
    if _same(given, app.cfg.server.fetch_api_key):
        return "bot", "fetch"
    rec = app.keys.check(given) if given and getattr(app, "keys", None) else None
    if rec:
        handler.key_rec = rec
        return rec["name"], "key" if rec["scope"] == "admin" else "fetch"
    if not app.cfg.web.enabled:
        return None, ""
    user = app.auth.check(session_token(handler))
    if user:
        return user, "session"
    here = is_local(handler.client_address[0]) and not forwarded(handler) and local_host(handler.headers.get("Host"))
    if app.cfg.web.local_no_auth and here:
        return app.auth.username(), "local"
    return None, ""


# What the fetch key may do: read, ask for tracks, answer its reviews (including
# rejecting a wrong download). Everything else (approving albums onto the tracker
# account, removing files, unblocking, retagging, tasks, settings) needs the admin
# key or someone signed in.
FETCH_POSTS = (re.compile(r"/api/v1/requests"), re.compile(r"/api/v1/requests/[0-9a-f]+/tracks/[0-9]+"))
FETCH_GETS = re.compile(r"/api/v1/(requests/[0-9a-f]+|library/check|recordings|lifecycle/blocks)")
OPEN_TO_LOCAL = (
    "[web] local_no_auth is on: every device on your network can approve albums and delete fetched songs "
    "without signing in"
)


def open_to_local(cfg: Any) -> bool:
    return bool(cfg.web.enabled and cfg.web.local_no_auth)


def is_admin(how: str) -> bool:
    """May this identity make admin decisions? Today everyone who can sign in is the
    admin, and only the fetch key isn't. When other users get their own sign-in, they
    must not pass this unless granted admin rights (sending past the caps, approving
    tracker downloads, removing files)."""
    return how in ("key", "session", "local")


def may_manage(how: str) -> bool:
    """May this identity make or revoke keys and change settings? Only someone signed
    in, or an admin key: never local_no_auth, or any device on the network could mint
    a key that works from elsewhere."""
    return how in ("key", "session")


# What a key limited to some users may read: nothing that shows other users' requests,
# plays or ratings. (The route checks that a request is its own, and that it names one
# of its users.)
LIMITED_GETS = FETCH_GETS


def fetch_may(method: str, path: str) -> bool:
    if method == "GET":
        return bool(FETCH_GETS.fullmatch(path))  # a new route is closed to bots until it's named there
    return method == "POST" and any(p.fullmatch(path) for p in FETCH_POSTS)


PROXY_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP")


def forwarded(handler: Any) -> bool:
    """Came through a reverse proxy? Then the address seen is the proxy's (private),
    not the visitor's, and it must never count as local."""
    return any(handler.headers.get(h) for h in PROXY_HEADERS)


def serve_static(handler: Any, app: Any, path: str) -> None:
    name = "index.html" if path in ("/", "/index.html") else path.removeprefix("/web/")
    if not app.cfg.web.enabled or name not in STATIC:
        handler._send(404, {"error": "not found"})
        return
    body = (resources.files("trawlerr") / "web" / name).read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", STATIC[name])
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    if name == "index.html":
        handler.send_header("Content-Security-Policy", CSP)
    handler.end_headers()
    handler.wfile.write(body)


def _cookie(handler: Any, token: str, max_age: int) -> str:
    # behind a reverse proxy with TLS the browser must never send it in the clear
    secure = "; Secure" if (handler.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https" else ""
    return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}{secure}"


def auth_route(handler: Any, app: Any, method: str, path: str, query: dict[str, list[str]]) -> None:
    if not app.cfg.web.enabled:
        handler._send(404, {"error": "the web UI is turned off"})
        return
    if path == "/api/v1/me" and method == "GET":
        name, how = who(handler, app, query)
        handler._send(
            200,
            {
                "signed_in": bool(name),
                "username": name if how != "key" else None,
                "how": how,
                "password_set": app.auth.has_password(),
            },
        )
        return
    if path == "/api/v1/login" and method == "POST":
        body = handler._body(10_000)
        if not app.auth.has_password():
            handler._send(409, {"error": "no password set yet: run trawlerr set-password"})
            return
        address = handler.client_address[0]
        if app.auth.blocked(address):
            handler._send(429, {"error": "too many wrong passwords: wait a few minutes"})
            return
        token = app.auth.login(str(body.get("username", "")), str(body.get("password", "")), address)
        if not token:
            handler._send(401, {"error": "wrong username or password"})
            return
        payload = json.dumps({"username": app.auth.username()}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Set-Cookie", _cookie(handler, token, int(app.auth.session_s)))
        handler.end_headers()
        handler.wfile.write(payload)
        return
    if path == "/api/v1/logout" and method == "POST":
        app.auth.logout(session_token(handler))
        payload = b"{}"
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "2")
        handler.send_header("Set-Cookie", _cookie(handler, "", 0))
        handler.end_headers()
        handler.wfile.write(payload)
        return
    handler._send(404, {"error": "not found"})
