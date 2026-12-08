#!/usr/bin/env bash
# Foundry heavy tier: install the idle watchdog ON THE HEAVY INSTANCE.
#
# Run it on the heavy instance, from the folder that holds heavy-watchdog.sh:
#
#   bash install-watchdog.sh              install (or update) and start it
#   bash install-watchdog.sh --uninstall  remove it again
#
# What it does (safe to re-run):
#   1. copies heavy-watchdog.sh to /workspace/heavy-watchdog.sh
#   2. creates /workspace/heavy-watchdog.env for its settings, if missing
#   3. makes the instance start the watchdog at every boot, by adding three
#      marked lines right at the top of each start script it finds:
#        /root/onstart.sh  and  /workspace/start-heavy.sh
#      (a copy of each file is kept next to it as <name>.before-watchdog)
#   4. checks that the watchdog can stop the instance and can see the model
#      server's activity, and starts it now
#
# Other start scripts:   bash install-watchdog.sh --hook /path/to/script
# No start script at all: bash install-watchdog.sh --no-hook   (then add the
#   line it prints to the instance's On-start Script in the Vast console)

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${WORKSPACE:-/workspace}"
TARGET="$WORKSPACE/heavy-watchdog.sh"
ENV_FILE="$WORKSPACE/heavy-watchdog.env"
BEGIN='# >>> foundry heavy watchdog >>>'
END='# <<< foundry heavy watchdog <<<'
START_LINE="bash $TARGET --daemon || echo 'WARNING: the heavy watchdog did not start - this instance will NOT stop itself when idle' >&2"

say()  { printf '[install-watchdog] %s\n' "$*"; }
warn() { printf '[install-watchdog] WARNING: %s\n' "$*" >&2; }
die()  { printf '[install-watchdog] ERROR: %s\n' "$*" >&2; exit 1; }

UNINSTALL=0
NO_HOOK=0
HOOKS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINSTALL=1 ;;
    --no-hook)   NO_HOOK=1 ;;
    --hook)      shift; [ $# -gt 0 ] || die "--hook needs a file"; HOOKS="$HOOKS
$1" ;;
    -h|--help)   sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
  shift
done
if [ -z "$HOOKS" ]; then
  HOOKS="${HEAVY_ONSTART:-/root/onstart.sh}
$WORKSPACE/start-heavy.sh"
fi

# strip_block FILE : print FILE without our marked block.
strip_block() {
  awk -v b="$BEGIN" -v e="$END" '
    $0 == b { skip = 1; next }
    $0 == e { skip = 0; next }
    !skip { print }' "$1"
}

has_block() { grep -qxF -- "$BEGIN" "$1" 2>/dev/null; }

# hook FILE : put the block right after the "#!" line (or at the very top),
# so the watchdog starts BEFORE the model server: a failed or endless model
# load must still end in an auto-stop.
hook() {
  local file="$1" tmp
  tmp="$file.tmp-watchdog.$$"
  [ -f "$file.before-watchdog" ] || cp -p "$file" "$file.before-watchdog"
  {
    if head -n 1 "$file" | grep -q '^#!'; then
      head -n 1 "$file"
      printf '%s\n%s\n%s\n' "$BEGIN" "$START_LINE" "$END"
      strip_block "$file" | tail -n +2
    else
      printf '%s\n%s\n%s\n' "$BEGIN" "$START_LINE" "$END"
      strip_block "$file"
    fi
  } >"$tmp" || { rm -f "$tmp"; return 1; }
  # Write through the existing file so its owner and mode stay as they are.
  cat "$tmp" >"$file" && rm -f "$tmp"
}

unhook() {
  local file="$1" tmp
  tmp="$file.tmp-watchdog.$$"
  strip_block "$file" >"$tmp" && cat "$tmp" >"$file" && rm -f "$tmp"
}

# ---- uninstall --------------------------------------------------------------
if [ "$UNINSTALL" = "1" ]; then
  [ -f "$TARGET" ] && bash "$TARGET" --stop || true
  printf '%s\n' "$HOOKS" | while IFS= read -r f; do
    [ -n "$f" ] && [ -f "$f" ] || continue
    if has_block "$f"; then
      unhook "$f" && say "removed the watchdog lines from $f"
    fi
  done
  rm -f "$TARGET"
  say "removed $TARGET (kept $ENV_FILE)"
  warn "this instance no longer stops itself when idle. Stop it by hand when you are done."
  exit 0
fi

# ---- 1. the script ------------------------------------------------------------
SOURCE="$HERE/heavy-watchdog.sh"
[ -f "$SOURCE" ] || die "heavy-watchdog.sh not found next to this script ($HERE)"
mkdir -p "$WORKSPACE" "$WORKSPACE/logs" "$WORKSPACE/run" || die "cannot create folders under $WORKSPACE"
if [ "$SOURCE" != "$TARGET" ]; then
  cp "$SOURCE" "$TARGET.new" && mv -f "$TARGET.new" "$TARGET" || die "cannot write $TARGET"
fi
chmod 755 "$TARGET"
say "installed $TARGET"

# ---- 2. settings file -----------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  ( umask 077
    cat >"$ENV_FILE" <<'EOF'
# Settings of the heavy idle watchdog (/workspace/heavy-watchdog.sh).
# After a change:  bash /workspace/heavy-watchdog.sh --daemon

# Idle time before the instance stops itself: 1500, 120s, 25m, 1h
IDLE_LIMIT=25m

# Extra time before the idle timer starts, to cover the model load after boot.
WATCHDOG_BOOT_GRACE=10m

# Port of the model server on this box.
HEAVY_PORT=8000

# The model server's API key, if it was started with one. Without the right
# key the watchdog cannot see activity and stops the instance while in use.
#HEAVY_KEY=

# How activity is detected: slots (llama-server /slots), metrics, or gpu.
#HEAVY_WATCH_MODE=slots
EOF
  ) || die "cannot write $ENV_FILE"
  say "created $ENV_FILE (edit it for the idle limit and the server's API key)"
else
  say "kept the existing $ENV_FILE"
fi
chmod 600 "$ENV_FILE" 2>/dev/null || true

# ---- 3. start at every boot -------------------------------------------------------
hooked=0
if [ "$NO_HOOK" = "1" ]; then
  say "not touching any start script (--no-hook)"
else
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if [ ! -f "$f" ]; then
      say "no $f on this instance; skipped"
      continue
    fi
    if hook "$f"; then
      say "$f now starts the watchdog first (original kept as $f.before-watchdog)"
      hooked=$((hooked + 1))
    else
      warn "could not edit $f"
    fi
  done <<EOF
$HOOKS
EOF
fi
if [ "$hooked" = "0" ]; then
  warn "NO start script starts the watchdog. After the next stop/start this instance"
  warn "would run without it. Add this line to the instance's On-start Script (Vast"
  warn "console -> instance -> edit), BEFORE the line that starts the model server:"
  printf '\n    %s\n\n' "$START_LINE" >&2
fi

# ---- 4. check and start ---------------------------------------------------------------
echo
check_rc=0
bash "$TARGET" --check || check_rc=$?
echo
bash "$TARGET" --daemon || die "the watchdog did not start; see the lines above"
bash "$TARGET" --status
echo
if [ "$check_rc" != "0" ]; then
  warn "the check above reported a problem. Read it: either the watchdog cannot stop"
  warn "this instance (then it refused to start), or it cannot see the model server"
  warn "(then it is running, but will stop the instance after the idle limit even"
  warn "while you use it). Fix $ENV_FILE and run this installer again."
fi
say "done. To be sure it survives a restart: stop and start the instance once, then run"
say "    bash $TARGET --status"
[ "$check_rc" = "0" ] || exit 1
