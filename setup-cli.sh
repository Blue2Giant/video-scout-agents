#!/bin/bash
# Per-user installation. Never edits a shell profile, writes keys or copies existing runs.
set -euo pipefail
umask 077
export SCOUT_NO_OPENCLI="${SCOUT_NO_OPENCLI:-1}"
src="$(cd "$(dirname "$0")" && pwd -P)"
prefix="$HOME/.local"
mode=auto
runtime=
if [[ "$(uname -s)" == Linux ]]; then export SCOUT_NO_OPENCLI=1; fi
function usage() {
    cat <<'HELP'
用法   ./setup-cli.sh [--prefix DIR] [--runtime DIR | --standalone]

--prefix DIR      安装到 DIR/bin 与 DIR/lib，默认 ~/.local
--runtime DIR     使用已有 Video Scout 运行环境，原目录须保留
--standalone      调用 install.sh 联网安装独立环境
默认先查找本机已有环境。首次在新机器安装时联网创建独立环境。
默认仅使用 Agent Reach 与 SearXNG。Linux 无需浏览器和 Node.js。
HELP
}
while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix) prefix="${2:?--prefix 需要目录}"; shift 2 ;;
        --runtime)
            [[ "$mode" == auto ]] || { usage >&2; exit 2; }
            mode=external
            runtime="${2:?--runtime 需要目录}"
            shift 2 ;;
        --standalone)
            [[ "$mode" == auto ]] || { usage >&2; exit 2; }
            mode=standalone
            shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
function valid_runtime() {
    [[ -n "$1" && -f "$1/.video-scout-runtime" && -x "$1/py/bin/python" && -x "$1/sxpy/bin/python" &&
       -x "$1/py/bin/agent-reach" && -f "$1/sx/searx/__init__.py" && -s "$1/clip.onnx" &&
       ( "${SCOUT_NO_OPENCLI:-0}" == 1 || -x "$1/cli/node_modules/.bin/opencli" ) ]]
}
if [[ "$mode" == external ]] && ! valid_runtime "$runtime"; then
    echo "指定的运行环境不完整，请检查 --runtime。" >&2
    exit 1
fi
mkdir -p "$prefix/bin" "$prefix/lib"
prefix="$(cd "$prefix" && pwd -P)"
app="$prefix/lib/video-scout"
command_path="$prefix/bin/video-scout"
if [[ -L "$command_path" ]] || { [[ -e "$command_path" ]] &&
    ! grep -Fqx '# Video Scout managed launcher' "$command_path"; }; then
    echo "已有其他同名命令，请另选 --prefix。" >&2
    exit 1
fi
if [[ -L "$app" || "$app" == "$src" || ( -e "$app" && ! -f "$app/.video-scout-install" ) ]]; then
    echo "目标程序目录已被占用，请另选 --prefix。" >&2
    exit 1
fi
mkdir -p "$app"
touch "$app/.video-scout-install"
bash "$src/scripts/copy-source.sh" "$app"
if [[ "$mode" == auto ]]; then
    if [[ -f "$app/.runtime-path" ]]; then
        IFS= read -r runtime < "$app/.runtime-path"
    fi
    if ! valid_runtime "$runtime"; then
        if valid_runtime "$app/.runtime"; then
            runtime="$app/.runtime"
        elif valid_runtime "$src/.runtime"; then
            runtime="$src/.runtime"
        else
            mode=standalone
        fi
    fi
fi
if [[ "$mode" == standalone ]]; then
    echo '正在通过 install.sh 联网安装独立依赖。'
    bash "$app/install.sh"
    runtime="$app/.runtime"
fi
runtime="$(cd "$runtime" && pwd -P)"
valid_runtime "$runtime" || { echo '运行环境未完整安装。' >&2; exit 1; }
# Run a local import/argument-parser check without contacting a gateway.
SCOUT_CONFIG="$app/.install-sanity-check" SCOUT_WORK="$runtime" "$app/run" --help >/dev/null
mkdir -p "$app/runs"
printf '%s\n' "$runtime" > "$app/.runtime-path.new"
mv "$app/.runtime-path.new" "$app/.runtime-path"
launcher="$(mktemp "$prefix/bin/.video-scout.XXXXXXXX")"
cat > "$launcher" <<'ENTRY'
#!/bin/bash
# Video Scout managed launcher
set -euo pipefail
umask 077
app="$(cd "$(dirname "$0")/../lib/video-scout" && pwd -P)"
if [[ -z "${SCOUT_WORK:-}" ]]; then
    IFS= read -r SCOUT_WORK < "$app/.runtime-path"
    export SCOUT_WORK
fi
ENTRY
if [[ "${SCOUT_NO_OPENCLI:-0}" == 1 ]]; then
    printf '%s\n' 'export SCOUT_NO_OPENCLI=1' >> "$launcher"
else
    printf '%s\n' 'export SCOUT_NO_OPENCLI=0' >> "$launcher"
fi
printf '%s\n' 'exec "$app/run" "$@"' >> "$launcher"
chmod 700 "$launcher"
mv "$launcher" "$command_path"
printf '安装完成\n  命令  %s\n  环境  %s\n  结果  %s\n' "$command_path" "$runtime" "$(cd "$app/runs" && pwd -P)"
case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) printf '当前终端可执行  export PATH=%q:"$PATH"\n' "$prefix/bin" ;;
esac
printf '查看帮助  %q --help\n' "$command_path"
