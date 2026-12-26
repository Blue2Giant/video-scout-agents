"""Offline profile isolation, pricing validation and credential handling."""
import argparse
from io import StringIO
import json
from pathlib import Path
import stat
import sys

import pytest

import cli_config as config
import codex_provider

LOCAL = "http://127.0.0.1:5000/v1"
SECOND = "http://127.0.0.1:5001/v1"
OPTS = ["--gateway", LOCAL + "/", "--model", "fixture-v1", "--rates", "2,1,0,4"]
SECURE = "https://127.0.0.1:7443/v1"
COMPASS = ["--provider", "compass", "--gateway", SECURE, *OPTS[2:]]


@pytest.fixture(autouse=True)
def private_profile(tmp_path, monkeypatch):
    path = tmp_path / "private" / "profile.json"
    monkeypatch.setenv("SCOUT_CONFIG", str(path))
    monkeypatch.setattr(config, "_active", config._DEFAULT)
    monkeypatch.setattr(codex_provider, "credential_id", lambda label: "a"*64)
    return path


def configure(*args):
    with pytest.raises(SystemExit) as result:
        config.main(["configure", *args])
    assert result.value.code == 0


def test_public_profile_does_not_open_unrelated_files(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SCOUT_CONFIG")
    expected = tmp_path / ".config" / "video-scout" / "public-profile.json"
    assert config._path() == expected
    expected.parent.mkdir(parents=True)
    expected.with_name("profile.json").write_text("unrelated file")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("OPENAI_API_KEY=irrelevant-value")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-environment-value")
    assert config.main(["游泳", "--loops", "4"]) == ["游泳", "--loops", "4"]
    public = config.settings()
    assert public == dict(provider=config.PLAN, model=config.PLAN_MODEL, gateway="codex-app-server-stdio",
                          rates=dict.fromkeys(config.PRICES, 0.0), plan_id="a"*64)
    public["rates"]["input"] = -1
    assert config.settings()["rates"]["input"] == 0
    with pytest.raises(RuntimeError, match="Codex"):
        config.api_key()
    config.main(OPTS)
    with pytest.raises(RuntimeError, match="video-scout configure"):
        config.api_key()
    assert not expected.exists()


def test_show_default_without_auth(private_profile, capsys, monkeypatch):
    monkeypatch.setattr(codex_provider, "credential_id", lambda _: pytest.fail("unexpected authentication"))
    configure("--show")
    out = capsys.readouterr().out
    assert config.PLAN in out and config.PLAN_MODEL in out and "未验证" in out
    assert not private_profile.exists()


@pytest.mark.parametrize("args", [[], ["ui", "--no-open"], ["冰球", "--count", "100"]])
def test_real_default_and_model_override(args, private_profile, monkeypatch):
    labels = []
    def identify(label):
        labels.append(label)
        return "c"*64
    monkeypatch.setattr(codex_provider, "credential_id", identify)
    assert config.main(args) == args
    assert config.is_plan() and config.settings()["model"] == config.PLAN_MODEL
    assert config.main([*args, "--model", "fixture-codex"]) == args
    assert config.is_plan() and config.settings()["model"] == "fixture-codex"
    assert labels == ["default", "default"] and not private_profile.exists()


def test_missing_default_access_never_switches_to_gateway(monkeypatch, private_profile):
    def denied(_):
        raise RuntimeError("Codex unavailable")
    monkeypatch.setattr(codex_provider, "credential_id", denied)
    with pytest.raises(SystemExit) as error:
        config.main(["冰球"])
    assert error.value.code == 2 and not private_profile.exists()


def test_compass_one_shot_and_persisted_switch(private_profile, monkeypatch):
    monkeypatch.setenv("FIXTURE_COMPASS", "test-value")
    configure(*OPTS, "--provider", "compass", "--api-key-env", "FIXTURE_COMPASS")
    gateway = private_profile.read_bytes()
    configure("--provider", config.PLAN, "--plan-account", "work", "--model", "fixture-codex")
    saved = private_profile.read_bytes()
    assert config.main(["冰球", "--provider", "compass"]) == ["冰球"]
    assert config.settings()["gateway"] == LOCAL and config.api_key() == "test-value"
    assert private_profile.read_bytes() == saved
    for args in ([], ["--provider", config.PLAN]):
        config.main(args)
        assert config.plan_account() == "work" and config.settings()["model"] == "fixture-codex"
    config.main(["--provider", "compass", "--gateway", SECOND, "--rates", "1,1,1,2"])
    with pytest.raises(RuntimeError):
        config.api_key()
    configure("--provider", "compass")
    assert private_profile.read_bytes() == gateway
    config.main([])
    assert config.settings()["provider"] == "compass" and config.api_key() == "test-value"


def test_compass_does_not_relabel_unrelated_gateway(private_profile, monkeypatch):
    def refuse():
        before = private_profile.read_bytes() if private_profile.exists() else None
        for prefix in ([], ["configure"]):
            with pytest.raises(SystemExit) as error:
                config.main([*prefix, "--provider", "compass"])
            assert error.value.code == 2
        assert (private_profile.read_bytes() if private_profile.exists() else None) == before
    refuse()
    monkeypatch.setenv("FIXTURE_OTHER", "private-fixture")
    configure(*OPTS, "--api-key-env", "FIXTURE_OTHER")
    refuse()
    configure("--provider", config.PLAN)
    refuse()
    config.main(["--provider", "compass", *OPTS])
    with pytest.raises(RuntimeError):
        config.api_key()
    config.main([])
    assert config.is_plan()


def test_external_compass_reference_is_lazy_and_private(tmp_path, monkeypatch, private_profile, capsys):
    monkeypatch.chdir(tmp_path)
    external = tmp_path / "fixture-private.env"
    filename = ["--compass-env-file", external.name]
    assert config.main([*COMPASS, *filename, "冰球"]) == ["冰球"]
    configure(*COMPASS, *filename)
    initial = private_profile.read_bytes()
    saved = json.loads(initial)
    assert saved["compass_env_file"] == str(external)
    assert not {"key", "api_key_env"} & saved.keys()
    assert "compass_env_file" not in config.settings()
    configure("--show")
    with pytest.raises(ValueError, match="读取") as error:
        config.api_key()
    assert external.name not in str(error.value)
    configure("--provider", config.PLAN)
    saved_plan = private_profile.read_bytes()
    assert json.loads(saved_plan)["saved_gateway"] == saved
    configure("--show")
    config.main([])
    with pytest.raises(RuntimeError, match="Codex"):
        config.api_key()
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-env")
    monkeypatch.setenv("FIXTURE_VAR", "not-for-export")
    external.write_text(f'COMPASS_BASE_URL="{SECURE}/"\nexport OPENAI_API_KEY=fixture-alpha\n')
    assert config.main(["--provider", "compass", "ui"]) == ["ui"]
    assert config.api_key() == "fixture-alpha"
    assert private_profile.read_bytes() == saved_plan
    assert external.name not in str(config.settings())
    external.write_text(f"COMPASS_BASE_URL={SECURE}\n" + "OPENAI_API_KEY=${FIXTURE_VAR}\n")
    assert config.api_key() == "${FIXTURE_VAR}"
    configure("--provider", "compass")
    assert private_profile.read_bytes() == initial
    assert config.api_key() == "${FIXTURE_VAR}"
    out = capsys.readouterr()
    assert external.name not in out.out + out.err
    assert "fixture-alpha" not in out.out + out.err + private_profile.read_text()


def test_external_compass_binding(tmp_path, monkeypatch):
    external = tmp_path / "source.env"
    external.write_text(f"COMPASS_BASE_URL={SECURE}\nOPENAI_API_KEY=test-value\n")
    configure(*COMPASS, "--compass-env-file", str(external))
    assert config.api_key() == "test-value"
    monkeypatch.setattr(config, "_compass_key", lambda *_: pytest.fail("unexpected credential read"))
    for override in (["--provider", "other"],
                     ["--provider", "compass", "--gateway", SECURE+"/other", "--rates", "1,0,0,2"]):
        config.main(override)
        with pytest.raises(RuntimeError):
            config.api_key()
    monkeypatch.setenv("OTHER_KEY", "replacement")
    config.main(["--api-key-env", "OTHER_KEY"])
    assert config.api_key() == "replacement"
    config.main(["--provider", config.PLAN])
    assert config.is_plan()


def test_external_compass_configuration_validation(tmp_path, private_profile, capsys):
    path = tmp_path / "source.env"
    filename = ["--compass-env-file", str(path)]
    for args in (OPTS, [*OPTS, "--provider", "compass"], ["--provider", config.PLAN],
                 [*COMPASS, "--api-key-env", "OTHER_KEY"], [*COMPASS, "--api-key-stdin"]):
        with pytest.raises(SystemExit) as error:
            config.main(["configure", *args, *filename])
        assert error.value.code == 2 and not private_profile.exists()
    parser = argparse.ArgumentParser()
    config.add_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(filename)
    configure(*COMPASS, *filename)
    profile = json.loads(private_profile.read_text())
    for changes in (dict(compass_env_file="relative"), dict(provider="custom"),
                    dict(api_key_env="OTHER_KEY"), dict(key="mixed-source")):
        private_profile.write_text(json.dumps(dict(profile, **changes)))
        with pytest.raises(SystemExit) as error:
            config.main([])
        assert error.value.code == 2
    out = capsys.readouterr()
    assert path.name not in out.out + out.err


@pytest.mark.parametrize("reason", [
    "mismatched", "absent", "bad_key", "missing_key", "group_write", "world_write",
    "oversize", "symlink", "wrong_owner", "directory", "invalid_utf8",
])
def test_external_compass_rejects_unsafe_sources(reason, tmp_path, monkeypatch):
    external = tmp_path / "rejected.env"
    monkeypatch.setenv("OPENAI_API_KEY", "no-fallback")
    monkeypatch.setenv("COMPASS_BASE_URL", SECURE)
    config.main([*COMPASS, "--compass-env-file", str(external)])
    root = SECURE + "/other" if reason == "mismatched" else SECURE
    key = "bad key" if reason == "bad_key" else "private-value"
    text = "" if reason == "absent" else f"COMPASS_BASE_URL={root}\n"
    if reason != "missing_key":
        text += f"OPENAI_API_KEY={key}\n"
    external.write_text(text)
    if reason == "group_write":
        external.chmod(0o620)
    elif reason == "world_write":
        external.chmod(0o602)
    elif reason == "oversize":
        external.write_text(text + "#" * config._ENV_LIMIT)
    elif reason == "symlink":
        external.symlink_to(external.rename(tmp_path / "target"))
    elif reason == "wrong_owner":
        monkeypatch.setattr(config.os, "getuid", lambda: -1)
    elif reason == "directory":
        external.unlink()
        external.mkdir()
    elif reason == "invalid_utf8":
        external.write_bytes(text.encode() + b"\xff")
    with pytest.raises(ValueError) as error:
        config.api_key()
    for private in (external.name, key, "no-fallback"):
        assert private not in str(error.value)


def test_gateway_isolation_and_no_keys_in_public_output(monkeypatch, capsys, private_profile):
    monkeypatch.setenv("MODEL_KEY_A", "first-key")
    assert config.main(["游泳", *OPTS, "--count", "2"]) == ["游泳", "--count", "2"]
    with pytest.raises(RuntimeError):
        config.api_key()
    configure(*OPTS, "--api-key-env", "MODEL_KEY_A")
    config.main([])
    assert config.api_key() == "first-key"
    assert config.settings()["gateway"] == LOCAL
    assert config.settings()["provider"] == "custom"
    assert config.settings()["rates"] == dict(input=2, cached=1, write=0, output=4)
    assert stat.S_IMODE(private_profile.stat().st_mode) == 0o600
    config.main(["--gateway", LOCAL])
    assert config.api_key() == "first-key"
    switch = ["--gateway", SECOND, "--rates", "2,1,0,4"]
    config.main(switch)
    with pytest.raises(RuntimeError):
        config.api_key()
    config.main([*switch, "--api-key-env", "MODEL_KEY_B"])
    with pytest.raises(ValueError, match="API Key 缺失"):
        config.api_key()
    monkeypatch.setenv("MODEL_KEY_B", "second-key")
    assert config.api_key() == "second-key"
    configure("--show")
    assert config.api_key() == "first-key"
    out = capsys.readouterr()
    for secret in ("first-key", "second-key"):
        assert secret not in private_profile.read_text() + out.out + out.err + str(config.settings())
    assert "MODEL_KEY_A" not in out.out + out.err + str(config.settings())
    configure(*switch)
    assert "api_key_env" not in json.loads(private_profile.read_text())
    config.main([])
    with pytest.raises(RuntimeError):
        config.api_key()


def test_stdin_scope_and_permissions(monkeypatch, capsys, private_profile):
    monkeypatch.setattr(sys, "stdin", StringIO("temporary-value\n"))
    assert config.main([*OPTS, "--api-key-stdin", "游泳"]) == ["游泳"]
    assert config.api_key() == "temporary-value" and not private_profile.exists()
    monkeypatch.setattr(sys, "stdin", StringIO("stored-value\n"))
    configure(*OPTS, "--api-key-stdin")
    assert stat.S_IMODE(private_profile.stat().st_mode) == 0o600
    configure("--show")
    assert config.api_key() == "stored-value"
    config.main(["--gateway", SECOND, "--rates", "1,0,0,1"])
    with pytest.raises(RuntimeError):
        config.api_key()
    configure("--reset")
    out = capsys.readouterr()
    assert "stored-value" not in out.out + out.err + private_profile.read_text()
    assert "temporary-value" not in out.out + out.err
    assert json.loads(private_profile.read_text()) == {}
    config.main([])
    with pytest.raises(RuntimeError):
        config.api_key()


@pytest.mark.parametrize("source", ["variable", "hidden"])
def test_interactive_configuration(monkeypatch, private_profile, capsys, source):
    monkeypatch.setattr(sys, "stdin", StringIO())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    name = "MODEL_TEST_KEY" if source == "variable" else ""
    choices = iter([LOCAL, "", "fixture-v1", "2,1,0,4", name])
    monkeypatch.setattr("builtins.input", lambda _: next(choices))
    secret = "interactive-test-value"
    if name:
        monkeypatch.setenv(name, secret)
        monkeypatch.setattr(config.getpass, "getpass", lambda prompt: pytest.fail("unexpected prompt"))
    else:
        monkeypatch.setattr(config.getpass, "getpass", lambda prompt: secret)
    configure()
    config.main([])
    assert config.api_key() == secret
    assert (secret in private_profile.read_text()) == (not name)
    out = capsys.readouterr()
    assert secret not in out.out + out.err + str(config.settings())


@pytest.mark.parametrize("gateway", [
    "http://remote.example/v1", "https://" + "demo:dummy" + "@host/v1", "https://host/path?key=in-url",
    "https://host/path#fragment", "https://host/../v1", "https://host/%2f", "http://localhost.remote",
    "https://host:99999", "https://local\\host", "https://host//v1", "https:///v1",
    "https://gateway.example.com/v1", "https://api.invalid/v1", "https://provider.example/v1",
    "https://example.net/v1", "https://example.org", LOCAL + "/responses/",
])
def test_reject_bad_gateway_without_argument_echo(gateway, capsys):
    with pytest.raises(SystemExit):
        config.main(["--gateway", gateway, *OPTS[2:]])
    assert gateway not in capsys.readouterr().err


@pytest.mark.parametrize("rates", ["1,nan,1,3", "1,0,0,inf", "1,-1,0,2", "0,0,0,2", "1,0,0,0", "1,2,3", "1,2,3,4,5"])
def test_reject_bad_rates(rates):
    with pytest.raises(SystemExit):
        config.main([*OPTS[:4], "--rates", rates])


@pytest.mark.parametrize("incomplete", [
    OPTS[:4], OPTS[2:], OPTS[:2] + OPTS[4:], ["--api-key-env", "SCOUT_KEY"],
    OPTS + ["--api-key-env", "contains-hyphen"], OPTS + ["--model", "YOUR_MODEL_ID"],
    OPTS + ["--model", "unconfigured"], OPTS + ["--model", "example-model"],
])
def test_require_complete_profile(incomplete, private_profile):
    with pytest.raises(SystemExit) as result:
        config.main(["configure", *incomplete])
    assert result.value.code == 2
    assert not private_profile.exists()


def test_required_price_and_loopback():
    configure(*OPTS)
    with pytest.raises(SystemExit):
        config.main(["--model", "another-model"])
    with pytest.raises(SystemExit):
        config.main(["--gateway", SECOND])
    config.main(["--gateway", SECOND, "--rates", "1,1,1,1"])
    assert config.settings()["gateway"] == SECOND


def test_offline_modes_do_not_open_profiles_or_read_stdin(monkeypatch):
    def blocked():
        pytest.fail("离线命令尝试读取模型配置")
    monkeypatch.setattr(config, "_load", blocked)
    monkeypatch.setattr(codex_provider, "credential_id", lambda _: pytest.fail("unexpected authentication"))
    for args in (["--help"], ["--demo", "--loops", "3"], ["--replay", "id"],
                 ["--index-only"], ["--plan-only"], ["--list-sessions"], ["--flow"]):
        assert config.main([*args, "--api-key-stdin"]) == args


def test_unsafe_file_and_forbidden_direct_key(private_profile, tmp_path, capsys):
    configure("--reset")
    private_profile.chmod(0o644)
    with pytest.raises(SystemExit):
        config.main([])
    original = private_profile.rename(tmp_path / "target")
    private_profile.symlink_to(original)
    with pytest.raises(SystemExit):
        config.main([])
    with pytest.raises(SystemExit):
        config.main(["--api-key", "do-not-echo"])
    assert "do-not-echo" not in capsys.readouterr().err


def test_portable_workbook(tmp_path):
    pytest.importorskip("xlsxwriter")
    import subprocess
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET
    import portable_export
    report = dict(
        config=dict(topic="游泳", count=1, total_seconds=0, min_seconds=0, max_seconds=0, vision="strict"),
        provider="offline", model="demo", completed="2026-01-01T12:00:00+08:00",
        stop="模拟", stats={}, rounds=1, selected=[1],
        records=[dict(n=1, status="入选", platform="YouTube", title="=UNTRUSTED()", seconds=100,
                      url="https://www.youtube.com/watch?v=demo1234567", samples=[5, 10, 15], hits=[5, 15], loop=2)],
        channels=[dict(round=1, source="synthetic", rows=1, valid=1, fresh=1, won=1, strategy="子类扩词", loop=2)],
        usage=dict(tokens=12, usd=.001, calls=[dict(round=1, role="planner", status="done", input=10,
                   output=2, cached=0, write=0, images=0, tokens=12, usd=.001, loop=0)]))
    (tmp_path / "report.json").write_text(json.dumps(report))
    portable_export.export(tmp_path)
    checker = Path(portable_export.__file__).with_name("xlsx_check.py")
    subprocess.run([sys.executable, "-B", checker, tmp_path], check=True)
    with ZipFile(tmp_path / "视频寻源.xlsx") as z:
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        def cell(i, addr):
            xml = ET.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
            return xml.find(f'.//{ns}c[@r="{addr}"]')
        assert cell(2, "B2").find(ns+"f") is None
        assert cell(3, "T2").findtext(ns+"v") == "2"
        assert cell(4, "P2").findtext(ns+"v") == "2"
        assert cell(6, "K2").findtext(ns+"v") == "0"
        strings = [str(x.findtext(ns+"t")) for x in ET.fromstring(z.read("xl/sharedStrings.xml"))]
        assert strings[int(cell(4, "O2").findtext(ns+"v"))] == "子类扩词"
