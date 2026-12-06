#!/usr/bin/env bash
# Foundry pod bootstrap: one-time tooling setup for the Vast.ai instance.
#
# Idempotent. Run it once after renting the instance, and again any time the
# container has been rebuilt: everything that matters lives on /workspace, so
# one run restores a working pod (apt packages, PATH, CLI links) without
# rebuilding llama.cpp unless the binary no longer runs.
#
#   pod/bootstrap.sh              normal run
#   pod/bootstrap.sh --rebuild    force a llama.cpp rebuild (e.g. to update it)
#
# It never downloads model weights. Those are provided by you; see README.

set -euo pipefail
# shellcheck source=../lib/common.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
FOUNDRY_TAG=bootstrap
load_env

REBUILD="${FORCE_REBUILD:-0}"
for arg in "$@"; do
  case "$arg" in
    --rebuild) REBUILD=1 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $arg (try --help)" ;;
  esac
done

LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-$BIN_DIR/llama-server}"
LLAMA_CPP_REPO="${LLAMA_CPP_REPO:-https://github.com/ggml-org/llama.cpp}"
LLAMA_CPP_REF="${LLAMA_CPP_REF:-}"
LLAMA_SRC="$SRC_DIR/llama.cpp"

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 || die "not root and sudo is unavailable"
  SUDO="sudo"
fi

# ---- 1. directories -------------------------------------------------------
log "creating $WORKSPACE layout"
if [ ! -d "$WORKSPACE" ]; then
  warn "$WORKSPACE did not exist; creating it (on Vast the container disk persists across stop/start)"
  $SUDO mkdir -p "$WORKSPACE"
  [ -z "$SUDO" ] || $SUDO chown "$(id -u):$(id -g)" "$WORKSPACE"
fi
mkdir -p "$BIN_DIR" "$LOG_DIR" "$SRC_DIR" "$RUN_DIR" "$WORKSPACE/hf" \
         "$MODELS_DIR/brain" "$MODELS_DIR/vision" "$MODELS_DIR/fast"

# ---- 2. apt packages ------------------------------------------------------
log "installing apt packages"
export DEBIAN_FRONTEND=noninteractive
$SUDO apt-get update -y
$SUDO apt-get install -y --no-install-recommends \
  build-essential cmake git libcurl4-openssl-dev \
  ca-certificates curl procps python3 python3-pip python3-venv

# ---- 3. llama.cpp (CUDA build) --------------------------------------------
server_works() { [ -x "$LLAMA_SERVER_BIN" ] && "$LLAMA_SERVER_BIN" --version >/dev/null 2>&1; }

build_llama() {
  local nvcc=""
  if command -v nvcc >/dev/null 2>&1; then
    nvcc="$(command -v nvcc)"
  elif [ -x /usr/local/cuda/bin/nvcc ]; then
    nvcc=/usr/local/cuda/bin/nvcc
    export PATH="/usr/local/cuda/bin:$PATH"
  fi
  [ -n "$nvcc" ] || die "CUDA compiler (nvcc) not found. The instance image must be a CUDA *devel* image (e.g. nvidia/cuda:<version>-devel-ubuntu22.04); 'runtime' images cannot build llama.cpp. Re-create the instance with a devel image, then re-run."
  command -v nvidia-smi >/dev/null 2>&1 || warn "nvidia-smi not found; the build may succeed but the GPU will not be usable"

  if [ ! -d "$LLAMA_SRC/.git" ]; then
    log "cloning $LLAMA_CPP_REPO"
    git clone "$LLAMA_CPP_REPO" "$LLAMA_SRC"
  else
    log "updating $LLAMA_SRC"
    git -C "$LLAMA_SRC" fetch --tags origin
  fi
  if [ -n "$LLAMA_CPP_REF" ]; then
    log "checking out LLAMA_CPP_REF=$LLAMA_CPP_REF"
    git -C "$LLAMA_SRC" checkout --detach "$LLAMA_CPP_REF"
  elif [ "$REBUILD" = "1" ]; then
    # Explicit rebuild with no pinned ref: move to the newest upstream commit.
    git -C "$LLAMA_SRC" checkout --detach origin/HEAD
  fi

  log "configuring (GGML_CUDA=ON)"
  # Static libs so the installed binary is one self-contained file on
  # /workspace and survives a container rebuild.
  cmake -S "$LLAMA_SRC" -B "$LLAMA_SRC/build" \
    -DGGML_CUDA=ON \
    -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_SHARED_LIBS=OFF \
    -DLLAMA_BUILD_TESTS=OFF
  log "building llama-server (this takes several minutes)"
  cmake --build "$LLAMA_SRC/build" --config Release --target llama-server -j "$(nproc)"

  install -m 0755 "$LLAMA_SRC/build/bin/llama-server" "$LLAMA_SERVER_BIN.new"
  mv -f "$LLAMA_SERVER_BIN.new" "$LLAMA_SERVER_BIN"
  git -C "$LLAMA_SRC" rev-parse HEAD >"$BIN_DIR/llama-server.commit"
  log "installed $LLAMA_SERVER_BIN (llama.cpp $(cut -c1-12 "$BIN_DIR/llama-server.commit"))"
}

if [ "$REBUILD" = "1" ]; then
  for r in $ROLES; do
    if role_alive "$r"; then
      die "llama-server ($r) is running; run pod/stop-servers.sh before --rebuild"
    fi
  done
  build_llama
elif server_works; then
  log "llama-server already built and runnable - skipping build (use --rebuild to update)"
else
  if [ -e "$LLAMA_SERVER_BIN" ]; then
    warn "$LLAMA_SERVER_BIN exists but does not run in this container; rebuilding"
  fi
  build_llama
fi
server_works || die "$LLAMA_SERVER_BIN was built but '--version' fails; see the output above"

# ---- 4. Python tools (huggingface_hub, vastai) ----------------------------
# Installed into a venv on /workspace so they persist and do not fight the
# image's system Python. The venv is recreated if the container's Python
# changed underneath it.
if ! "$POD_VENV/bin/python" -c 'import sys' >/dev/null 2>&1; then
  log "creating Python venv at $POD_VENV"
  rm -rf "$POD_VENV"
  python3 -m venv "$POD_VENV"
fi
log "installing Python packages: huggingface_hub, vastai"
"$POD_VENV/bin/python" -m pip install --quiet --upgrade pip
"$POD_VENV/bin/python" -m pip install --quiet huggingface_hub vastai
[ -x "$POD_VENV/bin/vastai" ] || die "vastai CLI missing after pip install"

# `vast` and `vastai` both on PATH via /workspace/bin.
ln -sfn "$POD_VENV/bin/vastai" "$BIN_DIR/vastai"
ln -sfn "$POD_VENV/bin/vastai" "$BIN_DIR/vast"

# ---- 5. shell environment -------------------------------------------------
# HF_HUB_OFFLINE=1: huggingface_hub is installed per spec but must never
# fetch anything; models are user-provided local files.
PROFILE=/etc/profile.d/foundry.sh
log "writing $PROFILE"
$SUDO tee "$PROFILE" >/dev/null <<EOF
# Foundry (generated by pod/bootstrap.sh; safe to regenerate)
export PATH="$BIN_DIR:\$PATH"
export HF_HOME="$WORKSPACE/hf"
export HF_HUB_OFFLINE=1
EOF

chmod +x "$FOUNDRY_ROOT"/pod/*.sh 2>/dev/null || true

# ---- 6. report ------------------------------------------------------------
echo
log "bootstrap complete"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | sed 's/^/  GPU: /' || true
fi
df -h "$WORKSPACE" 2>/dev/null | awk 'NR==2 {print "  /workspace: " $4 " free of " $2}' || true

missing=0
for r in $ROLES; do
  if resolve_model "$r" 2>/dev/null; then
    if [ "$r" = "vision" ]; then
      echo "  model [$r]: $(basename "$MODEL_PATH") + $(basename "$MMPROJ_PATH")"
    else
      echo "  model [$r]: $(basename "$MODEL_PATH")"
    fi
  else
    echo "  model [$r]: NOT FOUND in $MODELS_DIR/$r/"
    missing=1
  fi
done
[ -f "$FOUNDRY_ROOT/.env" ] || echo "  NOTE: $FOUNDRY_ROOT/.env not found - create it (POD_KEY at minimum) before starting servers"
if [ "$missing" = "1" ]; then
  echo
  echo "Next: place the missing model files (see README 'Provided assets'), then run pod/start-servers.sh"
else
  echo
  echo "Next: pod/start-servers.sh"
fi
