"""Settings changed in the web UI, over trawlerr.toml."""

import json

import pytest
from test_web import KEY, req, web  # noqa: F401 - fixture

from trawlerr.config import Config, User
from trawlerr.overrides import Overrides


def cfg_with_users():
    cfg = Config()
    cfg.users = [User("cullen", "k"), User("guest", "k")]
    return cfg


def test_a_change_wins_over_the_file_until_reset(tmp_path):
    db, cfg = str(tmp_path / "t.db"), cfg_with_users()
    ov = Overrides(db, cfg)
    ov.apply()
    assert ov.set("gate", "per_day", 2, "cullen") == 2 and cfg.gate.per_day == 2  # live at once
    row = next(v for v in ov.view() if v["key"] == "per_day")
    assert (row["value"], row["file"], row["source"], row["changed_by"]) == (2, 5, "ui", "cullen")
    # combine is filled out with its defaults, like the file's
    assert ov.set("lifecycle", "combine", {"purge": "any"}, "cullen") == {
        "upgrade": "any",
        "keep": "any",
        "purge": "any",
    }

    # after a restart the change is still there
    cfg2 = cfg_with_users()
    ov2 = Overrides(db, cfg2)
    ov2.apply()
    assert cfg2.gate.per_day == 2 and cfg2.lifecycle.combine["purge"] == "any" and not ov2.problems

    assert ov2.reset("gate", "per_day") == 5 and cfg2.gate.per_day == 5
    assert next(v for v in ov2.view() if v["key"] == "per_day")["source"] == "file"


@pytest.mark.parametrize(
    ("section", "key", "value", "why"),
    [
        ("gate", "per_day", -1, "per_day"),
        ("gate", "per_day", "5", "per_day"),
        ("gate", "per_day", True, "per_day"),
        ("gate", "hold", "sometimes", "hold"),
        ("gate", "size_per_week_gb", -2.5, "size_per_week_gb"),
        ("gate", "hold_flagged", "yes", "hold_flagged"),
        ("gate", "admin", "nobody", "no user"),
        ("lifecycle", "signals_every_s", 60, "signals_every_s"),
        ("lifecycle", "judge_libraries", [], "at least one"),
        ("lifecycle", "read_libraries", ["ok", ""], "library names"),
        ("lifecycle", "combine", {"purge": "most"}, "combine"),
        ("lifecycle", "combine", "any", "combine"),
        ("server", "api_key", "x" * 20, "can't be changed"),
        ("slskd", "url", "http://elsewhere", "can't be changed"),
    ],
)
def test_changes_are_checked_like_the_file(tmp_path, section, key, value, why):
    cfg = cfg_with_users()
    ov = Overrides(str(tmp_path / "t.db"), cfg)
    before = getattr(getattr(cfg, section), key)
    with pytest.raises(ValueError, match=why):
        ov.set(section, key, value, "cullen")
    assert getattr(getattr(cfg, section), key) == before and all(v["source"] == "file" for v in ov.view())


def test_a_change_the_file_makes_invalid_is_skipped_not_fatal(tmp_path):
    db = str(tmp_path / "t.db")
    Overrides(db, cfg_with_users()).set("gate", "admin", "guest", "cullen")
    cfg = Config()
    cfg.users = [User("cullen", "k")]  # guest left the file
    ov = Overrides(db, cfg)
    ov.apply()
    assert cfg.gate.admin == "" and ov.problems and "no user 'guest'" in ov.problems[0]
    assert next(v for v in ov.view() if v["key"] == "admin")["source"] == "ignored"
    ov.reset("gate", "admin")
    assert not ov.problems and next(v for v in ov.view() if v["key"] == "admin")["source"] == "file"


def test_settings_through_the_api(web):  # noqa: F811
    app, base = web
    admin = {"X-Api-Key": KEY}
    _, _, body = req(base, "/api/v1/keys", "POST", {"name": "reckonerr"}, admin)
    bot = {"X-Api-Key": json.loads(body)["secret"]}
    assert req(base, "/api/v1/settings", headers=bot)[0] == 403
    assert req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day", "value": 9}, bot)[0] == 403

    status, _, body = req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day", "value": 9}, admin)
    assert status == 200 and json.loads(body)["value"] == 9 and app.cfg.gate.per_day == 9
    s = json.loads(req(base, "/api/v1/settings", headers=admin)[2])
    row = next(v for v in s["settings"] if v["key"] == "per_day")
    assert row["source"] == "ui" and row["changed_by"] == "API key" and s["problems"] == []
    assert json.loads(req(base, "/api/v1/albums", headers=admin)[2])["usage"]["day"]["albums_cap"] == 9  # in effect

    status, _, body = req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day", "value": -3}, admin)
    assert status == 400 and b"per_day" in body and app.cfg.gate.per_day == 9
    assert req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day", "reset": True}, admin)[0] == 200
    assert app.cfg.gate.per_day == 5
    assert req(base, "/api/v1/settings", "POST", {"section": "gate", "key": "per_day"}, admin)[0] == 400


def test_the_rules_matrix(tmp_path):
    from trawlerr.policy import DEFAULT_RULES, Policy, View

    db = str(tmp_path / "t.db")
    cfg = cfg_with_users()
    cfg.lifecycle.rules = list(DEFAULT_RULES)  # as the loader leaves a file without rules
    ov = Overrides(db, cfg)
    ov.apply()
    mine = [
        {"name": "loved", "when": {"rating_min": 5}, "then": "upgrade"},
        {"name": "", "when": {"in_playlist": "active"}, "then": "keep"},
        {"name": "the rest", "when": {}, "then": "none"},
    ]
    shown = ov.set("lifecycle", "rules", mine, "cullen")
    assert shown == mine and [r.then for r in cfg.lifecycle.rules] == ["upgrade", "keep", "none"]
    policy = Policy(rules=cfg.lifecycle.rules, combine={}, playlist_active_days=30)
    assert policy.verdict(View(rating=5), now=0)[0] == "upgrade"  # in effect

    cfg2 = cfg_with_users()
    cfg2.lifecycle.rules = list(DEFAULT_RULES)
    ov2 = Overrides(db, cfg2)
    ov2.apply()
    assert [r.name for r in cfg2.lifecycle.rules] == ["loved", "", "the rest"]
    row = next(v for v in ov2.view() if v["key"] == "rules")
    assert row["source"] == "ui" and row["value"] == mine and len(row["file"]) == len(DEFAULT_RULES)

    for bad, why in (
        ([], "at least one"),
        ([{"when": {"rating_min": "5"}, "then": "keep"}], "rating_min"),
        ([{"when": {"loudness": 3}, "then": "keep"}], "unknown condition"),
        ([{"when": {"in_playlist": "some"}, "then": "keep"}], "in_playlist"),
        ([{"when": {}, "then": "delete"}], "then is one of"),
        ([{"when": {}}], "needs `then`"),
    ):
        with pytest.raises(ValueError, match=why):
            ov2.set("lifecycle", "rules", bad, "cullen")
    assert [r.name for r in cfg2.lifecycle.rules] == ["loved", "", "the rest"]  # unchanged

    assert len(ov2.reset("lifecycle", "rules")) == len(DEFAULT_RULES)
    assert cfg2.lifecycle.rules == list(DEFAULT_RULES)
