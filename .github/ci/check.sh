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
python3 -B -m pytest -q -p no:cacheprovider --tb=short

# Use the shipped layout, not imports from the checkout, for the demo.
bash make-package.sh "$stage/scout.zip"
python3 -I -B -m zipfile -e "$stage/scout.zip" "$stage"
cd "$stage/video-scout"
python3 -B src/scout.py --plan-only 游泳 --platform youtube --total-hours 1 --loops 2
python3 -B src/scout.py --demo --loops 2 --no-dashboard --no-open
