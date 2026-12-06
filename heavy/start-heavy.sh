#!/usr/bin/env bash
# Foundry phase 2: start the heavy (4x H200) instance and connect to it.
#
# Run from a bash shell that has ssh, autossh, curl, python and the Vast CLI
# (pip install vastai). See heavy/README.md, "Where these scripts run".
#
#   heavy/start-heavy.sh
#
# Steps: `vast start instance $HEAVY_ID`  ->  wait until the instance runs  ->
# poll the model server's /health over SSH until it answers (boot takes
# 10-15 min)  ->  open a second autossh tunnel  localhost:8010 -> pod.
#
# Idempotent: safe to re-run; also the way to re-open the tunnel after the
# machine running it was restarted while the heavy pod kept running.
#
# COST GUARD: if the server is not healthy within HEAVY_BOOT_TIMEOUT, the
# instance is STOPPED again rather than left billing. Set KEEP_ON_FAILURE=1
# to leave it running for debugging.
#
# Settings (.env):
#   HEAVY_ID               Vast instance id of the heavy pod        (required)
#   VAST_API_KEY           or a key stored with `vastai set api-key`
#   HEAVY_PORT             server port on the pod                   (default 8000)
#   HEAVY_SSH_HOST/_PORT   SSH endpoint; blank = look up from Vast
#   HEAVY_SSH_USER         (default root)
#   HEAVY_SSH_KEY          private key                              (default VAST_SSH_KEY)
#   HEAVY_START_TIMEOUT    seconds for the instance to reach "running" (default 900)
#   HEAVY_BOOT_TIMEOUT     seconds for /health after that              (default 1800)

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=heavy
load_env

case "${1:-}" in
  -h|--help) sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) die "unknown argument: $1 (try --help)" ;;
esac

require_vars HEAVY_ID
[[ "$HEAVY_ID" =~ ^[0-9]+$ ]] || die "HEAVY_ID='$HEAVY_ID' is not a numeric instance id"
VAST_BIN="$(find_vast)" || die "vast CLI not found - install it: pip install vastai"
for c in autossh ssh curl; do
  command -v "$c" >/dev/null 2>&1 || die "$c not found - see heavy/README.md, 'Where these scripts run'"
done
command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1 || die "python not found - see heavy/README.md, 'Where these scripts run'"

HEAVY_PORT="${HEAVY_PORT:-8000}"
HEAVY_LOCAL_PORT=8010   # fixed: heavy/config-heavy.yaml points at it
HEAVY_SSH_USER="${HEAVY_SSH_USER:-root}"
HEAVY_SSH_KEY="$(expand_tilde "${HEAVY_SSH_KEY:-${VAST_SSH_KEY:-}}")"
[ -n "$HEAVY_SSH_KEY" ] && [ -f "$HEAVY_SSH_KEY" ] || die "SSH key not found (set HEAVY_SSH_KEY in .env to a key file this shell can read; it defaults to VAST_SSH_KEY)"
START_TIMEOUT="${HEAVY_START_TIMEOUT:-900}"
BOOT_TIMEOUT="${HEAVY_BOOT_TIMEOUT:-1800}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/foundry"
TUNNEL_PIDFILE="$STATE_DIR/heavy-tunnel.pid"
mkdir -p "$STATE_DIR"

STARTED_BY_US=0
fail() {
  log "ERROR: $*" >&2
  if [ "$STARTED_BY_US" = "1" ] && [ "${KEEP_ON_FAILURE:-0}" != "1" ]; then
    log "cost guard: stopping instance $HEAVY_ID again (set KEEP_ON_FAILURE=1 to prevent this)" >&2
    vast_cli stop instance "$HEAVY_ID" >&2 || log "ERROR: STOP FAILED - stop instance $HEAVY_ID in the Vast console NOW" >&2
  elif [ "$STARTED_BY_US" = "1" ]; then
    log "KEEP_ON_FAILURE=1: instance $HEAVY_ID is STILL RUNNING AND BILLING. Stop it with heavy/stop-heavy.sh" >&2
  fi
  exit 1
}

# ---- 1. start the instance --------------------------------------------------
status="$(vast_status "$HEAVY_ID")"
if [ "$status" = "running" ]; then
  log "instance $HEAVY_ID is already running"
else
  log "instance $HEAVY_ID status: ${status:-unknown} -> running: vast start instance $HEAVY_ID"
  out="$(vast_cli start instance "$HEAVY_ID" 2>&1)" || die "vast start failed: $out"
  log "vast: $(printf '%s' "$out" | tr '\n' ' ')"
  if printf '%s' "$out" | grep -Eqi 'fail|error|unauthori|invalid|denied|not found'; then
    die "vast start was rejected (see the line above)"
  fi
  STARTED_BY_US=1
fi

# ---- 2. wait until it is running --------------------------------------------
waited=0
while :; do
  status="$(vast_status "$HEAVY_ID")"
  [ "$status" = "running" ] && break
  if [ "$waited" -ge "$START_TIMEOUT" ]; then
    fail "instance did not reach 'running' within ${START_TIMEOUT}s (last status: ${status:-unknown}). A stopped instance's GPUs can be rented by someone else in the meantime; check the Vast console."
  fi
  if [ $((waited % 60)) -eq 0 ]; then
    log "waiting for the instance (status: ${status:-unknown}, ${waited}s)"
  fi
  sleep 15
  waited=$((waited + 15))
done
log "instance is running"

# ---- 3. SSH endpoint --------------------------------------------------------
if [ -n "${HEAVY_SSH_HOST:-}" ] && [ -n "${HEAVY_SSH_PORT:-}" ]; then
  SSH_HOST="$HEAVY_SSH_HOST"
  SSH_PORT="$HEAVY_SSH_PORT"
else
  tries=0
  until vast_ssh_endpoint "$HEAVY_ID"; do
    tries=$((tries + 1))
    [ "$tries" -lt 12 ] || fail "could not look up the SSH endpoint from Vast; set HEAVY_SSH_HOST and HEAVY_SSH_PORT in .env"
    sleep 10
  done
  SSH_HOST="$RESOLVED_SSH_HOST"
  SSH_PORT="$RESOLVED_SSH_PORT"
fi
log "SSH endpoint: $HEAVY_SSH_USER@$SSH_HOST:$SSH_PORT"

SSH_OPTS=(-o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15
          -o StrictHostKeyChecking=accept-new
          -o "UserKnownHostsFile=$HOME/.ssh/known_hosts_foundry"
          -i "$HEAVY_SSH_KEY" -p "$SSH_PORT")

# ---- 4. poll /health on the pod (over SSH; nothing is exposed publicly) ------
log "waiting for the model server on pod port $HEAVY_PORT (boot normally takes 10-15 min)"
waited=0
while :; do
  code="$(ssh "${SSH_OPTS[@]}" "$HEAVY_SSH_USER@$SSH_HOST" \
          "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:$HEAVY_PORT/health" 2>/dev/null </dev/null || true)"
  [ "$code" = "200" ] && break
  if [ "$waited" -ge "$BOOT_TIMEOUT" ]; then
    fail "model server not healthy after ${BOOT_TIMEOUT}s (last /health result: ${code:-no ssh connection}). Check the server log on the pod."
  fi
  if [ $((waited % 120)) -eq 0 ]; then
    log "still booting (${waited}s, /health: ${code:-no ssh connection yet})"
  fi
  sleep 20
  waited=$((waited + 20))
done
log "model server is healthy"

# ---- 5. tunnel: localhost:8010 -> pod:HEAVY_PORT -----------------------------
tunnel_alive() { pidfile_alive "$TUNNEL_PIDFILE" "$HEAVY_LOCAL_PORT:127.0.0.1:"; }
if tunnel_alive && [ "$(http_code "http://127.0.0.1:$HEAVY_LOCAL_PORT/health" 5)" = "200" ]; then
  log "heavy tunnel already up (pid $(read_pidfile "$TUNNEL_PIDFILE"))"
else
  if tunnel_alive; then
    log "replacing stale heavy tunnel"
    stop_pid "$(read_pidfile "$TUNNEL_PIDFILE")" 5
  fi
  rm -f "$TUNNEL_PIDFILE"
  AUTOSSH_PIDFILE="$TUNNEL_PIDFILE" AUTOSSH_GATETIME=0 AUTOSSH_POLL=60 \
    autossh -M 0 -f -N \
      -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
      "${SSH_OPTS[@]}" \
      -L "127.0.0.1:$HEAVY_LOCAL_PORT:127.0.0.1:$HEAVY_PORT" \
      "$HEAVY_SSH_USER@$SSH_HOST" || fail "autossh failed to start"
  i=0
  while [ "$(http_code "http://127.0.0.1:$HEAVY_LOCAL_PORT/health" 5)" != "200" ]; do
    i=$((i + 1))
    [ "$i" -lt 15 ] || fail "tunnel started but http://127.0.0.1:$HEAVY_LOCAL_PORT/health does not answer"
    sleep 2
  done
  log "heavy tunnel up: localhost:$HEAVY_LOCAL_PORT -> pod:$HEAVY_PORT"
fi

# ---- 6. report ----------------------------------------------------------------
echo
echo "heavy is READY at http://127.0.0.1:$HEAVY_LOCAL_PORT (direct) "
echo "To use it as model \"heavy\" through the proxy (http://localhost:4000/v1), the"
echo "entry from heavy/config-heavy.yaml must be in windows/config.yaml (heavy/README.md, step 5)."
echo
echo "This instance bills by the hour until stopped. When done:  heavy/stop-heavy.sh"
