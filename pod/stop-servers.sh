#!/usr/bin/env bash
# Foundry: gracefully stop the llama-servers.
#
#   pod/stop-servers.sh              stop brain/vision/fast; KEEP the watchdog
#   pod/stop-servers.sh --all        stop the servers and the watchdog
#   pod/stop-servers.sh --watchdog   stop only the watchdog
#
# By default the watchdog keeps running, so an instance left with its servers
# stopped still shuts itself down after the idle limit. To keep the instance
# up for maintenance, pause it instead:  touch /workspace/DISABLE_WATCHDOG
#
# This does NOT stop the Vast instance (billing continues until it stops).
# Safe to re-run; stale PID files are cleaned up.

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=stop
load_env

STOP_SERVERS=1
STOP_WATCHDOG=0
case "${1:-}" in
  "") ;;
  --all) STOP_WATCHDOG=1 ;;
  --watchdog) STOP_SERVERS=0; STOP_WATCHDOG=1 ;;
  -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) die "unknown argument: $1 (try --help)" ;;
esac

GRACE="${STOP_GRACE:-30}"

if [ "$STOP_WATCHDOG" = "1" ]; then
  if watchdog_alive; then
    pid="$(read_pidfile "$WATCHDOG_PIDFILE")"
    log "stopping watchdog (pid $pid)"
    stop_pid "$pid" 10
  else
    log "watchdog not running"
  fi
  rm -f "$WATCHDOG_PIDFILE"
fi

if [ "$STOP_SERVERS" = "1" ]; then
  for role in $ROLES; do
    pidfile="$(role_pidfile "$role")"
    if role_alive "$role"; then
      pid="$(read_pidfile "$pidfile")"
      log "[$role] stopping (pid $pid)"
      stop_pid "$pid" "$GRACE"
    else
      log "[$role] not running"
    fi
    rm -f "$pidfile" "$RUN_DIR/$role.ctx"

    # Sweep up a server on this role's port that lost its PID file.
    if command -v pgrep >/dev/null 2>&1; then
      for stray in $(pgrep -f -- "--alias $role --host 127.0.0.1 --port $(role_port "$role") " 2>/dev/null || true); do
        [ "$stray" = "$$" ] && continue
        log "[$role] stopping untracked server (pid $stray)"
        stop_pid "$stray" "$GRACE"
      done
    fi
  done
fi

if [ "$STOP_WATCHDOG" = "1" ]; then
  warn "watchdog stopped: this instance will NOT auto-stop. Run pod/start-servers.sh to bring it back, or stop the instance (vast stop instance <id>)."
elif watchdog_alive; then
  log "watchdog still running: the instance will auto-stop after the idle limit (pause with: touch $DISABLE_FILE)"
else
  warn "watchdog is not running: this instance will NOT auto-stop. Stop it by hand if you are done (vast stop instance <id>)."
fi
