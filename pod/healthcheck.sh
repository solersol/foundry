#!/usr/bin/env bash
# Foundry: report the health of the three llama-servers and the watchdog.
#
#   pod/healthcheck.sh
#
# Exit code 0 when all three servers answer /health with 200, otherwise 1.
# (/health needs no API key.)

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=health
load_env

case "${1:-}" in
  -h|--help) sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac

command -v curl >/dev/null 2>&1 || die "curl not found - run pod/bootstrap.sh"

healthy=0
total=0
printf '%-7s %-5s %-12s %-10s %s\n' ROLE PORT PROCESS HEALTH CONTEXT
for role in $ROLES; do
  total=$((total + 1))
  port="$(role_port "$role")"
  if role_alive "$role"; then
    proc="pid $(read_pidfile "$(role_pidfile "$role")")"
  else
    proc="not running"
  fi
  code="$(http_code "http://127.0.0.1:$port/health" 5)"
  case "$code" in
    200) status="ok"; healthy=$((healthy + 1)) ;;
    503) status="loading" ;;
    000) status="DOWN" ;;
    *)   status="HTTP $code" ;;
  esac
  # Per-request context as the server itself reports it (/props), falling
  # back to the arithmetic from the launch settings.
  ctxinfo="-"
  if [ "$code" = "200" ]; then
    props="$(curl -s --max-time 5 -H "Authorization: Bearer ${POD_KEY:-}" "http://127.0.0.1:$port/props" 2>/dev/null || true)"
    nctx="$(printf '%s' "$props" | grep -o '"n_ctx"[[:space:]]*:[[:space:]]*[0-9][0-9]*' | head -n 1 | grep -o '[0-9][0-9]*$' || true)"
    slots="$(printf '%s' "$props" | grep -o '"total_slots"[[:space:]]*:[[:space:]]*[0-9][0-9]*' | head -n 1 | grep -o '[0-9][0-9]*$' || true)"
    if [ -n "$nctx" ]; then
      ctxinfo="$nctx tokens per request${slots:+, $slots slots}"
    elif [ -r "$RUN_DIR/$role.ctx" ]; then
      ctx="$(cat "$RUN_DIR/$role.ctx")"
      np="$(role_np "$role")"
      if [[ "$ctx" =~ ^[0-9]+$ ]] && [[ "$np" =~ ^[1-9][0-9]*$ ]]; then
        ctxinfo="$((ctx / np)) tokens per request, $np slots (from -c $ctx)"
      fi
    fi
  fi
  printf '%-7s %-5s %-12s %-10s %s\n' "$role" "$port" "$proc" "$status" "$ctxinfo"
done

if [ -e "$DISABLE_FILE" ]; then
  wd="PAUSED ($DISABLE_FILE exists - instance will not auto-stop)"
elif watchdog_alive; then
  wd="running (pid $(read_pidfile "$WATCHDOG_PIDFILE"))"
  last="$(tail -n 1 "$LOG_DIR/watchdog.log" 2>/dev/null | sed 's/^[^]]*] //')"
  [ -n "$last" ] && wd="$wd - $last"
else
  wd="NOT RUNNING (instance will not auto-stop; run pod/start-servers.sh)"
fi
echo "watchdog: $wd"

if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader 2>/dev/null \
    | sed 's/^/gpu memory: /' || true
fi

echo
if [ "$healthy" -eq "$total" ]; then
  echo "RESULT: $healthy/$total servers healthy"
  exit 0
fi
echo "RESULT: $healthy/$total servers healthy - logs are in $LOG_DIR/"
exit 1
