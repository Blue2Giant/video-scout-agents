#!/bin/bash
# Install an isolated runtime for a moved copy. Existing system packages stay untouched.
set -euo pipefail
umask 077
export SCOUT_NO_OPENCLI="${SCOUT_NO_OPENCLI:-1}"
cd "$(dirname "$0")"
if [[ "$(uname -s)" == Linux ]]; then
    export SCOUT_NO_OPENCLI=1
    export PATH="$HOME/.local/bin:$PATH"
else
    export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
fi
deps=(uv tar unzip curl)
if [[ "${SCOUT_NO_OPENCLI:-0}" != 1 ]]; then deps+=(npm node); fi
for dep in "${deps[@]}"; do command -v "$dep" >/dev/null || { echo "缺少 $dep"; exit 1; }; done
P="$PWD"
W="$P/.runtime"
export UV_CACHE_DIR="$W/uv-cache"
function install_visual_model() {
    curl --retry 2 -fLsS 'https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/onnx/vision_model_quantized.onnx' -o "$W/clip.onnx.part"
    "$W/py/bin/python" -I - "$W/clip.onnx.part" <<'PY'
import hashlib, sys
with open(sys.argv[1], "rb") as src:
    if hashlib.file_digest(src, "sha256").hexdigest() != "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299":
        raise SystemExit("CLIP 文件校验失败")
PY
    mv "$W/clip.onnx.part" "$W/clip.onnx"
}
if [[ -f "$W/.video-scout-runtime" && -x "$W/py/bin/agent-reach" && -x "$W/sxpy/bin/python" &&
      -f "$W/sx/searx/__init__.py" && ( "${SCOUT_NO_OPENCLI:-0}" == 1 || -x "$W/cli/node_modules/.bin/opencli" ) ]]; then
    uv pip install --python "$W/py/bin/python" -r requirements.lock
    install_visual_model
    exit 0
fi
mkdir -p "$W"/{home,reach,sx}
uv venv --allow-existing --python 3.12 "$W/py"
uv venv --allow-existing --python 3.12 "$W/sxpy"
curl --retry 2 -fLsS https://codeload.github.com/searxng/searxng/tar.gz/06c57d66c1d1255c68b5c35dccd4a11dd9c7e8fc -o "$W/sx.tgz"
tar -xzf "$W/sx.tgz" --strip-components 1 -C "$W/sx"
curl --retry 2 -fLsS https://codeload.github.com/Panniantong/Agent-Reach/zip/af15a76c4a1debb6246e5d99cef1af0535bd56e3 -o "$W/reach.zip"
unzip -oq "$W/reach.zip" -d "$W/reach"
uv pip install --python "$W/py/bin/python" -r requirements.lock "$W"/reach/Agent-Reach-*
uv pip install --python "$W/sxpy/bin/python" -r "$W/sx/requirements.txt"
if [[ "${SCOUT_NO_OPENCLI:-0}" == 1 ]]; then
    # The built-in YouTube search action uses Agent Reach's Python dependency.
    # The full setup would also install tools for unrelated default channels.
    HOME="$W/home" "$W/py/bin/python" -I -c 'from agent_reach.channels.youtube import YouTubeChannel; import yt_dlp; assert any(a.name == "search" for a in YouTubeChannel.actions)'
    echo '仅启用 Agent Reach 和 SearXNG。'
else
    mkdir -p "$W/cli"
    cp scripts/package.json scripts/package-lock.json "$W/cli/"
    npm ci --prefix "$W/cli" --cache "$W/npm-cache" --ignore-scripts --no-audit --no-fund
    export PATH="$W/py/bin:$W/cli/node_modules/.bin:$PATH"
    opencli --version
    HOME="$W/home" UV_PYTHON="$W/py/bin/python" agent-reach setup > "$W/setup.json"
    "$W/py/bin/python" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ok"] and all(c["ok"] for c in d["result"]["default_channels"])' "$W/setup.json"
fi
install_visual_model
printf 'video-scout\n' > "$W/.video-scout-runtime"
echo '安装完成。可运行 ./run --help'
