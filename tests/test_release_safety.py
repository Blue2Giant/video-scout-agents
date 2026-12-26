"""Synthetic secrets only. Never inspect a user's profile or actual repository in tests."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT/"scripts/check_release.py"
spec = importlib.util.spec_from_file_location("release_check",CHECK)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.mark.parametrize("name", [
    ".env",".env.local","a/.env.production","a/local.env","keys/secret.pem",
    ".config/video-scout/public-profile.json","a/COMPASS_API_KEY","git/compass-config.toml",
    "uploads/old.xlsx","runs/archive/trace.jsonl","tmp/memory.sqlite3-wal",
    ".runtime-path","demos/record.html","backup/.codex/state.txt","auth.json",
    "backup/config.toml","private-copy/refresh_token.txt","codex_access_token.txt",
])
def test_private_names_blocked(name):
    assert guard.inspect(name,b"benign")


@pytest.mark.parametrize("field", ["access_token", "refresh_token", "id_token"])
def test_auth_values_blocked_in_source(field):
    assert guard.inspect("fixture.py", ('"' + field + '": "' + 'a'*32 + '"').encode())


def test_personal_paths_and_token_blobs_are_blocked():
    for home in (b"/"+b"Users/demo/", b"/"+b"home/demo/", b"C:"+br"\Users\demo"+b"\\"):
        assert guard.inspect("docs.md", b'path="'+home+b'sample"')
    assert guard.inspect("example.md",b"eyJ"+b".".join([b"a"*16]*3))


def test_zip_refuses_credential_in_ordinary_source_and_never_prints_it(tmp_path):
    key="sk-"+"Z"*32
    archive=tmp_path/"out.zip"
    with zipfile.ZipFile(archive,"w") as z:
        z.writestr("repo/src/script.py",f"key = '{key}'")
    run=subprocess.run([sys.executable,"-I","-B",CHECK,"--zip",archive],capture_output=True)
    assert run.returncode==1 and b"possible credential" in run.stderr
    assert key.encode() not in run.stdout+run.stderr


@pytest.mark.skipif(not shutil.which("git"),reason="requires git")
def test_ignore_rules_and_already_staged_blob(tmp_path):
    (tmp_path/"scripts").mkdir()
    shutil.copy(CHECK,tmp_path/"scripts")
    shutil.copy(ROOT/".gitignore",tmp_path)
    def git(*args):
        return subprocess.run(["git",*args],cwd=tmp_path,check=True,capture_output=True)
    git("init","--quiet")
    for name in (".env.private","user/compass.key","sub/COMPASS_API_KEY","profile.json",
                 ".codex/state.txt","auth.json","nested/config.toml","codex_access_token.txt",
                 "public-profile.json","runs/abc/data.csv","my.sqlite3","old/credentials.json"):
        git("check-ignore","-q","--",name)
    key="demo_"+("a"*36)
    p=tmp_path/"normal.py"
    p.write_text("VENDOR_API_KEY = '"+key+"'")
    git("add","normal.py")
    p.write_text("# Clean working tree but the index still contains a credential")
    run=subprocess.run([sys.executable,"-I","-B",tmp_path/"scripts/check_release.py"],capture_output=True)
    assert run.returncode==1 and b"possible credential" in run.stderr
    assert key.encode() not in run.stdout+run.stderr


def test_cli_requires_config_before_creating_a_real_run(tmp_path,monkeypatch):
    import scout
    import codex_provider
    def unauthenticated(_):
        raise codex_provider.CodexFailure("codex_auth","没有企业凭据")
    monkeypatch.setattr(codex_provider,"credential_id",unauthenticated)
    monkeypatch.setenv("SCOUT_CONFIG",str(tmp_path/"not-configured"))
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    monkeypatch.setattr(scout.cli_config,"_active",scout.cli_config._DEFAULT)
    monkeypatch.setattr(scout,"prepare",lambda *_:pytest.fail("must fail before starting"))
    with pytest.raises(SystemExit) as error:
        scout.main(["游泳","--no-open","--no-dashboard"])
    assert error.value.code==2
    assert not list(tmp_path.iterdir())
