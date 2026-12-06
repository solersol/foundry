#!/usr/bin/env bash
# Foundry: start the watchdog and the three llama-servers (brain/vision/fast).
#
# Idempotent: servers that are already running are left alone, so this is safe
# to re-run at any time and is the one command to run after `vast start`.
#
#   pod/start-servers.sh
#
# Servers bind 127.0.0.1 only (8001 brain, 8002 vision, 8003 fast) and are
# loaded one at a time. If a server runs out of GPU memory while loading, its
# context size (-c) is halved and it is retried.
#
# Settings (environment or .env), all optional except POD_KEY:
#   POD_KEY                               API key the servers require
#   BRAIN_CTX / VISION_CTX / FAST_CTX     total context (-c): 131072 / 65536 / 65536
#   BRAIN_NP  / VISION_NP  / FAST_NP      parallel slots (-np): 4 / 2 / 2
#   BRAIN_EXTRA_ARGS / VISION_EXTRA_ARGS / FAST_EXTRA_ARGS   extra llama-server flags
#   MIN_CTX                               stop halving below this (default 8192)
#   LOAD_TIMEOUT                          seconds to wait for a model to load (default 900)

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=start
load_env

case "${1:-}" in
  -h|--help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) die "unknown argument: $1 (try --help)" ;;
esac

POD_DIR="$FOUNDRY_ROOT/pod"
LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-$BIN_DIR/llama-server}"
MIN_CTX="${MIN_CTX:-8192}"
LOAD_TIMEOUT="${LOAD_TIMEOUT:-900}"
OOM_PATTERN='out of memory|cudaMalloc failed|failed to allocate|unable to allocate|allocating .* failed|failed to create context|failed to initialize the context'

# ---- preflight (fail before anything is started) ---------------------------
require_vars POD_KEY
[ -x "$LLAMA_SERVER_BIN" ] || die "$LLAMA_SERVER_BIN not found - run pod/bootstrap.sh first"
command -v curl >/dev/null 2>&1 || die "curl not found - run pod/bootstrap.sh first"
mkdir -p "$LOG_DIR" "$RUN_DIR"

missing=0
for role in $ROLES; do
  if resolve_model "$role"; then
    # Stash per-role results in plain variables (bash 3 friendly).
    eval "MODEL_$role=\$MODEL_PATH"
    eval "MMPROJ_$role=\$MMPROJ_PATH"
  else
    missing=1
  fi
done
[ "$missing" = "0" ] || die "expected model file(s) missing - nothing was started. Place the files and re-run."

# Idle auto-stop is mandatory: refuse to start GPU servers we could not stop.
if ! bash "$POD_DIR/watchdog.sh" --check; then
  die "watchdog preflight failed - nothing was started. Fix the settings above and re-run."
fi

# ---- helpers ---------------------------------------------------------------
launch() { # role ctx
  local role="$1" ctx="$2" port np model mmproj logf pidfile up var extra
  port="$(role_port "$role")"
  np="$(role_np "$role")"
  logf="$(role_logfile "$role")"
  pidfile="$(role_pidfile "$role")"
  eval "model=\$MODEL_$role"
  eval "mmproj=\$MMPROJ_$role"
  up="$(role_upper "$role")"
  var="${up}_EXTRA_ARGS"
  extra="${!var:-}"

  local cmd
  cmd=("$LLAMA_SERVER_BIN"
       -m "$model"
       --alias "$role"
       --host 127.0.0.1 --port "$port"
       -c "$ctx" -np "$np"
       -ngl 999
       --flash-attn on
       --cache-type-k q8_0 --cache-type-v q8_0
       --jinja
       --slots
       --api-key "$POD_KEY")
  if [ -n "$mmproj" ]; then
    cmd+=(--mmproj "$mmproj")
  fi
  if [ -n "$extra" ]; then
    # shellcheck disable=SC2206
    cmd+=($extra)
  fi

  # Keep the previous run's log for post-mortems; start each attempt clean so
  # the OOM check only ever sees this attempt.
  [ -f "$logf" ] && mv -f "$logf" "$logf.prev"
  log "[$role] starting on 127.0.0.1:$port  -c $ctx -np $np ($((ctx / np)) tokens per request)  model=$(basename "$model")"
  if command -v setsid >/dev/null 2>&1; then
    HF_HUB_OFFLINE=1 nohup setsid "${cmd[@]}" >"$logf" 2>&1 </dev/null &
  else
    HF_HUB_OFFLINE=1 nohup "${cmd[@]}" >"$logf" 2>&1 </dev/null &
  fi
  echo "$!" >"$pidfile"
  disown 2>/dev/null || true
  # With setsid the recorded PID may be a short-lived parent; re-resolve it.
  sleep 1
  if ! role_alive "$role"; then
    local real
    real="$(pgrep -f -- "--alias $role --host 127.0.0.1 --port $port " 2>/dev/null | head -n 1 || true)"
    [ -n "$real" ] && echo "$real" >"$pidfile"
  fi
}

# wait_ready role -> 0 healthy, 1 process died, 2 timed out
wait_ready() {
  local role="$1" port waited=0 code
  port="$(role_port "$role")"
  while [ "$waited" -lt "$LOAD_TIMEOUT" ]; do
    code="$(http_code "http://127.0.0.1:$port/health" 3)"
    [ "$code" = "200" ] && return 0
    role_alive "$role" || return 1
    sleep 2
    waited=$((waited + 2))
    if [ $((waited % 30)) -eq 0 ]; then
      log "[$role] still loading (${waited}s)"
    fi
  done
  return 2
}

start_role() {
  local role="$1" port ctx rc logf
  port="$(role_port "$role")"
  ctx="$(role_ctx "$role")"
  logf="$(role_logfile "$role")"
  [[ "$ctx" =~ ^[0-9]+$ ]] || die "[$role] context size '$ctx' is not a number"

  if role_alive "$role"; then
    if [ "$(http_code "http://127.0.0.1:$port/health" 3)" = "200" ]; then
      log "[$role] already running and healthy (pid $(read_pidfile "$(role_pidfile "$role")")) - leaving it"
      return 0
    fi
    log "[$role] already running but not ready yet; waiting"
    wait_ready "$role"
    rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 2 ] && die "[$role] did not become healthy within ${LOAD_TIMEOUT}s; see $logf"
    log "[$role] the existing process exited; starting a fresh one"
  elif [ "$(http_code "http://127.0.0.1:$port/health" 3)" != "000" ]; then
    die "[$role] port $port is already answering but is not a server this script tracks. Run pod/stop-servers.sh, then re-run."
  fi
  rm -f "$(role_pidfile "$role")"

  while :; do
    launch "$role" "$ctx"
    wait_ready "$role"
    rc=$?
    if [ "$rc" -eq 0 ]; then
      echo "$ctx" >"$RUN_DIR/$role.ctx"
      log "[$role] healthy (pid $(read_pidfile "$(role_pidfile "$role")"))"
      if [ "$ctx" != "$(role_ctx "$role")" ]; then
        warn "[$role] running with a REDUCED context: -c $ctx instead of $(role_ctx "$role"). Set $(role_upper "$role")_CTX=$ctx in .env to skip the failed attempts next time, and tell your tools the per-request window is $((ctx / $(role_np "$role"))) tokens."
      fi
      return 0
    fi
    if [ "$rc" -eq 2 ]; then
      die "[$role] did not become healthy within ${LOAD_TIMEOUT}s; see $logf"
    fi
    rm -f "$(role_pidfile "$role")"
    if grep -Eqi "$OOM_PATTERN" "$logf" 2>/dev/null; then
      if [ $((ctx / 2)) -ge "$MIN_CTX" ]; then
        warn "[$role] out of GPU memory while loading with -c $ctx; retrying with -c $((ctx / 2))"
        ctx=$((ctx / 2))
        continue
      fi
      echo "---- last lines of $logf ----" >&2
      tail -n 20 "$logf" >&2
      die "[$role] out of GPU memory even at -c $ctx. Lower another server's context (e.g. BRAIN_CTX) in .env, or check nvidia-smi for other processes holding VRAM."
    fi
    echo "---- last lines of $logf ----" >&2
    tail -n 30 "$logf" >&2
    die "[$role] llama-server exited while loading (not an out-of-memory error); see $logf"
  done
}

# ---- one start at a time ------------------------------------------------------
# The instance's on-start script and a manual run can overlap. The second one
# waits for the first, then finds everything running and does nothing.
LOCK="$RUN_DIR/start.lock"
acquire_lock() {
  local holder waited=0
  while ! mkdir "$LOCK" 2>/dev/null; do
    holder="$(read_pidfile "$LOCK/pid" 2>/dev/null || true)"
    if [ -z "$holder" ]; then
      sleep 1   # the other run may be between mkdir and writing its pid
      holder="$(read_pidfile "$LOCK/pid" 2>/dev/null || true)"
    fi
    if [ -z "$holder" ] || ! pidfile_alive "$LOCK/pid" "start-servers.sh"; then
      rm -rf "$LOCK"   # stale lock (e.g. left over from before an instance stop)
      continue
    fi
    if [ "$waited" -eq 0 ]; then
      log "another start-servers.sh is already running (pid $holder); waiting for it to finish"
    fi
    sleep 5
    waited=$((waited + 5))
    [ "$waited" -lt $((LOAD_TIMEOUT * 4)) ] || die "gave up waiting for start-servers.sh pid $holder"
  done
  echo "$$" >"$LOCK/pid"
  trap 'rm -rf "$LOCK"' EXIT
}
acquire_lock

# ---- go --------------------------------------------------------------------
# Watchdog FIRST: if a server then fails to load, the instance still stops
# itself instead of idling (and billing) with nobody watching. Loading counts
# as idle, which is fine: three models load in far less than the idle limit.
if watchdog_alive; then
  log "watchdog already running (pid $(read_pidfile "$WATCHDOG_PIDFILE"))"
else
  nohup bash "$POD_DIR/watchdog.sh" >>"$LOG_DIR/watchdog.log" 2>&1 </dev/null &
  disown 2>/dev/null || true
  sleep 1
  if watchdog_alive; then
    log "watchdog started (pid $(read_pidfile "$WATCHDOG_PIDFILE")), log: $LOG_DIR/watchdog.log"
  else
    tail -n 5 "$LOG_DIR/watchdog.log" >&2 || true
    die "watchdog failed to start - no servers were started (idle auto-stop is mandatory). See $LOG_DIR/watchdog.log"
  fi
fi
if [ -e "$DISABLE_FILE" ]; then
  warn "$DISABLE_FILE exists: the watchdog is PAUSED and this instance will not auto-stop. Remove the file to resume."
fi

for role in $ROLES; do
  start_role "$role"
done

echo
bash "$POD_DIR/healthcheck.sh"
exit $?
