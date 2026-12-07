# Phase 2: the heavy tier (4x H200)

**Status: plumbing only.** The scripts and config here are complete and have
been exercised against stand-ins for the Vast CLI and SSH, but not against
real 4x H200 hardware or the real checkpoint. Expect to adjust the server
launch command (section 3) the first time you bring it up. The start/stop
scripts are bash and cannot run natively on the Windows Server 2019 box (see
section 6). Nothing in phase 1 depends on any of this.

## What it is

- One Vast.ai instance with **4x H200 (141 GB each)**, on-demand.
- A large multimodal MoE checkpoint (~510 GB, FP8 + FP4 weights, ~16B active
  parameters), **provided by you** on that instance's `/workspace`. Nothing
  here downloads it.
- Served by **SGLang** (preview branch) or **vLLM** with tensor-parallel 4,
  as an OpenAI-compatible API bound to `127.0.0.1` on the pod.
- Natively multimodal, so it needs no separate vision server.
- Boot takes **10–15 minutes** (loading ~510 GB into four GPUs).
- Reached through a second SSH tunnel on `localhost:8010`, and exposed by
  the proxy as model **`heavy`**.

```
tools -> localhost:4000 (LiteLLM, model "heavy")
      -> localhost:8010 (autossh tunnel, opened by start-heavy.sh)
      -> heavy pod 127.0.0.1:8000 (SGLang or vLLM, 4x H200)
```

## Cost warning

Four H200s cost many times the A6000 pod per hour. Three things protect you;
all three should be in place before you rely on this tier:

1. **The idle watchdog on the heavy pod** (section 4). Stops the instance
   after 25 idle minutes.
2. **`start-heavy.sh`'s cost guard.** If the server is not healthy within 30
   minutes of starting, it stops the instance again.
3. **`stop-heavy.sh`** when you are done. It confirms with Vast that the
   instance really stopped.

A stopped instance still bills a storage fee for its disk (~600 GB here)
until you destroy it. Destroying it deletes the checkpoint.

## 1. Renting the instance (manual; documented, not automated)

Rent it yourself in the Vast console or CLI. The search filter:

| Requirement | Filter                                  |
|-------------|-----------------------------------------|
| GPU         | `gpu_name=H200`                         |
| GPU count   | `num_gpus=4`                            |
| Disk        | `disk_space>=600` (GB)                  |
| Pricing     | **on-demand only**, never interruptible |

CLI form, for reference:

```bash
vastai search offers 'gpu_name=H200 num_gpus=4 disk_space>=600 rentable=true' --type on-demand -o 'dph_total'
```

(If the search returns nothing, check how Vast currently spells the GPU
name; variants such as `H200_NVL` exist.)

When creating the instance:

- **Image:** one that already contains your serving stack (a vLLM or SGLang
  image matching the branch you need), with CUDA.
- **Disk:** 600 GB or more. It cannot be grown later.
- **On-demand**, not interruptible/bid.
- **Launch mode:** SSH. Do not open any ports.
- Your SSH key must be on your Vast account first (`docs/deploy.md`,
  step 3). The same key as the A6000 pod is fine.

Then put the instance id into `C:\foundry\.env` as `HEAVY_ID`, and invent a
`HEAVY_KEY` (generate it like `POD_KEY`; see `.env.example`).

## 2. What you provide on the heavy pod

| What                         | Where                                    |
|------------------------------|------------------------------------------|
| The checkpoint (~510 GB)     | `/workspace/models/heavy/` (suggested)   |
| This repo                    | `/workspace/foundry/`                    |
| `/workspace/foundry/.env`    | see below                                |

The heavy pod's `.env` needs only this:

```
HEAVY_KEY=<same value as in C:\foundry\.env>
HEAVY_PORT=8000
WATCHDOG_MODE=metrics
WATCHDOG_BOOT_GRACE=15m
IDLE_LIMIT=25m
```

Do **not** copy the Windows box's `.env` there. In particular the heavy pod must not
carry your Vast account key or the LiteLLM master key. (If a `VAST_ID` for
another instance does end up there, the watchdog ignores it and stops only
the instance it is running on.)

`pod/bootstrap.sh`, `pod/start-servers.sh` and friends are for the A6000 pod.
On the heavy pod only `pod/watchdog.sh` is used.

## 3. Starting the model server (template: verify before use)

The server must start by itself when the instance starts, because
`start-heavy.sh` only starts the instance and then waits for `/health`. Put
the following in the instance's **On-start Script** (Vast console → instance
→ edit), with the launch line for your stack.

```bash
#!/bin/bash
# Heavy pod on-start script (TEMPLATE)
set -a; . /workspace/foundry/.env; set +a
mkdir -p /workspace/logs /workspace/run

# 1. Watchdog first, so a failed model load still ends in an auto-stop.
pip install -q vastai
nohup /workspace/foundry/pod/watchdog.sh >> /workspace/logs/watchdog.log 2>&1 &

# 2. Model server: pick ONE of the two blocks below.
```

**vLLM:**

```bash
nohup vllm serve ${HEAVY_MODEL_DIR} \
  --served-model-name heavy \
  --tensor-parallel-size 4 \
  --host 127.0.0.1 --port "$HEAVY_PORT" \
  --api-key "$HEAVY_KEY" \
  >> /workspace/logs/heavy.log 2>&1 &
```

**SGLang:**

```bash
nohup python -m sglang.launch_server \
  --model-path ${HEAVY_MODEL_DIR} \
  --served-model-name heavy \
  --tp 4 \
  --host 127.0.0.1 --port "$HEAVY_PORT" \
  --api-key "$HEAVY_KEY" \
  --enable-metrics \
  >> /workspace/logs/heavy.log 2>&1 &
```

`${HEAVY_MODEL_DIR}` is a placeholder for where you put the checkpoint, for
example `/workspace/models/heavy`.

Things to verify against the exact vLLM version / SGLang preview branch you
use, since they could not be tested here:

- the flag names above (they are the long-standing ones, but preview
  branches change);
- any extra flags the FP8 + FP4 checkpoint needs (quantization, trust remote
  code, chat template, multimodal limits, context length);
- that `/health` returns 200 only once the model is loaded (true for both
  stacks today; `start-heavy.sh` depends on it);
- that `--host 127.0.0.1` is kept. Never bind `0.0.0.0`.

## 4. The watchdog on the heavy pod

`pod/watchdog.sh` normally asks llama-server's `/slots` endpoint whether work
is in progress. vLLM and SGLang do not have `/slots`, so on the heavy pod it
runs in **metrics mode** (`WATCHDOG_MODE=metrics`): every 60 seconds it reads
`http://127.0.0.1:$HEAVY_PORT/metrics` and treats the server as busy while
any of these gauges is above zero:

| Stack  | Gauges                                                   |
|--------|----------------------------------------------------------|
| vLLM   | `vllm:num_requests_running`, `vllm:num_requests_waiting` |
| SGLang | `sglang:num_running_reqs`, `sglang:num_queue_reqs` (needs `--enable-metrics`) |

If your branch names them differently, set `WATCHDOG_BUSY_METRICS` in the
pod's `.env` to a `|`-separated list of the right names. Check with:

```bash
curl -s http://127.0.0.1:8000/metrics | grep -i -E 'running|waiting|queue'
```

`WATCHDOG_BOOT_GRACE=15m` delays the idle timer so the 10–15 minute model
load does not eat into the 25 idle minutes. The instance therefore stops
itself at most ~40 minutes after a start that nobody uses.

**Test it before trusting it** (on the heavy pod, with the server running
and nobody sending requests):

```bash
IDLE_LIMIT=120s WATCHDOG_BOOT_GRACE=0 /workspace/foundry/pod/watchdog.sh
```

It should print `idle ...` lines and stop the instance after about two
minutes. While a request is running it should print `active` instead. If it
never shows `active` during a request, the gauge names are wrong: fix
`WATCHDOG_BUSY_METRICS` before using this tier.

The instance identifies itself and authenticates with the `CONTAINER_ID` and
`CONTAINER_API_KEY` that Vast injects into every instance; no account key is
needed on the pod.

## 5. Enabling the `heavy` route in the proxy (once)

On the Windows box:

1. Open `C:\foundry\heavy\config-heavy.yaml` and copy the entry that starts
   with `- model_name: heavy` (through `supports_vision: true`).
2. Paste it into `C:\foundry\windows\config.yaml`, inside `model_list:`,
   after the `fast` entry, with the same indentation as the other entries.
3. Make sure `HEAVY_KEY` is set in `C:\foundry\.env`.
4. Restart the proxy. **[PowerShell, admin]**

   ```powershell
   Stop-ScheduledTask FoundryLiteLLM; Start-ScheduledTask FoundryLiteLLM
   ```

`heavy` then appears in `/v1/models` next to `brain`, `vision` and `fast`.
While the heavy pod is stopped, requests for `heavy` fail fast with a
connection error; the other three models are unaffected.

## 6. Daily use

### Where these scripts run

`start-heavy.sh` and `stop-heavy.sh` are **bash** scripts that need `ssh`,
`autossh`, `curl`, `python` and the Vast CLI (`pip install vastai`).

**They do not run natively on the Windows Server 2019 box**, which has no
WSL and no `autossh`. As delivered, phase 2 therefore needs one of:

- a Linux or macOS machine (or any box with WSL2) to run the two scripts
  from, in which case the `localhost:8010` tunnel ends on *that* machine and
  the proxy would have to run there too; or
- PowerShell ports of the two scripts for the Windows box (a
  `heavy-tunnel.ps1` in the style of `windows\tunnel.ps1` on port 8010, plus
  start/stop wrappers around the Vast CLI). This is the sensible route for
  this box and is **not built yet**; it is the one open item for phase 2.

Until then, the heavy instance can still be started and stopped from the
Vast web console, and the pod-side pieces (on-start script, watchdog) work
regardless of where the tunnel is opened from.

### Commands

```bash
heavy/start-heavy.sh     # start instance, wait 10-15 min for /health, open tunnel
# ... use model "heavy" from your tools ...
heavy/stop-heavy.sh      # close tunnel, stop instance, confirm it stopped
```

`start-heavy.sh` is safe to re-run. Re-run it if the machine it ran on was
restarted while the heavy pod stayed up: the heavy tunnel is not a permanent
service (unlike the A6000 tunnel) and has to be re-opened.

In the tools, add a profile exactly like the others with model `heavy` and
**Image Support on** (see `tools/roo.md`, `tools/cline.md`). Set its context
window to what the server reports, not to the values of the other models:

```bash
curl -s -H "Authorization: Bearer $HEAVY_KEY" http://127.0.0.1:8010/v1/models
```

(vLLM lists `max_model_len` there.)

## 7. Troubleshooting

| Symptom | What to do |
|---------|------------|
| `start-heavy.sh`: "did not reach 'running'" | While an instance is stopped, its GPUs can be rented by someone else, and it cannot start until they are free. Check the instance card in the Vast console. |
| `start-heavy.sh`: "model server not healthy", instance stopped again | The cost guard fired. Start it again with `KEEP_ON_FAILURE=1 heavy/start-heavy.sh`, SSH in, read `/workspace/logs/heavy.log`, fix the launch command, then **stop it yourself**. |
| Instance stopped by itself mid-load | Loading took longer than `WATCHDOG_BOOT_GRACE` + `IDLE_LIMIT`. Raise `WATCHDOG_BOOT_GRACE` in the pod's `.env`. |
| `stop-heavy.sh` says it could not confirm | Treat the instance as still running. Stop it in the Vast console. |
| `heavy` missing from `/v1/models` | The entry was not pasted into `windows\config.yaml` (step 5), or the `FoundryLiteLLM` task was not restarted afterwards. |
| "REMOTE HOST IDENTIFICATION HAS CHANGED" | `rm ~/.ssh/known_hosts_foundry` on the machine running the heavy scripts, then re-run `heavy/start-heavy.sh`. |
