#!/bin/sh
set -eu
umask 077

project=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
python="$project/.venv/bin/python"
workspace=${AIHAWK_MICRO_WORKSPACE:-"$project/.aihawk/micro"}

if [ ! -x "$python" ]; then
    python3 -m venv "$project/.venv"
fi
if ! "$python" -c 'import aihawk, selectolax.lexbor' 2>/dev/null; then
    "$python" -m pip install -e "$project"
fi

"$python" - "$project/examples" "$workspace" <<'PY'
import sys
from pathlib import Path
from shutil import copyfile

import yaml

from aihawk.config import CONFIG_FILE, load_config

examples, workspace = map(Path, sys.argv[1:])
settings = workspace / CONFIG_FILE
if not settings.exists():
    search = yaml.safe_load((examples / "municipal-jobs.yaml").read_text(encoding="utf-8"))
    models = yaml.safe_load((examples / "micro-models.yaml").read_text(encoding="utf-8"))
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    with settings.open("x", encoding="utf-8") as stream:
        yaml.safe_dump({**search, **models}, stream, sort_keys=False)
else:
    current = yaml.safe_load(settings.read_text(encoding="utf-8-sig"))
    if isinstance(current, dict) and "exclude_short_term" not in current:
        current["exclude_short_term"] = True
        filters = current.get("filters")
        titles = filters.get("include") if isinstance(filters, dict) else None
        if isinstance(titles, list) and "IT Specialist" in titles:
            for title in ("Technology Specialist", "Technical Support Services"):
                if title not in titles:
                    titles.append(title)
        staging = settings.with_suffix(".yaml.tmp")
        staging.write_text(yaml.safe_dump(current, sort_keys=False), encoding="utf-8")
        staging.replace(settings)
for filename in ("applied-jobs.yaml", "municipal-sources.yaml", "candidate-profile.yaml"):
    if not (workspace / filename).exists():
        copyfile(examples / filename, workspace / filename)
if not load_config(workspace).local_base_url:
    sys.exit(f"Set local_base_url in {settings}")
PY

if [ "${1:-}" = --setup-only ]; then
    exit 0
fi

set -- "$python" -m aihawk --local --workspace "$workspace" "$@"

# One ceiling over AIHawk and the browser it opens: past it AIHawk is stopped, and the host's other services keep running.
memory=${AIHAWK_MEMORY_MAX:-5G}
if systemd-run --user --scope --quiet -p "MemoryMax=$memory" -p MemorySwapMax=0 true 2>/dev/null; then
    exec systemd-run --user --scope --quiet -p "MemoryMax=$memory" -p MemorySwapMax=0 "$@"
fi
echo 'AIHawk is starting without its overall memory ceiling: systemd user scopes are not available here.' >&2
exec "$@"
