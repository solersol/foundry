#!/usr/bin/env bash
# Foundry shared helpers. Sourced by pod/*.sh and heavy/*.sh.
# Not meant to be executed directly.
#
# Kept compatible with bash 3.2+ (no associative arrays, no mapfile).

FOUNDRY_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
log()  { printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${FOUNDRY_TAG:-foundry}" "$*"; }
warn() { log "WARN: $*" >&2; }
die()  { log "ERROR: $*" >&2; exit 1; }

# --------------------------------------------------------------------------
# .env loading
#   - KEY=VALUE lines, '#' comments, optional "export ", optional quotes
#   - tolerates Windows CRLF line endings
#   - values already present in the environment WIN over the file, so
#     `IDLE_LIMIT=120s pod/watchdog.sh` overrides .env
#   - untouched placeholders such as KEY=${KEY} are treated as "not set"
# --------------------------------------------------------------------------
load_env() {
  local file="${1:-${FOUNDRY_ENV:-$FOUNDRY_ROOT/.env}}" line key val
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

# require_vars VAR... : die with one message listing every missing variable.
require_vars() {
  local v missing=""
  for v in "$@"; do
    [ -n "${!v:-}" ] || missing="$missing $v"
  done
  [ -z "$missing" ] || die "missing required setting(s):$missing  (edit ${FOUNDRY_ENV:-$FOUNDRY_ROOT/.env}; see .env.example)"
}

expand_tilde() {
  case "$1" in
    "~")   printf '%s\n' "$HOME" ;;
    "~/"*) printf '%s\n' "$HOME/${1#\~/}" ;;
    *)     printf '%s\n' "$1" ;;
  esac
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

# --------------------------------------------------------------------------
# Paths (pod side). FOUNDRY_WORKSPACE exists only so the scripts can be
# exercised off-pod; on a Vast instance it is always /workspace.
# --------------------------------------------------------------------------
WORKSPACE="${FOUNDRY_WORKSPACE:-/workspace}"
BIN_DIR="$WORKSPACE/bin"
LOG_DIR="$WORKSPACE/logs"
RUN_DIR="$WORKSPACE/run"
SRC_DIR="$WORKSPACE/src"
MODELS_DIR="$WORKSPACE/models"
POD_VENV="$WORKSPACE/venv"
DISABLE_FILE="$WORKSPACE/DISABLE_WATCHDOG"

# --------------------------------------------------------------------------
# Roles: the three llama-server instances on the 48 GB pod.
# Ports are fixed (windows/tunnel.ps1 and windows/config.yaml depend on them).
# -c is the TOTAL context, split evenly across -np slots, so the context a
# single request can use is ctx / np.
# --------------------------------------------------------------------------
ROLES="brain vision fast"

role_port() {
  case "$1" in
    brain)  echo 8001 ;;
    vision) echo 8002 ;;
    fast)   echo 8003 ;;
    *) return 1 ;;
  esac
}

role_ctx() {
  case "$1" in
    brain)  echo "${BRAIN_CTX:-131072}" ;;
    vision) echo "${VISION_CTX:-65536}" ;;
    fast)   echo "${FAST_CTX:-65536}" ;;
    *) return 1 ;;
  esac
}

role_np() {
  case "$1" in
    brain)  echo "${BRAIN_NP:-4}" ;;
    vision) echo "${VISION_NP:-2}" ;;
    fast)   echo "${FAST_NP:-2}" ;;
    *) return 1 ;;
  esac
}

role_upper() { printf '%s' "$1" | tr 'a-z' 'A-Z'; }

# --------------------------------------------------------------------------
# Model discovery (user-provided files only; nothing is ever downloaded)
# --------------------------------------------------------------------------
# largest_match DIR GLOB [EXCLUDE_GLOB]
#   sets MATCH_PATH (largest matching regular file, or "") and MATCH_COUNT.
#   Matching is case-insensitive. EXCLUDE_GLOB is matched against the
#   lower-cased basename.
largest_match() {
  local dir="$1" pat="$2" excl="${3:-}" f base sz best="" bestsz=-1 n=0
  MATCH_PATH=""
  MATCH_COUNT=0
  [ -d "$dir" ] || return 0
  shopt -s nullglob nocaseglob
  # shellcheck disable=SC2231
  for f in "$dir"/$pat; do
    [ -f "$f" ] || continue
    if [ -n "$excl" ]; then
      base="$(basename "$f" | tr 'A-Z' 'a-z')"
      # shellcheck disable=SC2254
      case "$base" in $excl) continue ;; esac
    fi
    sz="$(wc -c <"$f" | tr -d '[:space:]')"
    n=$((n + 1))
    if [ "$sz" -gt "$bestsz" ]; then
      best="$f"
      bestsz="$sz"
    fi
  done
  shopt -u nullglob nocaseglob
  MATCH_PATH="$best"
  MATCH_COUNT="$n"
}

# If the chosen file is one shard of a split GGUF (…-0000N-of-0000M.gguf),
# llama-server must be given the first shard.
first_shard() {
  local f="$1" cand
  if [[ "$f" =~ ^(.*)-[0-9]{5}-of-([0-9]{5})\.gguf$ ]]; then
    cand="${BASH_REMATCH[1]}-00001-of-${BASH_REMATCH[2]}.gguf"
    [ -f "$cand" ] && f="$cand"
  fi
  printf '%s\n' "$f"
}

# resolve_model ROLE
#   sets MODEL_PATH and (vision only) MMPROJ_PATH. Returns 1 after logging a
#   clear error when an expected file is missing.
#   Overrides: BRAIN_MODEL / VISION_MODEL / FAST_MODEL / VISION_MMPROJ.
resolve_model() {
  local role="$1" dir="$MODELS_DIR/$1" up var override rc=0
  up="$(role_upper "$role")"
  MODEL_PATH=""
  MMPROJ_PATH=""

  var="${up}_MODEL"
  override="${!var:-}"
  if [ -n "$override" ]; then
    if [ -f "$override" ]; then
      MODEL_PATH="$override"
    else
      log "ERROR: [$role] $var=$override does not exist" >&2
      rc=1
    fi
  else
    largest_match "$dir" '*Q4_K_M*.gguf' 'mmproj*'
    if [ "$MATCH_COUNT" -eq 0 ]; then
      log "ERROR: [$role] no *Q4_K_M*.gguf model file found in $dir/ - place the model there (see README, 'Provided assets')" >&2
      rc=1
    else
      MODEL_PATH="$(first_shard "$MATCH_PATH")"
      if [ "$MATCH_COUNT" -gt 1 ]; then
        warn "[$role] $MATCH_COUNT files match *Q4_K_M*.gguf in $dir/; using the largest: $(basename "$MODEL_PATH")"
      fi
    fi
  fi

  if [ "$role" = "vision" ]; then
    override="${VISION_MMPROJ:-}"
    if [ -n "$override" ]; then
      if [ -f "$override" ]; then
        MMPROJ_PATH="$override"
      else
        log "ERROR: [vision] VISION_MMPROJ=$override does not exist" >&2
        rc=1
      fi
    else
      largest_match "$dir" 'mmproj*.gguf'
      if [ "$MATCH_COUNT" -eq 0 ]; then
        log "ERROR: [vision] no mmproj*.gguf projector file found in $dir/ - the vision model needs it" >&2
        rc=1
      else
        MMPROJ_PATH="$MATCH_PATH"
        if [ "$MATCH_COUNT" -gt 1 ]; then
          warn "[vision] $MATCH_COUNT mmproj*.gguf files in $dir/; using the largest: $(basename "$MMPROJ_PATH")"
        fi
      fi
    fi
  fi
  return "$rc"
}

# --------------------------------------------------------------------------
# Process helpers. /workspace/run survives instance stop/start, so a PID file
# alone proves nothing: always confirm the PID is alive AND is our process.
# --------------------------------------------------------------------------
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

# pidfile_alive PIDFILE PATTERN : true if the recorded PID is alive and its
# command line contains PATTERN (fixed string).
pidfile_alive() {
  local pid
  pid="$(read_pidfile "$1")" || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  pid_cmdline "$pid" | grep -qF -- "$2"
}

role_pidfile() { echo "$RUN_DIR/$1.pid"; }
role_logfile() { echo "$LOG_DIR/$1.log"; }
# Trailing space so port 8001 never matches e.g. 80010.
role_pattern() { echo "--port $(role_port "$1") "; }
role_alive()   { pidfile_alive "$(role_pidfile "$1")" "$(role_pattern "$1")"; }

WATCHDOG_PIDFILE="$RUN_DIR/watchdog.pid"
watchdog_alive() { pidfile_alive "$WATCHDOG_PIDFILE" "watchdog.sh"; }

# stop_pid PID [GRACE_SECONDS] : SIGTERM, wait, then SIGKILL if still alive.
stop_pid() {
  local pid="$1" grace="${2:-30}" i=0
  kill -TERM "$pid" 2>/dev/null || return 0
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$i" -ge "$grace" ]; then
      warn "pid $pid ignored SIGTERM for ${grace}s; sending SIGKILL"
      kill -KILL "$pid" 2>/dev/null || true
      sleep 1
      break
    fi
    sleep 1
    i=$((i + 1))
  done
  return 0
}

# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
# http_code URL [TIMEOUT] : prints the status code, 000 if unreachable.
http_code() {
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time "${2:-5}" "$1" 2>/dev/null)" || true
  printf '%s\n' "${code:-000}"
}

# --------------------------------------------------------------------------
# Vast.ai CLI
# The pip package is "vastai" and installs a `vastai` command; bootstrap.sh
# also links it as `vast`. Either name works.
# --------------------------------------------------------------------------
find_vast() {
  local c
  for c in "${VAST_BIN:-}" \
           "$POD_VENV/bin/vastai" \
           "$FOUNDRY_ROOT/.venv/bin/vastai" \
           "$FOUNDRY_ROOT/.venv/Scripts/vastai.exe" \
           vastai vast; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1; then
      command -v "$c"
      return 0
    fi
  done
  return 1
}

# pid1_env VAR : value of VAR in the container's init environment. Vast sets
# CONTAINER_ID / CONTAINER_API_KEY there, but SSH sessions do not inherit them.
pid1_env() {
  [ -r /proc/1/environ ] || return 1
  tr '\0' '\n' </proc/1/environ 2>/dev/null | sed -n "s/^$1=//p" | head -n 1
}

# vast_cli ARGS... : run the Vast CLI. Uses VAST_API_KEY when set, otherwise
# whatever key was stored with `vastai set api-key`.
vast_cli() {
  if [ -n "${VAST_API_KEY:-}" ]; then
    "$VAST_BIN" "$@" --api-key "$VAST_API_KEY"
  else
    "$VAST_BIN" "$@"
  fi
}

# vast_ssh_endpoint INSTANCE_ID : sets RESOLVED_SSH_USER / RESOLVED_SSH_HOST /
# RESOLVED_SSH_PORT from `vastai ssh-url`. Needs VAST_BIN.
vast_ssh_endpoint() {
  local url rest
  url="$(vast_cli ssh-url "$1" 2>/dev/null | tr -d '[:space:]')" || return 1
  case "$url" in ssh://*@*:*) ;; *) return 1 ;; esac
  rest="${url#ssh://}"
  RESOLVED_SSH_USER="${rest%%@*}"
  rest="${rest#*@}"
  RESOLVED_SSH_HOST="${rest%:*}"
  RESOLVED_SSH_PORT="${rest##*:}"
  [[ "$RESOLVED_SSH_PORT" =~ ^[0-9]+$ ]] && [ -n "$RESOLVED_SSH_HOST" ]
}

# vast_status INSTANCE_ID : prints the instance's actual_status (running,
# loading, exited, ...) or nothing if it cannot be read.
vast_status() {
  local py
  py="$(command -v python3 || command -v python || true)"
  [ -n "$py" ] || return 0
  vast_cli show instance "$1" --raw 2>/dev/null \
    | "$py" -c 'import json,sys
try:
    d = json.load(sys.stdin)
    print(d.get("actual_status") or d.get("cur_state") or "")
except Exception:
    pass' 2>/dev/null
}
