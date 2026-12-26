#!/bin/bash
# Package only this manifest. Neither ignored nor untracked files are copied by a glob.
set -euo pipefail
src="$(cd "$(dirname "$0")/.." && pwd -P)"
dst="${1:?missing destination}"
files=(
    .gitignore README.md INSTALL.md SECURITY.md CONTRIBUTING.md setup-cli.sh make-package.sh install.sh run 启动寻源.command
    requirements.lock searx.yml scripts/check_release.py scripts/copy-source.sh scripts/package.json scripts/package-lock.json
    static/studio.html static/dashboard.html static/flow.html static/campaign.html
    docs/guide.md docs/reviews.md docs/codex-enterprise.md docs/assets/banner.png docs/assets/pipeline.png docs/assets/dashboard.png docs/assets/dashboard.gif docs/assets/agent-loop.gif
    src/agents.py
    src/archived.py
    src/audit_memory.py
    src/audit_run.py
    src/branches.py
    src/campaign.py
    src/capacity.py
    src/cli_config.py
    src/codex_provider.py
    src/continuity.py
    src/control.py
    src/coordinator.py
    src/fingerprints.py
    src/history_index.py
    src/import_rows.py
    src/intent.py
    src/interim.py
    src/live.py
    src/live_results.py
    src/live_workbook.py
    src/memory.py
    src/meter.py
    src/portable_export.py
    src/previews.py
    src/recovery.py
    src/replay.py
    src/review.py
    src/scout.py
    src/searx_query.py
    src/source_index.py
    src/sources.py
    src/standalone.py
    src/studio.py
    src/style_intent.py
    src/verify.py
    src/works_index.py
    src/xlsx_check.py
)
for subdir in . scripts src static docs docs/assets; do
    [[ ! -L "$src/$subdir" && ! -L "$dst/$subdir" && ! -L "$dst" ]] || { echo 'Refusing symlink' >&2; exit 1; }
    mkdir -p "$dst/$subdir"
done
for f in "${files[@]}"; do
    if [[ ! -f "$src/$f" || -L "$src/$f" || -L "$dst/$f" || -d "$dst/$f" ]]; then
        echo "Missing or unsafe path: $f" >&2
        exit 1
    fi
    cp "$src/$f" "$dst/$f"
done
chmod +x "$dst"/{setup-cli.sh,make-package.sh,install.sh,run,启动寻源.command,scripts/copy-source.sh}
