#!/usr/bin/env bash
# Foundry heavy tier: idle watchdog for the heavy instance.
#
# Stops the Vast.ai instance it runs on when nobody is using the model server.
# Adapted from pod/watchdog.sh for a box with ONE model server on port 8000.
# This file is self-contained on purpose: copy this one file to the heavy
# instance (heavy/install-watchdog.sh does it) and it needs nothing else from
# the repo.
#
# Every CHECK_INTERVAL (60s) it asks the server whether a request is being
# processed. Any activity resets the idle timer. Once the timer reaches
# IDLE_LIMIT (25 min) it runs `vast stop instance <this instance>` and exits.
#
#   heavy-watchdog.sh            run in the foreground
#   heavy-watchdog.sh --daemon   start it in the background and return
#                                (replaces a watchdog that is already running)
#   heavy-watchdog.sh --check    verify it could stop the instance and that it
#                                can see the server's activity, then exit
#   heavy-watchdog.sh --status   one line: running or not, idle time so far
#   heavy-watchdog.sh --stop     stop the watchdog (NOT the instance)
#
# Settings: environment variables, or KEY=VALUE lines in heavy-watchdog.env
# next to this script (the environment wins over the file).
#   IDLE_LIMIT             idle time before stopping: 1500, 120s, 25m, 1h (default 25m)
#   CHECK_INTERVAL         seconds between checks                         (default 60)
#   WATCHDOG_BOOT_GRACE    extra time before the idle timer starts, for a
#                          slow model load                                (default 0)
#   HEAVY_PORT             port of the model server on this box           (default 8000)
#   HEAVY_KEY              the server's API key, if it requires one
#   HEAVY_WATCH_MODE       how activity is detected                       (default slots)
#                            slots    llama-server's /slots endpoint
#                            metrics  a Prometheus /metrics endpoint
#                            gpu      GPU utilization from nvidia-smi
#   HEAVY_WATCH_URL        default http://127.0.0.1:$HEAVY_PORT/slots (or /metrics)
#   HEAVY_BUSY_METRICS     metrics mode: gauges that mean "busy" when above 0,
#                          separated by |
#   HEAVY_GPU_BUSY_PERCENT gpu mode: busy at or above this utilization    (default 10)
#   HEAVY_ID               instance id, used only if the instance cannot
#                          identify itself (it normally can: CONTAINER_ID)
#   VAST_API_KEY           default: the instance's own CONTAINER_API_KEY
#   WATCHDOG_DRY_RUN=1     log instead of stopping (for testing)
#
# Pause:  touch /workspace/DISABLE_WATCHDOG     Resume: rm /workspace/DISABLE_WATCHDOG
# While paused the idle timer is held at zero, so resuming never stops the
# instance immediately.
#
# A server that is down, still loading, or whose activity cannot be read
# counts as idle. That is deliberate: a crashed server, or a watchdog that
# cannot see the server, must not keep a paid instance alive.
#
# Log (with --daemon): /workspace/logs/heavy-watchdog.log

set -uo pipefail

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
SELF_DIR="$(dirname "$SELF")"

log()  { printf '%s [heavy-watchdog] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
warn() { log "WARN: $*" >&2; }
die()  { log "ERROR: $*" >&2; exit 1; }

# KEY=VALUE lines; '#' comments; optional quotes; CRLF tolerated; values
# already in the environment win; an unfilled ${PLACEHOLDER} counts as not set.
load_env() {
  local file="$1" line key val
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    val="${line#*=}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    val="${val#"${val%%[![:space:]]*}"}"
    val="${val%"${val##*[![:space:]]}"}"
    case "$val" in
      \"*\") val="${val#\"}"; val="${val%\"}" ;;
      \'*\') val="${val#\'}"; val="${val%\'}" ;;
    esac
    case "$val" in '${'*'}') continue ;; esac
    if [ -z "${!key+x}" ]; then
      export "$key=$val"
    fi
  done <"$file"
}

# parse_duration 120 | 120s | 25m | 1h  -> seconds on stdout
parse_duration() {
  local v="$1" n
  case "$v" in
    *s) n="${v%s}" ;;
    *m) n="${v%m}"; [[ "$n" =~ ^[0-9]+$ ]] && n=$((n * 60)) ;;
    *h) n="${v%h}"; [[ "$n" =~ ^[0-9]+$ ]] && n=$((n * 3600)) ;;
    *)  n="$v" ;;
  esac
  [[ "$n" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$n"
}

pid_cmdline() {
  if [ -r "/proc/$1/cmdline" ]; then
    tr '\0' ' ' <"/proc/$1/cmdline"
  else
    ps -p "$1" -o args= 2>/dev/null
  fi
}

read_pidfile() {
  local pid=""
  [ -f "$1" ] || return 1
  IFS= read -r pid <"$1" || true
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$pid"
}

# Vast sets CONTAINER_ID / CONTAINER_API_KEY in the container's init
# environment; SSH sessions do not inherit them, hence /proc/1.
pid1_env() {
  [ -r /proc/1/environ ] || return 1
  tr '\0' '\n' </proc/1/environ 2>/dev/null | sed -n "s/^$1=//p" | head -n 1
}

find_vast() {
  local c
  for c in "${VAST_BIN:-}" /workspace/venv/bin/vastai vastai vast; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1; then
      command -v "$c"
      return 0
    fi
  done
  return 1
}

load_env "${HEAVY_WATCHDOG_ENV:-$SELF_DIR/heavy-watchdog.env}"

WORKSPACE="${WORKSPACE:-/workspace}"
RUN_DIR="${HEAVY_RUN_DIR:-$WORKSPACE/run}"
LOG_FILE="${HEAVY_WATCHDOG_LOG:-$WORKSPACE/logs/heavy-watchdog.log}"
PIDFILE="$RUN_DIR/heavy-watchdog.pid"
STATUSFILE="$RUN_DIR/heavy-watchdog.status"
DISABLE_FILE="$WORKSPACE/DISABLE_WATCHDOG"

watchdog_pid() {
  local pid
  pid="$(read_pidfile "$PIDFILE")" || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  pid_cmdline "$pid" | grep -qF -- "heavy-watchdog" || return 1
  printf '%s\n' "$pid"
}

stop_watchdog() {
  local pid i=0
  pid="$(watchdog_pid)" || return 1
  [ "$pid" != "$$" ] || return 1
  kill -TERM "$pid" 2>/dev/null || return 0
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$i" -ge 5 ]; then
      kill -KILL "$pid" 2>/dev/null || true
      break
    fi
    sleep 1
    i=$((i + 1))
  done
  return 0
}

ACTION=run
for arg in "$@"; do
  case "$arg" in
    --daemon) ACTION=daemon ;;
    --check)  ACTION=check ;;
    --status) ACTION=status ;;
    --stop)   ACTION=stop ;;
    --foreground) ACTION=run ;;
    -h|--help) sed -n '2,49p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $arg (try --help)" ;;
  esac
done

# ---- --status / --stop: need no configuration -------------------------------
if [ "$ACTION" = "status" ]; then
  if pid="$(watchdog_pid)"; then
    detail=""
    [ -r "$STATUSFILE" ] && IFS= read -r detail <"$STATUSFILE"
    echo "watchdog: running (pid $pid)${detail:+ - $detail}"
    exit 0
  fi
  echo "watchdog: NOT RUNNING - this instance will not stop itself when idle"
  exit 1
fi
if [ "$ACTION" = "stop" ]; then
  if stop_watchdog; then
    log "watchdog stopped. THE INSTANCE WILL NOT AUTO-STOP until it is started again (--daemon)."
  else
    log "watchdog was not running"
  fi
  rm -f "$PIDFILE" "$STATUSFILE"
  exit 0
fi

# ---- configuration -----------------------------------------------------------
IDLE_LIMIT_RAW="${IDLE_LIMIT:-25m}"
IDLE_LIMIT_S="$(parse_duration "$IDLE_LIMIT_RAW")" || die "IDLE_LIMIT='$IDLE_LIMIT_RAW' is not a duration (examples: 1500, 120s, 25m)"
[ "$IDLE_LIMIT_S" -gt 0 ] || die "IDLE_LIMIT must be greater than zero"
INTERVAL="$(parse_duration "${CHECK_INTERVAL:-60}")" || die "CHECK_INTERVAL='${CHECK_INTERVAL:-}' is not a duration"
[ "$INTERVAL" -gt 0 ] || INTERVAL=60
[ "$INTERVAL" -le "$IDLE_LIMIT_S" ] || INTERVAL="$IDLE_LIMIT_S"
GRACE_S="$(parse_duration "${WATCHDOG_BOOT_GRACE:-0}")" || die "WATCHDOG_BOOT_GRACE='${WATCHDOG_BOOT_GRACE:-}' is not a duration"

PORT="${HEAVY_PORT:-8000}"
[[ "$PORT" =~ ^[0-9]+$ ]] || die "HEAVY_PORT='$PORT' is not a port number"
MODE="${HEAVY_WATCH_MODE:-slots}"
KEY="${HEAVY_KEY:-}"
DRY_RUN="${WATCHDOG_DRY_RUN:-0}"
BUSY_METRICS="${HEAVY_BUSY_METRICS:-llamacpp:requests_processing|llamacpp:requests_deferred|vllm:num_requests_running|vllm:num_requests_waiting|sglang:num_running_reqs|sglang:num_queue_reqs}"
GPU_BUSY="${HEAVY_GPU_BUSY_PERCENT:-10}"
[[ "$GPU_BUSY" =~ ^[0-9]+$ ]] || die "HEAVY_GPU_BUSY_PERCENT='$GPU_BUSY' is not a number"
API_URL="${VAST_API_URL:-https://console.vast.ai/api/v0}"

case "$MODE" in
  slots)   WATCH_URL="${HEAVY_WATCH_URL:-http://127.0.0.1:$PORT/slots}" ;;
  metrics) WATCH_URL="${HEAVY_WATCH_URL:-http://127.0.0.1:$PORT/metrics}" ;;
  gpu)     WATCH_URL="" ;;
  *) die "HEAVY_WATCH_MODE must be 'slots', 'metrics' or 'gpu' (got '$MODE')" ;;
esac

# Instance identity. A watchdog must only ever stop the instance it runs on,
# so the id Vast injected into this container wins over HEAVY_ID from a file,
# which may have been copied from another machine.
OWN_ID="${CONTAINER_ID:-}"
[ -n "$OWN_ID" ] || OWN_ID="$(pid1_env CONTAINER_ID || true)"
if [ -z "$OWN_ID" ] && [ -r "$HOME/.vast_containerlabel" ]; then
  OWN_ID="$(sed -n 's/^C\.\([0-9][0-9]*\)$/\1/p' "$HOME/.vast_containerlabel" | head -n 1)"
fi
if [ -n "$OWN_ID" ]; then
  if [ -n "${HEAVY_ID:-}" ] && [ "$HEAVY_ID" != "$OWN_ID" ]; then
    warn "HEAVY_ID=$HEAVY_ID is not this instance ($OWN_ID); using $OWN_ID"
  fi
  INSTANCE_ID="$OWN_ID"
else
  INSTANCE_ID="${HEAVY_ID:-}"
fi
API_KEY="${VAST_API_KEY:-${CONTAINER_API_KEY:-}}"
[ -n "$API_KEY" ] || API_KEY="$(pid1_env CONTAINER_API_KEY || true)"
VAST_CLI="$(find_vast || true)"

preflight() {
  local ok=0
  if [ "$MODE" != "gpu" ] && ! command -v curl >/dev/null 2>&1; then
    log "ERROR: curl not found (needed to ask the model server)" >&2
    ok=1
  fi
  if [ "$MODE" = "gpu" ] && ! command -v nvidia-smi >/dev/null 2>&1; then
    log "ERROR: nvidia-smi not found (needed for HEAVY_WATCH_MODE=gpu)" >&2
    ok=1
  fi
  if [ "$DRY_RUN" != "1" ]; then
    if [ -z "$VAST_CLI" ] && ! command -v curl >/dev/null 2>&1; then
      log "ERROR: neither the vast CLI nor curl is installed; cannot stop the instance" >&2
      ok=1
    fi
    if [ -z "$INSTANCE_ID" ]; then
      log "ERROR: instance id unknown - set HEAVY_ID in heavy-watchdog.env" >&2
      ok=1
    elif ! [[ "$INSTANCE_ID" =~ ^[0-9]+$ ]]; then
      log "ERROR: instance id '$INSTANCE_ID' is not a number" >&2
      ok=1
    fi
    if [ -z "$API_KEY" ]; then
      log "ERROR: no Vast API key - set VAST_API_KEY in heavy-watchdog.env" >&2
      ok=1
    fi
  fi
  return "$ok"
}

# ---- probes -------------------------------------------------------------------
# fetch URL : body in FETCH_BODY, HTTP status in FETCH_CODE (000 = no answer).
# (Variables, not stdout: a $(...) would run it in a subshell and lose them.)
FETCH_CODE=000
FETCH_BODY=""
fetch() {
  local out
  if [ -n "$KEY" ]; then
    out="$(curl -s --max-time 10 -w '\n%{http_code}' -H "Authorization: Bearer $KEY" "$1" 2>/dev/null)" || true
  else
    out="$(curl -s --max-time 10 -w '\n%{http_code}' "$1" 2>/dev/null)" || true
  fi
  FETCH_CODE="${out##*$'\n'}"
  [[ "$FETCH_CODE" =~ ^[0-9]{3}$ ]] || FETCH_CODE=000
  FETCH_BODY="${out%$'\n'*}"
}

# Each probe returns 0 when the server is processing at least one request,
# 1 when it is idle, 2 when activity could not be read at all. PROBE_NOTE
# says what was seen.
PROBE_NOTE=""
probe_slots() {
  local body
  fetch "$WATCH_URL"
  body="$FETCH_BODY"
  if [ "$FETCH_CODE" != "200" ]; then
    PROBE_NOTE="$WATCH_URL answered HTTP $FETCH_CODE"
    return 2
  fi
  if ! printf '%s' "$body" | grep -q '"is_processing"'; then
    PROBE_NOTE="$WATCH_URL answered, but not with llama-server slot data"
    return 2
  fi
  PROBE_NOTE="slots readable"
  # Prompt text inside the JSON has its quotes escaped (\"), so this can only
  # match the real field.
  printf '%s' "$body" | grep -Eq '"is_processing"[[:space:]]*:[[:space:]]*true'
}

probe_metrics() {
  local body
  fetch "$WATCH_URL"
  body="$FETCH_BODY"
  if [ "$FETCH_CODE" != "200" ]; then
    PROBE_NOTE="$WATCH_URL answered HTTP $FETCH_CODE"
    return 2
  fi
  if ! printf '%s\n' "$body" | grep -Eq "^(${BUSY_METRICS})([{ ]|\$)"; then
    PROBE_NOTE="$WATCH_URL has none of the gauges in HEAVY_BUSY_METRICS"
    return 2
  fi
  PROBE_NOTE="metrics readable"
  printf '%s\n' "$body" | awk -v re="^(${BUSY_METRICS})\$" '
    /^#/ { next }
    NF >= 2 {
      name = $0
      sub(/[{ ].*/, "", name)
      if (name ~ re && ($NF + 0) > 0) found = 1
    }
    END { exit found ? 0 : 1 }'
}

probe_gpu() {
  local out top
  out="$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null)" || {
    PROBE_NOTE="nvidia-smi failed"
    return 2
  }
  top="$(printf '%s\n' "$out" | tr -d ' %' | grep -E '^[0-9]+$' | sort -n | tail -n 1)"
  if [ -z "$top" ]; then
    PROBE_NOTE="nvidia-smi printed no utilization"
    return 2
  fi
  PROBE_NOTE="gpu utilization ${top}%"
  [ "$top" -ge "$GPU_BUSY" ]
}

stop_instance() {
  local out rc
  if [ "$DRY_RUN" = "1" ]; then
    log "DRY-RUN: would run: vast stop instance $INSTANCE_ID"
    return 0
  fi
  if [ -n "$VAST_CLI" ]; then
    log "running: vast stop instance $INSTANCE_ID"
    out="$(VAST_API_KEY="$API_KEY" "$VAST_CLI" stop instance "$INSTANCE_ID" --api-key "$API_KEY" 2>&1)"
    rc=$?
    log "vast CLI exit=$rc output: $(printf '%s' "$out" | tr '\n' ' ')"
    # The CLI can exit 0 while reporting an API failure in its output.
    if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -Eqi 'fail|error|unauthori|invalid|denied|not found'; then
      return 0
    fi
    log "the vast CLI did not stop it; trying the Vast API directly"
  else
    log "vast CLI not installed; stopping instance $INSTANCE_ID through the Vast API"
  fi
  command -v curl >/dev/null 2>&1 || return 1
  # Same request the CLI sends: PUT /instances/<id>/ {"state": "stopped"}
  out="$(curl -s --max-time 30 -X PUT \
           -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' \
           -d '{"state": "stopped"}' "$API_URL/instances/$INSTANCE_ID/" 2>&1)"
  rc=$?
  log "Vast API exit=$rc answer: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"
  [ "$rc" -eq 0 ] || return 1
  printf '%s' "$out" | grep -Eq '"success"[[:space:]]*:[[:space:]]*true'
}

describe() {
  echo "mode=$MODE${WATCH_URL:+ url=$WATCH_URL} idle_limit=${IDLE_LIMIT_S}s interval=${INTERVAL}s boot_grace=${GRACE_S}s instance=${INSTANCE_ID:-n/a} stop_with=$([ -n "$VAST_CLI" ] && echo "$VAST_CLI" || echo 'Vast API (curl)')$([ "$DRY_RUN" = "1" ] && echo ' DRY-RUN')"
}

if ! preflight; then
  die "watchdog cannot stop this instance; refusing to run (idle auto-stop is mandatory)"
fi

# ---- --check --------------------------------------------------------------------
if [ "$ACTION" = "check" ]; then
  log "ok: can stop the instance: $(describe)"
  "probe_$MODE"
  rc=$?
  case "$rc" in
    0) log "ok: can see the server's activity ($PROBE_NOTE; a request is in progress right now)" ;;
    1) log "ok: can see the server's activity ($PROBE_NOTE; idle right now)" ;;
    *) log "PROBLEM: cannot see the server's activity: $PROBE_NOTE."
       log "  If the model server is still loading or stopped, start it and run --check again."
       log "  If it is running: with this setting the instance would stop after ${IDLE_LIMIT_S}s even"
       log "  while in use. Fix HEAVY_KEY / HEAVY_PORT, or choose another HEAVY_WATCH_MODE"
       log "  (metrics, gpu) in heavy-watchdog.env."
       exit 1 ;;
  esac
  exit 0
fi

# ---- --daemon -------------------------------------------------------------------
if [ "$ACTION" = "daemon" ]; then
  mkdir -p "$RUN_DIR" "$(dirname "$LOG_FILE")"
  # Keep the log from growing without bound: one previous generation.
  if [ -f "$LOG_FILE" ] && [ "$(wc -c <"$LOG_FILE" | tr -d ' ')" -gt 5242880 ]; then
    mv -f "$LOG_FILE" "$LOG_FILE.1"
  fi
  if command -v setsid >/dev/null 2>&1; then
    setsid nohup bash "$SELF" --foreground >>"$LOG_FILE" 2>&1 </dev/null &
  else
    nohup bash "$SELF" --foreground >>"$LOG_FILE" 2>&1 </dev/null &
  fi
  i=0
  while [ "$i" -lt 10 ]; do
    sleep 1
    if pid="$(watchdog_pid)"; then
      log "started in the background (pid $pid); log: $LOG_FILE"
      exit 0
    fi
    i=$((i + 1))
  done
  log "ERROR: the watchdog did not stay up; last lines of $LOG_FILE:" >&2
  tail -n 5 "$LOG_FILE" >&2 2>/dev/null || true
  exit 1
fi

# ---- single instance: the newest watchdog takes over -----------------------------
mkdir -p "$RUN_DIR"
if old="$(watchdog_pid)" && [ "$old" != "$$" ]; then
  log "replacing running watchdog (pid $old)"
  stop_watchdog || true
fi
echo "$$" >"$PIDFILE"
cleanup() {
  if [ "$(read_pidfile "$PIDFILE" 2>/dev/null || true)" = "$$" ]; then
    rm -f "$PIDFILE" "$STATUSFILE"
  fi
}
trap cleanup EXIT
SLEEP_PID=""
trap 'log "terminated"; [ -n "$SLEEP_PID" ] && kill "$SLEEP_PID" 2>/dev/null; exit 0' TERM INT

set_status() { printf '%s\n' "$1" >"$STATUSFILE.tmp" 2>/dev/null && mv -f "$STATUSFILE.tmp" "$STATUSFILE" 2>/dev/null || true; }

# ---- main loop --------------------------------------------------------------------
log "started: $(describe)"
last_active=$(( $(date +%s) + GRACE_S ))
paused=0
blind_note=""
while :; do
  now="$(date +%s)"
  if [ -e "$DISABLE_FILE" ]; then
    if [ "$paused" = "0" ]; then
      log "paused: $DISABLE_FILE exists (remove it to resume; THE INSTANCE WILL NOT AUTO-STOP while paused)"
      paused=1
    fi
    last_active="$now"
    set_status "PAUSED ($DISABLE_FILE exists): will not stop the instance"
  else
    if [ "$paused" = "1" ]; then
      log "resumed: idle timer restarted"
      paused=0
    fi
    "probe_$MODE"
    rc=$?
    if [ "$rc" -eq 0 ]; then
      last_active="$now"
      blind_note=""
      log "active: request in progress"
      set_status "active"
    else
      idle=$((now - last_active))
      [ "$idle" -ge 0 ] || idle=0
      if [ "$rc" -eq 2 ]; then
        # Say why once per cause, then count it as idle like everything else.
        if [ "$PROBE_NOTE" != "$blind_note" ]; then
          log "WARN: cannot see the server's activity ($PROBE_NOTE); counting it as idle"
          blind_note="$PROBE_NOTE"
        fi
        set_status "idle ${idle}s of ${IDLE_LIMIT_S}s (cannot see the server: $PROBE_NOTE)"
      else
        blind_note=""
        set_status "idle ${idle}s of ${IDLE_LIMIT_S}s"
      fi
      log "idle ${idle}s / ${IDLE_LIMIT_S}s"
      if [ "$idle" -ge "$IDLE_LIMIT_S" ]; then
        log "idle limit reached"
        if stop_instance; then
          log "stop requested; watchdog exiting"
          exit 0
        fi
        log "ERROR: stopping the instance FAILED; retrying in ${INTERVAL}s. Stop it by hand in the Vast console if this repeats."
        set_status "idle ${idle}s of ${IDLE_LIMIT_S}s - STOPPING THE INSTANCE FAILED, stop it in the Vast console"
      fi
    fi
  fi
  # Sleep in the background so SIGTERM is handled immediately.
  sleep "$INTERVAL" &
  SLEEP_PID=$!
  wait "$SLEEP_PID"
done
