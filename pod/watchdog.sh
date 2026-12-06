#!/usr/bin/env bash
# Foundry idle watchdog: stops the Vast.ai instance when nobody is using it.
#
# Every CHECK_INTERVAL (60s) it asks each server whether it is processing a
# request. Any activity resets the idle timer. Once the timer reaches
# IDLE_LIMIT (25 min) it runs `vast stop instance $VAST_ID` and exits.
#
#   pod/watchdog.sh            run in the foreground (start-servers.sh runs it
#                              in the background for you)
#   pod/watchdog.sh --check    verify it could stop the instance, then exit
#
# Settings (environment or .env):
#   IDLE_LIMIT          idle time before stopping: 1500, 120s, 25m, 1h (default 25m)
#   CHECK_INTERVAL      seconds between checks (default 60)
#   VAST_ID             instance id, used only if the instance cannot identify
#                       itself (it normally can, via Vast's CONTAINER_ID)
#   VAST_API_KEY        Vast API key      (default: the instance's own CONTAINER_API_KEY)
#   WATCHDOG_DRY_RUN=1  log instead of stopping (for testing)
#   WATCHDOG_BOOT_GRACE extra time before the idle timer starts (default 0)
#
# Pause:  touch /workspace/DISABLE_WATCHDOG     Resume: rm /workspace/DISABLE_WATCHDOG
# While paused the idle timer is held at zero, so resuming never stops the
# instance immediately.
#
# A server that is down or still loading counts as idle. That is deliberate:
# a crashed server must not keep a paid instance alive.
#
# Phase 2 (heavy pod, SGLang/vLLM have no /slots endpoint):
#   WATCHDOG_MODE=metrics WATCHDOG_URLS="http://127.0.0.1:8000/metrics"
#   busy when any gauge named in WATCHDOG_BUSY_METRICS is > 0.

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=watchdog
load_env

CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    -h|--help) sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $arg (try --help)" ;;
  esac
done

# ---- configuration --------------------------------------------------------
IDLE_LIMIT_RAW="${IDLE_LIMIT:-25m}"
IDLE_LIMIT_S="$(parse_duration "$IDLE_LIMIT_RAW")" || die "IDLE_LIMIT='$IDLE_LIMIT_RAW' is not a duration (examples: 1500, 120s, 25m)"
[ "$IDLE_LIMIT_S" -gt 0 ] || die "IDLE_LIMIT must be greater than zero"
INTERVAL="$(parse_duration "${CHECK_INTERVAL:-60}")" || die "CHECK_INTERVAL='${CHECK_INTERVAL:-}' is not a duration"
[ "$INTERVAL" -gt 0 ] || INTERVAL=60
[ "$INTERVAL" -le "$IDLE_LIMIT_S" ] || INTERVAL="$IDLE_LIMIT_S"

GRACE_S="$(parse_duration "${WATCHDOG_BOOT_GRACE:-0}")" || die "WATCHDOG_BOOT_GRACE='${WATCHDOG_BOOT_GRACE:-}' is not a duration"

MODE="${WATCHDOG_MODE:-slots}"
DRY_RUN="${WATCHDOG_DRY_RUN:-0}"
BUSY_METRICS="${WATCHDOG_BUSY_METRICS:-vllm:num_requests_running|vllm:num_requests_waiting|sglang:num_running_reqs|sglang:num_queue_reqs}"

case "$MODE" in
  slots)
    WATCH_KEY="${POD_KEY:-}"
    WATCH_URLS=""
    for r in $ROLES; do
      WATCH_URLS="$WATCH_URLS http://127.0.0.1:$(role_port "$r")/slots"
    done
    ;;
  metrics)
    WATCH_KEY="${WATCHDOG_KEY:-${HEAVY_KEY:-}}"
    WATCH_URLS="${WATCHDOG_URLS:-http://127.0.0.1:${HEAVY_PORT:-8000}/metrics}"
    ;;
  *) die "WATCHDOG_MODE must be 'slots' or 'metrics' (got '$MODE')" ;;
esac

# Instance identity. A watchdog must only ever stop the instance it runs on,
# so the id Vast injected into this container (CONTAINER_ID) wins over a
# VAST_ID from .env, which may have been copied from another machine.
# SSH sessions do not inherit the container environment, hence /proc/1.
OWN_ID="${CONTAINER_ID:-}"
[ -n "$OWN_ID" ] || OWN_ID="$(pid1_env CONTAINER_ID || true)"
if [ -z "$OWN_ID" ] && [ -r "$HOME/.vast_containerlabel" ]; then
  OWN_ID="$(sed -n 's/^C\.\([0-9][0-9]*\)$/\1/p' "$HOME/.vast_containerlabel" | head -n 1)"
fi
if [ -n "$OWN_ID" ]; then
  if [ -n "${VAST_ID:-}" ] && [ "$VAST_ID" != "$OWN_ID" ]; then
    warn "VAST_ID=$VAST_ID in .env is not this instance ($OWN_ID); using $OWN_ID"
  fi
  VAST_ID="$OWN_ID"
else
  VAST_ID="${VAST_ID:-}"
fi
VAST_API_KEY="${VAST_API_KEY:-${CONTAINER_API_KEY:-}}"
[ -n "$VAST_API_KEY" ] || VAST_API_KEY="$(pid1_env CONTAINER_API_KEY || true)"
VAST_BIN="$(find_vast || true)"

preflight() {
  local ok=0
  if [ "$MODE" = "slots" ] && [ -z "$WATCH_KEY" ]; then
    log "ERROR: POD_KEY is not set; /slots needs the API key" >&2
    ok=1
  fi
  if [ "$DRY_RUN" != "1" ]; then
    if [ -z "$VAST_BIN" ]; then
      log "ERROR: vast CLI not found - run pod/bootstrap.sh" >&2
      ok=1
    fi
    if [ -z "$VAST_ID" ]; then
      log "ERROR: instance id unknown - set VAST_ID in .env" >&2
      ok=1
    elif ! [[ "$VAST_ID" =~ ^[0-9]+$ ]]; then
      log "ERROR: VAST_ID='$VAST_ID' is not a numeric instance id" >&2
      ok=1
    fi
    if [ -z "$VAST_API_KEY" ]; then
      log "ERROR: no Vast API key - set VAST_API_KEY in .env" >&2
      ok=1
    fi
  fi
  return "$ok"
}

if ! preflight; then
  die "watchdog cannot stop this instance; refusing to run (idle auto-stop is mandatory)"
fi
if [ "$CHECK_ONLY" = "1" ]; then
  log "ok: mode=$MODE idle_limit=${IDLE_LIMIT_S}s interval=${INTERVAL}s instance=${VAST_ID:-n/a} cli=${VAST_BIN:-n/a}$([ "$DRY_RUN" = "1" ] && echo ' DRY-RUN')"
  exit 0
fi

# ---- single instance: the newest watchdog takes over ----------------------
mkdir -p "$RUN_DIR"
if watchdog_alive; then
  old="$(read_pidfile "$WATCHDOG_PIDFILE")"
  if [ "$old" != "$$" ]; then
    log "replacing running watchdog (pid $old)"
    stop_pid "$old" 5
  fi
fi
echo "$$" >"$WATCHDOG_PIDFILE"
cleanup() {
  if [ "$(read_pidfile "$WATCHDOG_PIDFILE" 2>/dev/null || true)" = "$$" ]; then
    rm -f "$WATCHDOG_PIDFILE"
  fi
}
trap cleanup EXIT
SLEEP_PID=""
trap 'log "terminated"; [ -n "$SLEEP_PID" ] && kill "$SLEEP_PID" 2>/dev/null; exit 0' TERM INT

# ---- probes ---------------------------------------------------------------
# Each probe returns 0 when the server is processing at least one request.
probe_slots() {
  local body
  body="$(curl -s -f --max-time 10 -H "Authorization: Bearer $WATCH_KEY" "$1" 2>/dev/null)" || return 1
  # Prompt text inside the JSON has its quotes escaped (\"), so this can only
  # match the real field.
  printf '%s' "$body" | grep -Eq '"is_processing"[[:space:]]*:[[:space:]]*true'
}

probe_metrics() {
  local body
  body="$(curl -s -f --max-time 10 -H "Authorization: Bearer $WATCH_KEY" "$1" 2>/dev/null)" || return 1
  printf '%s\n' "$body" | awk -v re="^(${BUSY_METRICS})\$" '
    /^#/ { next }
    NF >= 2 {
      name = $0
      sub(/[{ ].*/, "", name)
      if (name ~ re && ($NF + 0) > 0) found = 1
    }
    END { exit found ? 0 : 1 }'
}

any_busy() {
  local url
  for url in $WATCH_URLS; do
    if "probe_$MODE" "$url"; then
      return 0
    fi
  done
  return 1
}

stop_instance() {
  local out rc
  if [ "$DRY_RUN" = "1" ]; then
    log "DRY-RUN: would run: vast stop instance $VAST_ID"
    return 0
  fi
  log "running: vast stop instance $VAST_ID"
  out="$(VAST_API_KEY="$VAST_API_KEY" "$VAST_BIN" stop instance "$VAST_ID" --api-key "$VAST_API_KEY" 2>&1)"
  rc=$?
  log "vast CLI exit=$rc output: $(printf '%s' "$out" | tr '\n' ' ')"
  [ "$rc" -eq 0 ] || return 1
  # The CLI can exit 0 while reporting an API failure in its output.
  if printf '%s' "$out" | grep -Eqi 'fail|error|unauthori|invalid|denied|not found'; then
    return 1
  fi
  return 0
}

# ---- main loop ------------------------------------------------------------
log "started: mode=$MODE idle_limit=${IDLE_LIMIT_S}s interval=${INTERVAL}s instance=${VAST_ID:-n/a}$([ "$DRY_RUN" = "1" ] && echo ' DRY-RUN')"
last_active=$(( $(date +%s) + GRACE_S ))
paused=0
while :; do
  now="$(date +%s)"
  if [ -e "$DISABLE_FILE" ]; then
    if [ "$paused" = "0" ]; then
      log "paused: $DISABLE_FILE exists (remove it to resume; THE INSTANCE WILL NOT AUTO-STOP while paused)"
      paused=1
    fi
    last_active="$now"
  else
    if [ "$paused" = "1" ]; then
      log "resumed: idle timer restarted"
      paused=0
    fi
    if any_busy; then
      last_active="$now"
      log "active: request in progress"
    else
      idle=$((now - last_active))
      [ "$idle" -ge 0 ] || idle=0
      log "idle ${idle}s / ${IDLE_LIMIT_S}s"
      if [ "$idle" -ge "$IDLE_LIMIT_S" ]; then
        log "idle limit reached"
        if stop_instance; then
          log "stop requested; watchdog exiting"
          exit 0
        fi
        log "ERROR: stopping the instance FAILED; retrying in ${INTERVAL}s. Stop it by hand in the Vast console if this repeats."
      fi
    fi
  fi
  # Sleep in the background so SIGTERM is handled immediately.
  sleep "$INTERVAL" &
  SLEEP_PID=$!
  wait "$SLEEP_PID"
done
