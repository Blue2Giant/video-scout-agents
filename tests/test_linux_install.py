"""Shell profile tests with disposable directories and no real installers."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT=Path(__file__).resolve().parents[1]


def tool(path,body):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text("#!/bin/bash\nset -eu\n"+body+"\n")
    path.chmod(0o700)


@pytest.fixture
def fake(tmp_path):
    # Whitelist local utilities so a test cannot fall back to a real installer.
    bin_dir=tmp_path/"bin"
    bin_dir.mkdir()
    for name in ("dirname","mkdir","mv","cp","grep","chmod","touch","mktemp","cat","bash"):
        (bin_dir/name).symlink_to(shutil.which(name))
    tool(bin_dir/"uname",'echo "$OS_NAME"')
    for name in ("tar","unzip"):
        tool(bin_dir/name,"exit 0")
    tool(bin_dir/"curl",'while [[ "$1" != "-o" ]]; do shift; done; echo dummy > "$2"')
    tool(bin_dir/"uv",'''if [[ "$1" == venv ]]; then
        mkdir -p "${!#}/bin"
        cp "$HOME/bin/mock-python" "${!#}/bin/python"
    fi''')
    tool(bin_dir/"mock-python",'''printf '%s %s %s\\n' "${SCOUT_NO_OPENCLI:-0}" "${SCOUT_PORTABLE:-0}" "$*" >> "$HOME/args"''')
    # Only the launchers are copied; neither Python packages nor the app are installed.
    src=tmp_path/"source folder"
    src.mkdir()
    for script in ("setup-cli.sh","install.sh","run"):shutil.copy(ROOT/script,src/script)
    tool(src/"scripts/copy-source.sh",'cp "$PWD/run" "$1/run"')
    return src,dict(PATH=str(bin_dir),HOME=str(tmp_path),OS_NAME="Linux")


def test_linux_dependency_profile_skips_browser_and_node(fake):
    src,env=fake
    subprocess.run(["bash","install.sh"],cwd=src,env=env,check=True,timeout=5)
    assert (src/".runtime/.video-scout-runtime").is_file()
    assert not (src/".runtime/cli").exists()
    calls=(src/".runtime/home/args").read_text()
    assert "agent_reach.channels.youtube" in calls and "yt_dlp" in calls


@pytest.mark.parametrize("system,explicit,cli,expected",[
    ("Linux",False,False,"1 1"),("Linux",False,True,"1 1"),
    ("Darwin",True,True,"1 1"),("Darwin",False,True,"1 1"),("Darwin","legacy",True,"0 0"),
])
def test_external_runtime_profile_persists_in_new_shell(fake,tmp_path,system,explicit,cli,expected):
    src,env=fake
    env.update(OS_NAME=system)
    runtime=tmp_path/"dummy runtime"
    for directory in ("py/bin","sxpy/bin","sx/searx"):
        (runtime/directory).mkdir(parents=True)
    for path in ("py/bin/python","sxpy/bin/python","py/bin/agent-reach"):
        shutil.copy(tmp_path/"bin/mock-python",runtime/path)
    for path in (".video-scout-runtime","sx/searx/__init__.py","clip.onnx"):
        (runtime/path).write_text("placeholder")
    if cli:tool(runtime/"cli/node_modules/.bin/opencli","exit 99")
    prefix=tmp_path/"stub destination"
    launch_env=dict(env)
    if explicit:launch_env["SCOUT_NO_OPENCLI"]="0" if explicit=="legacy" else "1"
    subprocess.run(["bash","setup-cli.sh","--runtime",runtime,"--prefix",prefix],
                   cwd=src,env=launch_env,check=True,timeout=5)
    subprocess.run([prefix/"bin/video-scout","ui","--no-open"],cwd=src,env=env,check=True,timeout=5)
    setup,run=(tmp_path/"args").read_text().splitlines()
    assert setup.startswith(expected+" ") and setup.endswith("--help")
    assert run.startswith(expected+" ") and run.endswith("ui --no-open")
