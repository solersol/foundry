#!/usr/bin/env bash
# Foundry: download the model files named in a spec list (used when a new
# pool member is provisioned; see docs/pool.md).
#
#   pod/fetch-models.sh SPECFILE      read the list from a file
#   pod/fetch-models.sh -             read the list from stdin
#
# One line per download:
#
#   <huggingface repo>  <include-pattern>  <role>
#
#   role             brain, vision or fast; files land in /workspace/models/<role>/
#   include-pattern  file name pattern inside the repo, e.g. *Q4_K_M*.gguf
#                    (matched without regard to upper/lower case)
#   '#' starts a comment; blank lines are ignored. A role may have several
#   lines (vision needs its model and its mmproj file).
#
# The list is yours and is never part of this repo. This is the ONLY script
# here that downloads model weights, and only what the list names:
# bootstrap.sh and start-servers.sh never download anything.
#
# Safe to re-run: a file that is already there with the right size is kept.
# For a gated repo, run it with HF_TOKEN set in the environment.
#
# Exit code 0 when every line produced at least one file, otherwise 1.

set -uo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=fetch
load_env

case "${1:-}" in
  ""|-h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; [ -n "${1:-}" ]; exit $? ;;
esac

PY="$POD_VENV/bin/python"
[ -x "$PY" ] || die "$PY not found - run pod/bootstrap.sh first"
"$PY" -c 'import huggingface_hub' >/dev/null 2>&1 \
  || die "huggingface_hub is not installed in $POD_VENV - run pod/bootstrap.sh first"

mkdir -p "$RUN_DIR" "$MODELS_DIR"
LIST="$(mktemp "$RUN_DIR/fetch.XXXXXX")" || die "cannot create a temporary file in $RUN_DIR"
trap 'rm -f "$LIST"' EXIT

if [ "$1" = "-" ]; then
  cat >"$LIST"
else
  [ -f "$1" ] || die "spec file not found: $1"
  cat "$1" >"$LIST"
fi

# Validate before downloading anything.
set -f      # the patterns contain '*': no file name expansion here
count=0
lineno=0
bad=0
while IFS= read -r line || [ -n "$line" ]; do
  lineno=$((lineno + 1))
  line="${line%$'\r'}"
  line="${line%%#*}"
  # shellcheck disable=SC2086
  set -- $line
  [ $# -eq 0 ] && continue
  if [ $# -ne 3 ]; then
    warn "line $lineno: expected 3 fields (<repo> <include-pattern> <role>), found $#"
    bad=1
    continue
  fi
  case "$3" in
    brain|vision|fast) ;;
    *) warn "line $lineno: role must be brain, vision or fast, not '$3'"; bad=1; continue ;;
  esac
  case "$1" in
    */*) ;;
    *) warn "line $lineno: '$1' is not a repo name of the form owner/name"; bad=1; continue ;;
  esac
  count=$((count + 1))
done <"$LIST"
set +f
[ "$bad" -eq 0 ] || die "the model list has errors (above); nothing was downloaded"
[ "$count" -gt 0 ] || die "the model list is empty; nothing to download"

log "downloading $count entr$([ "$count" -eq 1 ] && echo y || echo ies) into $MODELS_DIR/<role>/"

# Downloads are allowed for this one process only; everything else on the
# pod stays offline (bootstrap.sh sets HF_HUB_OFFLINE=1 for login shells).
export HF_HUB_OFFLINE=0
export HF_HOME="${HF_HOME:-$WORKSPACE/hf}"
export HF_HUB_DISABLE_PROGRESS_BARS=1
export HF_HUB_DISABLE_TELEMETRY=1

"$PY" - "$MODELS_DIR" "$LIST" <<'PY'
import fnmatch
import os
import shutil
import sys
import time

from huggingface_hub import HfApi, hf_hub_download

models_dir, list_path = sys.argv[1], sys.argv[2]
api = HfApi()
failed = 0


def say(text):
    print(text, flush=True)


def size_text(n):
    return "size unknown" if n is None else "%.1f GB" % (n / 1e9)


with open(list_path, encoding="utf-8", errors="replace") as handle:
    entries = [line.split("#", 1)[0].split() for line in handle]
entries = [e for e in entries if len(e) == 3]

for repo, pattern, role in entries:
    role_dir = os.path.join(models_dir, role)
    incoming = os.path.join(role_dir, ".incoming")
    os.makedirs(role_dir, exist_ok=True)
    try:
        info = api.model_info(repo, files_metadata=True)
    except Exception as exc:
        say("ERROR: [%s] cannot read %s: %s: %s" % (role, repo, type(exc).__name__, exc))
        failed += 1
        continue
    wanted = [
        s for s in (info.siblings or [])
        if fnmatch.fnmatchcase(s.rfilename.lower(), pattern.lower())
        or fnmatch.fnmatchcase(os.path.basename(s.rfilename).lower(), pattern.lower())
    ]
    if not wanted:
        say("ERROR: [%s] no file in %s matches %s" % (role, repo, pattern))
        failed += 1
        continue
    for sibling in wanted:
        name = os.path.basename(sibling.rfilename)
        dest = os.path.join(role_dir, name)
        size = getattr(sibling, "size", None)
        if os.path.isfile(dest) and (size is None or os.path.getsize(dest) == size):
            say("[%s] already there: %s (%s)" % (role, name, size_text(size)))
            continue
        say("[%s] downloading %s (%s) ..." % (role, name, size_text(size)))
        began = time.time()
        try:
            path = hf_hub_download(repo_id=repo, filename=sibling.rfilename, local_dir=incoming)
            os.replace(path, dest)
        except Exception as exc:
            say("ERROR: [%s] download of %s failed: %s: %s" % (role, name, type(exc).__name__, exc))
            failed += 1
            continue
        say("[%s] done: %s in %d s" % (role, name, time.time() - began))
    shutil.rmtree(incoming, ignore_errors=True)

sys.exit(1 if failed else 0)
PY
rc=$?

df -h "$WORKSPACE" 2>/dev/null | sed 's/^/disk: /' || true
if [ "$rc" -ne 0 ]; then
  die "some downloads failed (above). Fix the list or the network and run this again; finished files are kept."
fi
log "all model files are in place"
