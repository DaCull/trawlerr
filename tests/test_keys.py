"""Named API keys: one per client, scoped, optionally limited to users, revocable."""

import argparse
import json

import pytest
from test_web import KEY, req, web  # noqa: F401 - fixture

from trawlerr.keys import Keys, may_act_for


def test_a_key_is_shown_once_stored_hashed_and_revocable(tmp_path):
    clock = [1000.0]
    keys = Keys(str(tmp_path / "k.db"), now=lambda: clock[0])
    rec, secret = keys.create("reckonerr")
    assert secret.startswith("trw_") and len(secret) > 40 and rec["scope"] == "fetch" and rec["users"] is None
    stored = keys.conn.execute("SELECT hash FROM api_keys").fetchone()[0]
    assert secret not in stored and secret not in json.dumps(keys.list())
    assert keys.check(secret)["name"] == "reckonerr" and keys.get(rec["id"])["last_used"] == 1000.0
    clock[0] += 10
    keys.check(secret)
    assert keys.get(rec["id"])["last_used"] == 1000.0  # not written on every request
    assert keys.check("trw_wrong") is None and keys.check("") is None and keys.check(secret[4:]) is None
    with pytest.raises(ValueError, match="already a key"):
        keys.create("reckonerr")
    for bad in ("", " ", "x" * 41, "-dash-first", "semi;colon"):
        with pytest.raises(ValueError):
            keys.create(bad)
    with pytest.raises(ValueError):
        keys.create("app", scope="root")
    with pytest.raises(ValueError):
        keys.create("app", users="me")
    assert keys.revoke(rec["id"]) and not keys.revoke(rec["id"]) and keys.check(secret) is None
    assert may_act_for(None, None) and may_act_for({"users": None}, "anyone")
    assert may_act_for({"users": ["me"]}, "me") and not may_act_for({"users": ["me"]}, "guest")
    assert not may_act_for({"users": ["me"]}, None)


def test_named_keys_through_the_api(web):  # noqa: F811
    app, base = web
    admin = {"X-Api-Key": KEY}
    # making and listing keys is for admins only
    status, _, body = req(base, "/api/v1/keys", "POST", {"name": "phone app", "users": ["me"]}, admin)
    assert status == 201
    made = json.loads(body)
    phone = {"X-Api-Key": made["secret"]}
    _, _, body = req(base, "/api/v1/keys", "POST", {"name": "reckonerr"}, admin)
    bot = {"X-Api-Key": json.loads(body)["secret"]}
    _, _, body = req(base, "/api/v1/keys", "POST", {"name": "helper", "scope": "admin"}, admin)
    helper = {"X-Api-Key": json.loads(body)["secret"]}
    listed = json.loads(req(base, "/api/v1/keys", headers=admin)[2])
    assert [k["name"] for k in listed["keys"]] == ["phone app", "reckonerr", "helper"] and listed["config"]["admin"]
    assert made["secret"].encode() not in req(base, "/api/v1/keys", headers=admin)[2]
    assert req(base, "/api/v1/keys", headers=bot)[0] == 403
    assert req(base, "/api/v1/keys", "POST", {"name": "sneaky"}, bot)[0] == 403
    assert req(base, "/api/v1/keys", headers=helper)[0] == 200  # an admin-scope key is an admin

    # the client is the key, whatever the body says; a fetch key answers only its own requests
    _, _, body = req(base, "/api/v1/requests", "POST", {"client": "someone else", "tracks": [{"mbid": "x"}]}, bot)
    job = json.loads(body)["id"]
    assert app.jobs.get(job)["client"] == "reckonerr"
    _, _, body = req(base, "/api/v1/requests", "POST", {"tracks": [{"mbid": "y"}], "user": "me"}, phone)
    phone_job = json.loads(body)["id"]
    n = app.jobs.get(job)["tracks"][0]["n"]
    assert req(base, f"/api/v1/requests/{phone_job}/tracks/{n}", "POST", {"action": "cancel"}, bot)[0] == 403
    assert req(base, f"/api/v1/requests/{job}/tracks/{n}", "POST", {"action": "cancel"}, bot)[0] in (202, 409)
    assert req(base, f"/api/v1/requests/{phone_job}/tracks/{n}", "POST", {"action": "cancel"}, admin)[0] in (202, 409)

    # a key limited to some users must name one of them
    assert req(base, "/api/v1/requests", "POST", {"tracks": [{"mbid": "z"}]}, phone)[0] == 403
    assert req(base, "/api/v1/requests", "POST", {"tracks": [{"mbid": "z"}], "user": "guest"}, phone)[0] == 403
    assert req(base, "/api/v1/library/check?mbid=z&user=guest", headers=phone)[0] == 403
    assert req(base, "/api/v1/lifecycle/blocks", headers=phone)[0] == 403
    assert req(base, "/api/v1/lifecycle/blocks?user=me", headers=phone)[0] == 200

    # fetch scope can't decide anything, named or not; admin scope can
    assert req(base, "/api/v1/system/settings", headers=bot)[0] == 403
    assert req(base, "/api/v1/system/settings", headers=helper)[0] == 200

    # revoked: gone at once
    kid = made["key"]["id"]
    assert req(base, f"/api/v1/keys/{kid}", "POST", {"action": "revoke"}, admin)[0] == 200
    assert req(base, "/api/v1/queue", headers=phone)[0] == 401
    assert req(base, f"/api/v1/keys/{kid}", "POST", {"action": "revoke"}, admin)[0] == 404


def test_keys_command(tmp_path, capsys):
    from trawlerr import cli
    from trawlerr.config import Config

    cfg = Config()
    cfg.server.database = str(tmp_path / "t.db")
    ns = argparse.Namespace
    cli.cmd_keys(cfg, ns(add="reckonerr", scope="fetch", user=["me"], revoke=None))
    out = capsys.readouterr().out
    secret = next(line.strip() for line in out.splitlines() if line.strip().startswith("trw_"))
    assert "shown this once" in out and Keys(cfg.server.database).check(secret)["users"] == ["me"]
    cli.cmd_keys(cfg, ns(add=None, scope="fetch", user=None, revoke=None))
    listing = capsys.readouterr().out
    assert "reckonerr  fetch for me" in listing and secret not in listing
    kid = listing.split()[0]
    cli.cmd_keys(cfg, ns(add=None, scope="fetch", user=None, revoke=kid))
    assert Keys(cfg.server.database).check(secret) is None


def test_only_an_admin_sends_past_the_caps(web):  # noqa: F811
    app, base = web
    app.gate._save(
        {"id": "abc123", "releasegroup": "rg-1", "title": "First Album", "artist": "Example Band", "artist_mbid": "a",
         "type": "Album", "requested_by": ["me"], "tracks": [], "state": "approved", "created": 1.0, "options": []}
    )  # fmt: skip
    admin = {"X-Api-Key": KEY}
    _, _, body = req(base, "/api/v1/keys", "POST", {"name": "reckonerr"}, admin)
    bot = {"X-Api-Key": json.loads(body)["secret"]}
    assert req(base, "/api/v1/albums/abc123", "POST", {"action": "send_now"}, bot)[0] == 403
    status, _, body = req(base, "/api/v1/albums/abc123", "POST", {"action": "send_now"}, admin)
    assert status == 409 and b"no Lidarr" in body  # allowed; this test app has no Lidarr


def test_every_fetch_key_answers_only_its_own_requests(web):  # noqa: F811
    app, base = web
    app.cfg.server.fetch_api_key = "f" * 20
    admin, static = {"X-Api-Key": KEY}, {"X-Api-Key": "f" * 20}
    _, _, body = req(base, "/api/v1/keys", "POST", {"name": "reckonerr"}, admin)
    named = {"X-Api-Key": json.loads(body)["secret"]}

    def make(headers):
        _, _, out = req(base, "/api/v1/requests", "POST", {"tracks": [{"mbid": "m"}]}, headers)
        job = json.loads(out)["id"]
        return job, app.jobs.get(job)["tracks"][0]["n"]

    jobs = {who: make(h) for who, h in (("admin", admin), ("static", static), ("named", named))}
    assert app.jobs.get(jobs["static"][0])["owner"] == "fetch" and app.jobs.get(jobs["admin"][0])["owner"] == "admin"

    def answer(who, headers):
        job, n = jobs[who]
        return req(base, f"/api/v1/requests/{job}/tracks/{n}", "POST", {"action": "cancel"}, headers)[0]

    assert answer("admin", static) == 403 and answer("named", static) == 403  # not the static key's
    assert answer("static", named) == 403 and answer("admin", named) == 403  # not the named key's
    assert answer("static", static) in (202, 409) and answer("named", named) in (202, 409)
    assert answer("admin", admin) in (202, 409)  # the admin key answers anything
    # requests made before owners were recorded: the static key still may
    app.jobs._exec("UPDATE jobs SET owner = NULL WHERE id = ?", (jobs["admin"][0],))
    assert answer("admin", static) in (202, 409)


def test_local_no_auth_never_makes_keys_or_changes_settings(web):  # noqa: F811
    app, base = web
    app.cfg.web.local_no_auth = True  # the test client is 127.0.0.1
    page = {"X-Trawlerr-Request": "1"}
    assert req(base, "/api/v1/queue")[0] == 200  # still skips signing in
    assert req(base, "/api/v1/keys", headers=page)[0] == 403
    status, _, body = req(base, "/api/v1/keys", "POST", {"name": "sneaky", "scope": "admin"}, page)
    assert status == 403 and b"sign in" in body
    assert req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day", "value": 50}, page)[0] == 403
    assert app.cfg.gate.per_day == 5 and app.keys.list() == []
    app.auth.set_password("admin", "correct horse")
    _, headers, _ = req(base, "/api/v1/login", "POST", {"username": "admin", "password": "correct horse"})
    session = {**page, "Cookie": headers["Set-Cookie"].split(";")[0]}
    assert req(base, "/api/v1/keys", "POST", {"name": "fine"}, session)[0] == 201  # signed in: yes


def test_admin_keys_cant_be_limited_to_users(tmp_path):
    keys = Keys(str(tmp_path / "k.db"))
    with pytest.raises(ValueError, match="only fetch keys"):
        keys.create("helper", scope="admin", users=["me"])
