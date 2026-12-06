#!/usr/bin/env bash
# Foundry phase 2: close the heavy tunnel and stop the heavy instance.
#
# Run from the same bash shell you used for start-heavy.sh:
#
#   heavy/stop-heavy.sh
#
# Runs `vast stop instance $HEAVY_ID` and then confirms with Vast that the
# instance really left the "running" state. Exit code 0 only when confirmed.
# Safe to re-run.

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=heavy
load_env

case "${1:-}" in
  -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) die "unknown argument: $1 (try --help)" ;;
esac

require_vars HEAVY_ID
[[ "$HEAVY_ID" =~ ^[0-9]+$ ]] || die "HEAVY_ID='$HEAVY_ID' is not a numeric instance id"
VAST_BIN="$(find_vast)" || die "vast CLI not found - install it with: pip install vastai (or stop instance $HEAVY_ID in the Vast console)"

STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/foundry"
TUNNEL_PIDFILE="$STATE_DIR/heavy-tunnel.pid"

# ---- tunnel -------------------------------------------------------------------
if pidfile_alive "$TUNNEL_PIDFILE" "8010:127.0.0.1:"; then
  pid="$(read_pidfile "$TUNNEL_PIDFILE")"
  log "closing heavy tunnel (pid $pid)"
  stop_pid "$pid" 5
else
  log "heavy tunnel not running"
fi
rm -f "$TUNNEL_PIDFILE"

# ---- instance -----------------------------------------------------------------
log "running: vast stop instance $HEAVY_ID"
out="$(vast_cli stop instance "$HEAVY_ID" 2>&1)"
rc=$?
log "vast (exit $rc): $(printf '%s' "$out" | tr '\n' ' ')"

waited=0
status=""
while [ "$waited" -le 90 ]; do
  status="$(vast_status "$HEAVY_ID")"
  if [ -n "$status" ] && [ "$status" != "running" ]; then
    log "confirmed: instance $HEAVY_ID is no longer running (status: $status)"
    echo
    echo "heavy is STOPPED. Compute billing has ended; Vast still charges a small storage fee while the disk is kept."
    exit 0
  fi
  sleep 10
  waited=$((waited + 10))
done

log "ERROR: could not confirm the stop (last status: ${status:-unknown})." >&2
echo >&2
echo "!! Instance $HEAVY_ID may STILL BE RUNNING AND BILLING." >&2
echo "!! Check and stop it in the Vast console: https://cloud.vast.ai/instances/" >&2
exit 1
