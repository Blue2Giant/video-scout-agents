#!/usr/bin/env bash
# Run from the repository root with Python 3.12, Node and SCOUT_WORK/clip.onnx.
set -euo pipefail
umask 077
stage="$(mktemp -d)"
trap 'rm -r "$stage"' EXIT
export HOME="$stage/home" SCOUT_CONFIG="$stage/profile.json"
mkdir -p "$HOME"
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 PYTHONDONTWRITEBYTECODE=1
export SCOUT_NO_OPENCLI=1 SCOUT_PORTABLE=1 SCOUT_DEMO_SPEED=0
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
node --version
for script in run ./*.sh scripts/*.sh .github/ci/*.sh; do
    bash -n "$script"
done
# The checkout can be public. Keep tracebacks, fixture values and parameter
# IDs in the disposable container. Publish only test names and source lines.
if python3 -B -m pytest -q -p no:cacheprovider --tb=short --color=no \
        --show-capture=no >"$stage/tests.log" 2>&1; then
    tail -n 1 "$stage/tests.log"
else
    result=$?
    python3 -I -B - "$stage/tests.log" <<'PY'
import re, sys
from pathlib import Path

log = Path(sys.argv[1]).read_text(errors="replace")
locations = dict(re.findall(r"^(tests/test_\w+\.py):(\d+):", log, re.M))
errors = re.findall(r"^(?:FAILED|ERROR) (tests/test_\w+\.py)::((?:\w+::)*test_\w+)", log, re.M)
for path, name in sorted(set(errors)):
    line = locations.get(path, "1") if sum(f == path for f, _ in errors) == 1 else "1"
    print(f"::error file={path},line={line}::Offline test failed: {name}")
if not errors:
    print("::error::Offline suite failed before the test summary")
PY
    exit "$result"
fi

# Use the shipped layout, not imports from the checkout, for the demo.
bash make-package.sh "$stage/scout.zip"
python3 -I -B -m zipfile -e "$stage/scout.zip" "$stage"
cd "$stage/video-scout"
python3 -B src/scout.py --plan-only 游泳 --platform youtube --total-hours 1 --loops 2
python3 -B src/scout.py --demo --loops 2 --no-dashboard --no-open
