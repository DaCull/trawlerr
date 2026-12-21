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
