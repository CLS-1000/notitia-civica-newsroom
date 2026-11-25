#!/usr/bin/env bash
# Daily spec-1 -> newsroom handoff.
#
# Pulls spec1_intelligence.jsonl from spec-1's `data` branch (written daily by
# spec-1's run-cycle.yml), read-only, then imports it into the newsroom queue
# with mycroft_triage. Both llm_verified and rule_based records arrive as
# leads with spec-1's tier kept; publishing stays with the Penfield Desk.
# Re-running the same day adds nothing: leads are keyed by spec-1 record_id.
set -euo pipefail

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

REPO_DIR="${NC_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
INTAKE_DIR="${NC_INTAKE_DIR:-/var/lib/notitia-civica/intake}"
LOG_DIR="${NC_LOG_DIR:-/var/log/notitia-civica}"
LOCK_FILE="/tmp/notitia-civica-spec1-intake.lock"
SPEC1_REMOTE="${SPEC1_REMOTE:-https://github.com/CLS-1000/spec-1.git}"
SPEC1_DATA_DIR="$INTAKE_DIR/spec1-data"
SINCE_DAYS="${SPEC1_SINCE_DAYS:-2}"

mkdir -p "$LOG_DIR" "$INTAKE_DIR"

exec 9>"$LOCK_FILE"
flock -n 9 || { echo "spec-1 intake already running" >&2; exit 0; }

# 1. Read-only copy of spec-1's data branch (shallow, never pushed to).
if [ -d "$SPEC1_DATA_DIR/.git" ]; then
  git -C "$SPEC1_DATA_DIR" fetch -q --depth=1 origin data
  git -C "$SPEC1_DATA_DIR" reset -q --hard origin/data
else
  git clone -q --depth=1 --single-branch --branch data "$SPEC1_REMOTE" "$SPEC1_DATA_DIR"
fi

STORE="$SPEC1_DATA_DIR/spec1_intelligence.jsonl"
if [ ! -s "$STORE" ]; then
  echo "spec-1 store missing or empty: $STORE" >&2
  exit 1
fi

cd "$REPO_DIR"
if command -v uv >/dev/null 2>&1; then
  RUNNER=(uv run python)
elif [ -x "$REPO_DIR/.venv/bin/python" ]; then
  RUNNER=("$REPO_DIR/.venv/bin/python")
else
  echo "neither uv nor $REPO_DIR/.venv/bin/python found" >&2
  exit 127
fi

# 2. Import into the newsroom queue. Never publishes.
"${RUNNER[@]}" -m spec1_bridge.mycroft_triage \
  --spec1-jsonl "$STORE" \
  --spec1-since-days "$SINCE_DAYS" \
  >> "$LOG_DIR/spec1_intake.jsonl"
