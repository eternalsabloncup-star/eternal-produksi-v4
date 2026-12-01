#!/usr/bin/env bash
# Shared Accurate flock wrapper for M9.4C1 missing-SO reconciliation.
# Uses the SAME lock file as PO/Invoice/Receipt/SJ so Accurate HTTP cannot overlap.
#
# Fail-closed: exit 75 when flock is busy (same contract as vps_accurate_job_flock.sh).
# No systemd timer ships with this script — Owner installs activation separately.
# Flag V4_PO_MISSING_RECON_ENABLED must be ON for the worker to perform work;
# default OFF → worker no-ops / exits disabled.
#
# Usage:
#   scripts/vps_accurate_po_missing_recon_flock.sh
set -euo pipefail

REPO="${ETERNAL_V4_REPO:-/home/eternaladmin/eternal-production-v4}"
PY="${ETERNAL_V4_PYTHON:-$REPO/backend/.venv/bin/python}"
LOCK_DIR="${ETERNAL_V4_FLOCK_DIR:-/home/eternaladmin/eternal-v4-run}"
LOCK_FILE="$LOCK_DIR/accurate-auto-sync.flock"
FLOCK_WAIT="${ETERNAL_V4_FLOCK_WAIT:-60}"
FLOCK_BUSY_EXIT="${ETERNAL_V4_FLOCK_BUSY_EXIT:-75}"

mkdir -p "$LOCK_DIR"

if ! [[ "$FLOCK_WAIT" =~ ^[0-9]+$ ]] || (( FLOCK_WAIT < 1 || FLOCK_WAIT > 120 )); then
  echo "FLOCK_WAIT tidak valid: $FLOCK_WAIT (1..120)" >&2
  exit 2
fi

# ETERNAL_V4_ACCURATE_FLOCK_HELD=1 is required by the Python worker (fail-closed).
exec flock -w "$FLOCK_WAIT" -E "$FLOCK_BUSY_EXIT" "$LOCK_FILE" \
  env PYTHONPATH="$REPO/backend" ETERNAL_V4_ACCURATE_FLOCK_HELD=1 \
  "$PY" "$REPO/scripts/po_missing_recon_worker.py"
