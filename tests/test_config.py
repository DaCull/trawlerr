"""The config: settings from the environment, what's missing, and trying the connections."""

import pytest

from trawlerr import cli, config, lidarr, navidrome, slskd

FULL = {
    "TRAWLERR_API_KEY": "a" * 20,
    "TRAWLERR_SLSKD_API_KEY": "b" * 20,
    "TRAWLERR_NAVIDROME_API_KEY": "c" * 20,
    "TRAWLERR__LIBRARY__BACKEND": "folder",
    "TRAWLERR__MUSICBRAINZ__CONTACT": "me@example.com",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    (tmp_path / "loose").mkdir()
    (tmp_path / "downloads").mkdir()
    monkeypatch.setenv("TRAWLERR_CONFIG", str(tmp_path / "none.toml"))
    both = {"TRAWLERR__LIBRARY__LOOSE_DIR": "loose", "TRAWLERR__SLSKD__DOWNLOADS_DIR": "downloads"}
    for k, v in {**FULL, **{k: str(tmp_path / v) for k, v in both.items()}}.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


@pytest.mark.parametrize("backend", ["folder", "musefs"])
def test_a_whole_config_has_no_problems(env, backend):
    env.setenv("TRAWLERR__LIBRARY__BACKEND", backend)
    assert config.problems(config.load()) == []
    env.delenv("TRAWLERR_SLSKD_API_KEY")
    assert config.problems(config.load()) == ["slskd.api_key must be set"]


def test_every_kind_of_setting(env, tmp_path):
    path = tmp_path / "t.toml"
    path.write_text('[slskd]\nurl = "http://file:1"\nsearch_timeout_s = 9\n[gate]\nper_day = 2\n')
    env.setenv("TRAWLERR__SLSKD__URL", "http://env:2")
    env.setenv("TRAWLERR__GATE__HOLD_FLAGGED", "False")
    env.setenv("TRAWLERR__GATE__SIZE_PER_DAY_GB", "7.5")
    env.setenv("TRAWLERR__ACQUIRE__MAX_PARALLEL", "2")
    env.setenv("TRAWLERR__LIFECYCLE__READ_LIBRARIES", "Music, Loose tracks")
    env.setenv("TRAWLERR__GATE__PER_DAY", "")  # as compose passes one that isn't set
    cfg = config.load(str(path))
    assert (cfg.slskd.url, cfg.slskd.search_timeout_s) == ("http://env:2", 9)
    assert (cfg.gate.hold_flagged, cfg.gate.size_per_day_gb, cfg.gate.per_day) == (False, 7.5, 2)
    assert cfg.acquire.max_parallel == 2 and cfg.lifecycle.read_libraries == ["Music", "Loose tracks"]
    assert cfg.lifecycle.rules  # the defaults


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TRAWLERR__SLSKD__ULR", "x"),
        ("TRAWLERR__SLSKD", "x"),
        ("TRAWLERR__USERS__NAME", "x"),
        ("TRAWLERR__NOPE__URL", "x"),
        ("TRAWLERR__LIFECYCLE__RULES", "x"),
        ("TRAWLERR__LIFECYCLE__COMBINE", "x"),
        ("TRAWLERR__ACQUIRE__MAX_PARALLEL", "many"),
        ("TRAWLERR__ACQUIRE__MAX_PARALLEL", "2.5"),
        ("TRAWLERR__GATE__HOLD_FLAGGED", "perhaps"),
        ("TRAWLERR__GATE__HOLD", "perhaps"),
        ("TRAWLERR__GATE__SIZE_PER_DAY_GB", "nan"),
    ],
)
def test_what_cant_be(env, name, value):
    env.setenv(name, value)
    with pytest.raises(ValueError, match=name if "HOLD" != name[-4:] else "hold"):
        config.load()


def test_trying_the_connections(env, capsys):
    libraries = [{"id": 1, "name": "Music"}, {"id": 2, "name": "Loose Tracks"}]
    env.setattr(navidrome.Navidrome, "username", lambda self: "me")
    env.setattr(navidrome.Navidrome, "libraries", lambda self: libraries)
    server = {"isLoggedIn": True}
    env.setattr(slskd.Slskd, "_call", lambda *a, **kw: {"server": server})

    def check():
        return cli.main(["check-config"]), capsys.readouterr().out

    rc, out = check()
    assert rc == 0 and "logged in to Soulseek" in out and "config OK" in out and "warning" not in out
    server["isLoggedIn"] = False
    assert "not logged in" in check()[1]
    del libraries[1]
    rc, out = check()
    assert rc == 1 and "no library called 'Loose tracks', only Music" in out and "slskd: the key works" in out
    env.setenv("TRAWLERR__LIDARR__URL", "http://lidarr:8686")
    assert "lidarr.api_key must be set" in check()[1]
    env.setenv("TRAWLERR_LIDARR_API_KEY", "x")
    env.setattr(lidarr.Lidarr, "_get", lambda *a, **kw: {"version": "3.1"})
    assert "lidarr: Lidarr 3.1" in check()[1]
