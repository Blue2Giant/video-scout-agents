#!/bin/bash
# Build a fresh archive rather than extending an existing ZIP with obsolete entries.
set -euo pipefail
umask 077
src="$(cd "$(dirname "$0")" && pwd -P)"
platform=macos
if [[ "$(uname -s)" == Linux ]]; then platform=linux; fi
out="${1:-$src/../video-scout-$platform.zip}"
[[ "$out" == *.zip && ! -L "$out" && ! -d "$out" ]] || { echo "用法  ./make-package.sh [输出.zip]" >&2; exit 2; }
mkdir -p "$(dirname "$out")"
dir="$(cd "$(dirname "$out")" && pwd -P)"
stage="$(mktemp -d "$dir/.video-scout-dist.XXXXXXXX")"
trap 'rm -r "$stage"' EXIT
export COPYFILE_DISABLE=1
bash "$src/scripts/copy-source.sh" "$stage/video-scout"
# macOS zip can omit the UTF-8 flag, which breaks Chinese file names on other extractors.
python=python3
if [[ -x "$src/.runtime/py/bin/python" ]]; then python="$src/.runtime/py/bin/python"; fi
"$python" -I -B - "$stage" <<'PY'
from pathlib import Path
import sys, zipfile
root = Path(sys.argv[1])
out = root / "package.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted((root / "video-scout").rglob("*")):
        if f.is_file():
            z.write(f, f.relative_to(root))
with zipfile.ZipFile(out) as z:
    if z.testzip() is not None:
        raise SystemExit("ZIP 完整性检查失败")
PY
"$python" -I -B "$src/scripts/check_release.py" --zip "$stage/package.zip"
mv "$stage/package.zip" "$out"
printf '已生成  %s\n' "$out"
