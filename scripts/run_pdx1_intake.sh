#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

REPO_DIR="${NC_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LOG_DIR="${NC_LOG_DIR:-/var/log/notitia-civica}"
LOCK_FILE="/tmp/notitia-civica-pdx1-intake.lock"

export PDX1_STORE_PATH="${PDX1_STORE_PATH:-/var/lib/notitia-civica/intake/pdx1_signals.jsonl}"
export PDX1_ORIGIN_SIDECAR_PATH="${PDX1_ORIGIN_SIDECAR_PATH:-/var/lib/notitia-civica/intake/pdx1_origin_backfill.jsonl}"

mkdir -p "$LOG_DIR"
cd "$REPO_DIR"

exec 9>"$LOCK_FILE"
flock -n 9 || { echo "pdx1 intake already running" >&2; exit 0; }

if command -v uv >/dev/null 2>&1; then
  RUNNER=(uv run python)
elif [ -x "$REPO_DIR/.venv/bin/python" ]; then
  RUNNER=("$REPO_DIR/.venv/bin/python")
else
  echo "neither uv nor $REPO_DIR/.venv/bin/python found" >&2
  exit 127
fi

# Dry-run audit log on every scheduled cycle (no fetch, no ledger write)
"${RUNNER[@]}" -m spec1_bridge.mycroft_triage \
  --dry-run \
  --pdx1-min-priority ELEVATED \
  --pdx1-store "$PDX1_STORE_PATH" \
  --pdx1-origin-sidecar "$PDX1_ORIGIN_SIDECAR_PATH" \
  >> "$LOG_DIR/pdx1_dry_run.jsonl"

# Live pdx-1i intake + triage
"${RUNNER[@]}" -m spec1_bridge.mycroft_triage \
  --pdx1-min-priority ELEVATED \
  --pdx1-store "$PDX1_STORE_PATH" \
  --pdx1-origin-sidecar "$PDX1_ORIGIN_SIDECAR_PATH" \
  >> "$LOG_DIR/pdx1_intake.jsonl"
