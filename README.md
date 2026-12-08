# Foundry: private LLM inference stack

Self-hosted, private inference for AI coding tools (Cline, Roo Code, and any
other OpenAI-compatible client). A GPU is rented by the hour from Vast.ai and
stops itself when idle. Your tools talk to one local endpoint:

```
http://localhost:4000/v1
```

Nothing is exposed to the internet. The model servers listen only on the
pod's own `127.0.0.1`, and are reached through an SSH tunnel.

```
[ Windows box (Windows Server 2019, native, no WSL) ]
  Cline / Roo Code / other OpenAI API clients
       |
  http://localhost:4000/v1      LiteLLM proxy      (scheduled task: FoundryLiteLLM)
       |
  localhost:8001-8003           ssh -N -L tunnel   (scheduled task: FoundryTunnel)
       |
[ Vast.ai instance: 1x RTX A6000 48 GB, on-demand, >= 260 GB disk ]
  llama-server 127.0.0.1:8001   "brain"    27B coder model (Q4_K_M GGUF)
  llama-server 127.0.0.1:8002   "vision"   7B vision-language model (GGUF + mmproj)
  llama-server 127.0.0.1:8003   "fast"     3B coder model (Q4_K_M GGUF)
  watchdog: stops the instance after 25 idle minutes
  /workspace persists across instance stop/start
```

| Model    | Use it for                                          |
|----------|-----------------------------------------------------|
| `brain`  | main coding and agent work                          |
| `vision` | images and screenshots                              |
| `fast`   | cheap short tasks: naming, summaries, simple edits  |

## Contents

- [What you must provide](#what-you-must-provide)
- [Setup](#setup)
- [Daily usage](#daily-usage)
- [Telegram bot (optional)](#telegram-bot-optional)
- [Instance pool (optional)](#instance-pool-optional)
- [Heavy tier (optional)](#heavy-tier-optional)
- [Acceptance tests](#acceptance-tests)
- [Troubleshooting](#troubleshooting)
- [Repo layout](#repo-layout)
- [Design notes](#design-notes)

## What you must provide

Nothing in this repo contains a secret or a model name, and nothing is
rented or downloaded unless you run the one script made for that
(`windows\provision.ps1`, which asks first). These are yours to supply:

| What | Where it goes | How |
|------|---------------|-----|
| GitHub sign-in (only if the repo is private) | `git clone` in [docs/deploy.md](docs/deploy.md) step 2 | repo: `https://github.com/solersol/foundry`; sign in if Git asks |
| SSH key pair | `C:\foundry\keys\vast_key` (+ `.pub` in your Vast account) | `ssh-keygen`, no passphrase (deploy step 3) |
| A Vast.ai instance | rented in the Vast console | 1x RTX A6000, **on-demand**, >= 260 GB disk, CUDA *devel* image (deploy step 4) |
| `POD_KEY` | `C:\foundry\.env` **and** the pod's `/workspace/foundry/.env` | random value you generate |
| `LITELLM_MASTER_KEY` | `C:\foundry\.env` | `sk-` + random value you generate |
| `VAST_SSH_IP`, `VAST_SSH_PORT` | `C:\foundry\.env` | from the instance's SSH button |
| **Model files** | on the pod, see below | your own local files |
| On-start script | the instance's settings in the Vast console | paste from deploy step 13 |
| `VAST_ID`, `VAST_API_KEY` | `C:\foundry\.env` | optional for phase 1 (needed by the Telegram bot and the Vast CLI) |
| Optional: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (one chat id, or several separated by commas) | `C:\foundry\.env` | only for the Telegram bot; see [telegram/README.md](telegram/README.md) |
| Optional: `VAST_POOL`, and a model list `C:\foundry\models.txt` | `C:\foundry\.env`; the list is its own git-ignored file | only for the instance pool; see [docs/pool.md](docs/pool.md) |
| Heavy tier only: `HEAVY_ID`, `HEAVY_KEY`, and the model and start script on that instance | `C:\foundry\.env`; see [heavy/README.md](heavy/README.md) | when you use the 2x GPU instance |

### Provided assets (model files)

You place these on the pod. The scripts that run the stack find them by
pattern and never fetch, replace or substitute a model. (The one exception
is deliberate: when you provision a spare instance for the pool,
`pod/fetch-models.sh` downloads exactly the files your own model list names.
See [docs/pool.md](docs/pool.md).)

| Role   | Directory                     | Expected contents                            |
|--------|-------------------------------|----------------------------------------------|
| brain  | `/workspace/models/brain/`    | a single `*Q4_K_M*.gguf`, ~16 GB             |
| vision | `/workspace/models/vision/`   | `*Q4_K_M*.gguf` ~5 GB **and** `mmproj*.gguf` |
| fast   | `/workspace/models/fast/`     | a single `*Q4_K_M*.gguf`, ~2 GB              |

Matching ignores upper/lower case. If a directory has several matching
files, the largest is used (the `mmproj*.gguf` projector is always handled
separately). If an expected file is missing, `start-servers.sh` names it and
starts nothing.

## Setup

Follow **[docs/deploy.md](docs/deploy.md)**. In short:

1. Windows box: `git clone` to `C:\foundry`, create the SSH key, copy
   `.env.example` to `.env` and fill it in, run `windows\install.ps1` as
   administrator, verify the two tasks in Task Scheduler.
2. Pod: copy `pod/` and `lib/` to `/workspace/foundry/`, create its `.env`
   with `POD_KEY`, run `pod/bootstrap.sh`, place the model files, run
   `pod/start-servers.sh`, set the on-start script.
3. Tools: [tools/cline.md](tools/cline.md), [tools/roo.md](tools/roo.md),
   or [tools/endpoint.md](tools/endpoint.md) for anything else.

## Daily usage

**[PowerShell]** blocks run on the Windows box. For the commands that reach
the pod, set these once per PowerShell window (your values, from `.env`):

```powershell
$IP = "203.0.113.7"; $PORT = "41022"; $KEY = "C:\foundry\keys\vast_key"
```

### Start working

1. In the Vast console, press **Start** on the instance.
2. Wait 3 to 5 minutes. The on-start script launches the watchdog and loads
   the three models; the tunnel on the Windows box reconnects by itself.
3. Check that it is ready. **[PowerShell]**

   ```powershell
   curl.exe http://localhost:8001/health
   ```

   `{"status":"ok"}` means the pod is up, brain is loaded and the tunnel is
   connected. (8002 = vision, 8003 = fast.) For the full picture:

   ```powershell
   ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/healthcheck.sh"
   ```

If the instance has no on-start script, start the servers yourself (safe to
run even if they are already starting):

```powershell
ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/start-servers.sh"
```

If the tunnel does not connect although the instance runs, its SSH address
probably changed with the restart: update `VAST_SSH_IP` / `VAST_SSH_PORT` in
`C:\foundry\.env` and save. The tunnel picks it up within 10 seconds.

### Stop working

Do nothing. **The instance stops itself after 25 minutes without requests.**
The Windows tasks keep running; the tunnel just retries quietly until the
pod is back.

To stop immediately, press **Stop** in the Vast console.

A stopped instance costs no GPU time, but Vast still charges a small storage
fee for its disk until you destroy it. Destroying it deletes `/workspace`
(models and the built server).

### Keep the pod up on purpose

For a long download or maintenance, pause the watchdog:

```powershell
ssh -i $KEY -p $PORT root@$IP "touch /workspace/DISABLE_WATCHDOG"     # pause
ssh -i $KEY -p $PORT root@$IP "rm /workspace/DISABLE_WATCHDOG"        # resume
```

While that file exists the instance **never** stops by itself, so remove it
when you are done. `healthcheck.sh` shows `watchdog: PAUSED` as a reminder.

### Useful commands

| Task | Command |
|------|---------|
| Pod health | `ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/healthcheck.sh"` |
| Restart the servers | `... "/workspace/foundry/pod/stop-servers.sh && /workspace/foundry/pod/start-servers.sh"` |
| Watchdog log | `... "tail -n 20 /workspace/logs/watchdog.log"` |
| A server's log | `... "tail -n 50 /workspace/logs/brain.log"` (or `vision.log`, `fast.log`) |
| Task state on Windows | `Get-ScheduledTask FoundryTunnel, FoundryLiteLLM \| Select-Object TaskName, State` |
| Tunnel log | `Get-Content C:\foundry\logs\tunnel.log -Tail 20` |
| Proxy log | `Get-Content C:\foundry\logs\litellm.err.log -Tail 50` |
| Restart the proxy (admin) | `Stop-ScheduledTask FoundryLiteLLM; Start-ScheduledTask FoundryLiteLLM` |

`stop-servers.sh` leaves the watchdog running on purpose, so a pod left with
its servers stopped still shuts down after the idle limit.

Optional: to start and stop the instance from PowerShell instead of the web
console, install the Vast CLI into the venv:

```powershell
C:\foundry\.venv\Scripts\pip install vastai
C:\foundry\.venv\Scripts\vastai set api-key <your VAST_API_KEY>
C:\foundry\.venv\Scripts\vastai start instance <VAST_ID>
C:\foundry\.venv\Scripts\vastai stop instance <VAST_ID>
```

## Telegram bot (optional)

Check on the stack and start or stop the instance from your phone, without
opening the Vast console. The bot runs on the Windows box as a third hidden
task (`FoundryBot`), makes outbound connections only (long polling: no
webhook, no open port), and obeys only the chats you list in
`TELEGRAM_CHAT_ID` (one, or several separated by commas).

| Command   | What you get |
|-----------|--------------|
| `/status` | every instance (state, price, which one is active), and whether the stack answers on `localhost:4000` |
| `/start`  | brings the stack up, then a message when the model servers answer |
| `/stop`   | stops the active instance, then a confirmation |
| `/health` | the three model servers, as `pod/healthcheck.sh` reports them |
| `/who`    | the chats that are allowed to use the bot |
| `/help`   | the list above |
| `/start heavy`, `/stop heavy`, `/health heavy` | the same for the heavy instance, when `HEAVY_ID` is set ([heavy/README.md](heavy/README.md)) |

It also messages every listed chat whenever an instance changes between
running and stopped by itself (for example when the idle watchdog stops
it), and can send one cost line per day.

Setup takes five minutes: [telegram/README.md](telegram/README.md).

## Instance pool (optional)

A stopped Vast instance keeps its disk but not its GPU: someone else can
rent it, and then your instance cannot start. The pool is a short list of
identical, fully set-up instances on different hosts (`VAST_POOL` in
`.env`). `/start` tries them in order until one runs, points the tunnel at
it by rewriting `VAST_ID`, `VAST_SSH_IP` and `VAST_SSH_PORT` in `.env`, and
tells you which one is live. Two members are never started at once.

Adding a member is one command, about an hour, mostly waiting:

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\provision.ps1 -Member beta
```

It finds an on-demand A6000 on a host none of your members use, asks before
renting, sets the instance up (scripts, llama.cpp, the models from your own
git-ignored model list), tests it, stops it, and prints the id to add to
`VAST_POOL`.

Everything, including the manual version of each step and the checklist for
destroying an old member: [docs/pool.md](docs/pool.md).

## Heavy tier (optional)

One more Vast instance, with two GPUs and one large model, next to the A6000
pool. It has its own pieces, so it can run at the same time as a pool
member:

- a third model name in the proxy, `heavy`, reached through its own tunnel
  on `localhost:8000` (hidden task `FoundryTunnelHeavy`);
- bot commands `/start heavy`, `/stop heavy` and `/health heavy`; `/status`
  shows it under the pool;
- its own idle watchdog on the instance, which stops it after 25 idle
  minutes like the A6000 members.

It is switched on by `HEAVY_ID` in `.env`. Setup, including installing the
watchdog on the instance and what has and has not been tested:
[heavy/README.md](heavy/README.md).

## Acceptance tests

Run these after setup, in order. `sk-...` stands for your
`LITELLM_MASTER_KEY`; `$IP`, `$PORT`, `$KEY` as under "Daily usage".

### 1. `pod/healthcheck.sh` reports 3 healthy servers

**[PowerShell]**

```powershell
ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/healthcheck.sh"
```

Pass: three rows with `ok`, `watchdog: running`, and
`RESULT: 3/3 servers healthy`.

### 2. From PowerShell on the RDP box, `/v1/models` lists brain, vision, fast

**[PowerShell]**

```powershell
curl.exe -H "Authorization: Bearer sk-..." http://localhost:4000/v1/models
```

Pass: JSON whose `data` contains the ids `brain`, `vision` and `fast`.

The proxy is protected by the master key, so the header is required. The
bare `curl.exe http://localhost:4000/v1/models` answers with a 401
"Authentication Error", which by itself shows the proxy is up and enforcing
the key.

### 3. The same request works from a second Windows client

(Originally "from Windows PowerShell via localhost:4000"; with the native
Windows deployment, test 2 already covers it. This confirms it with
PowerShell's own HTTP client, as a tool would call it.)

**[PowerShell]**

```powershell
(Invoke-RestMethod -Uri http://localhost:4000/v1/models -Headers @{ Authorization = "Bearer sk-..." }).data.id
```

Pass: prints `brain`, `vision`, `fast`.

### 4. A chat completion via the proxy returns text from "brain"

**[PowerShell]**

```powershell
$headers = @{ Authorization = "Bearer sk-..." }
$body = @{
  model    = "brain"
  messages = @(@{ role = "user"; content = "Say hello in five words." })
} | ConvertTo-Json -Depth 5
$r = Invoke-RestMethod -Uri http://localhost:4000/v1/chat/completions -Method Post -Headers $headers -ContentType "application/json" -Body $body
$r.model; $r.choices[0].message.content
```

Pass: prints `brain` and a short sentence.

### 5. Idle triggers `vast stop instance` (with a 120 second limit)

Make sure no tool is sending requests, then **[PowerShell]**

```powershell
ssh -i $KEY -p $PORT root@$IP "IDLE_LIMIT=120s /workspace/foundry/pod/watchdog.sh"
```

This replaces the running watchdog with one in the foreground that has a
2-minute limit. Expected output:

```
[watchdog] started: mode=slots idle_limit=120s interval=60s instance=<id>
[watchdog] idle 0s / 120s
[watchdog] idle 60s / 120s
[watchdog] idle 120s / 120s
[watchdog] idle limit reached
[watchdog] running: vast stop instance <id>
[watchdog] vast CLI exit=0 output: ...
[watchdog] stop requested; watchdog exiting
```

Pass: within about a minute after that, the SSH session drops and the Vast
console shows the instance as stopped.

If it prints `stopping the instance FAILED` instead, the instance's built-in
key was not accepted. Put a Vast API key into the **pod's**
`/workspace/foundry/.env` as `VAST_API_KEY=...` and repeat the test.

If you interrupt this test with Ctrl+C, no watchdog is left running. Run
`start-servers.sh` again to restore the normal 25-minute one.

To see the opposite case, run test 4 in a loop in another window while the
watchdog runs: it prints `active: request in progress` and the idle counter
restarts.

### 6. After `vast start` + `start-servers.sh`, tests 1-4 pass again

1. Press **Start** on the instance in the Vast console (or
   `vastai start instance <VAST_ID>`).
2. If the instance has the on-start script, wait a few minutes. Otherwise:

   ```powershell
   ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/start-servers.sh"
   ```

3. If the SSH address changed, update `.env` (see "Daily usage").
4. Repeat tests 1 to 4.

Pass: all four succeed without re-running `bootstrap.sh` or `install.ps1`.

## Troubleshooting

### Windows box

| Symptom | Cause and fix |
|---------|---------------|
| `install.ps1`: "python was not found on PATH" / "3.10 or newer is required" | Install Python 3.10+ with "Add python.exe to PATH", open a **new** PowerShell window, re-run. |
| `install.ps1`: "not elevated" | Open PowerShell with "Run as administrator". |
| `install.ps1` cannot be run: "running scripts is disabled" | Start it as shown: `powershell -ExecutionPolicy Bypass -File C:\foundry\windows\install.ps1`. |
| Proxy "NOT RESPONDING" after install | Read `C:\foundry\logs\litellm.log` and `litellm.err.log`. Typical: `.env` values missing, or a broken pip install (re-run `install.ps1 -Upgrade`). |
| Tasks not visible in Task Scheduler | They are hidden: **View → Show Hidden Tasks**. |
| Tasks do not start after a reboot (domain-joined box) | Re-run `install.ps1 -PromptForPassword`. |
| `curl.exe http://localhost:4000/...` gives 401 | Add `-H "Authorization: Bearer sk-..."` with your master key. |
| Port 4000 "connection refused" | `FoundryLiteLLM` is not running: `Start-ScheduledTask FoundryLiteLLM`, then check the logs. |
| Models list works, chat fails with a connection error | The pod is stopped, still loading, or the tunnel is down. `curl.exe http://localhost:8001/health`, then `C:\foundry\logs\tunnel.log`. |
| tunnel.log: "Connection refused" / "timed out" while the instance runs | The SSH address changed on restart. Update `VAST_SSH_IP` / `VAST_SSH_PORT` in `.env`. |
| tunnel.log: "Permission denied (publickey)" | The public key is not on the instance. Add `vast_key.pub` to your Vast account / the instance (deploy step 3). |
| tunnel.log: "UNPROTECTED PRIVATE KEY FILE" / "bad permissions" | Re-run `install.ps1`; it restricts the key's permissions. |
| tunnel.log: "REMOTE HOST IDENTIFICATION HAS CHANGED" | The instance was rebuilt with a new host key. Delete `C:\foundry\keys\known_hosts`; the tunnel reconnects by itself. |
| tunnel.log: "bind: Address already in use" / "forwarding failed" | Something else uses 8001-8003, usually a second copy of the tunnel. `Stop-ScheduledTask FoundryTunnel`, end leftover `ssh.exe` processes, start the task again. |

### Pod

| Symptom | Cause and fix |
|---------|---------------|
| `bootstrap.sh`: "CUDA compiler (nvcc) not found" | The instance uses a CUDA *runtime* image. Re-create it with a *devel* image (deploy step 4). |
| `start-servers.sh`: "no *Q4_K_M*.gguf model file found" | The model for that role is not in its directory (see "Provided assets"). |
| `start-servers.sh`: "watchdog preflight failed" | The pod cannot identify itself or has no way to stop itself. Usually `bootstrap.sh` has not been run in this container; run it. Servers are deliberately not started without a working watchdog. |
| "out of GPU memory ... retrying with -c ..." | Expected behaviour when the three models do not fit at full context: that server's context is halved until it loads. The final line tells you the value to put in the pod's `.env` (e.g. `BRAIN_CTX=65536`) and the per-request window to enter in your tools. |
| "out of GPU memory even at -c 8192" | Another process holds VRAM (`nvidia-smi`), or the models are larger than expected. Lower `BRAIN_CTX` in the pod's `.env`. |
| A server "exited while loading (not an out-of-memory error)" | Read the lines printed from its log. Typical: a corrupt or partial model file (re-upload it), or a wrong `mmproj` for the vision model. |
| `Permission denied` running a pod script | `ssh ... "bash /workspace/foundry/pod/bootstrap.sh"` once; it marks the scripts executable. |
| `bad interpreter` / `$'\r': command not found` | The scripts were saved with Windows line endings. Use the files as cloned by Git (`.gitattributes` keeps them LF) and copy them again. |
| Instance stopped "by itself" mid-work | 25 minutes passed without a request. Start it again. To change the limit, set `IDLE_LIMIT=45m` in the pod's `.env` and restart the servers. |
| Instance did **not** stop when idle | `tail /workspace/logs/watchdog.log`. If it says `paused`, remove `/workspace/DISABLE_WATCHDOG`. If it says `stopping the instance FAILED`, see acceptance test 5. |
| Instance will not start | While stopped, its GPU can be rented by someone else; it starts once the GPU is free. This is how Vast works; the console shows the state. |
| Tools report "context exceeded" | One request can use 32,768 tokens (see [tools/endpoint.md](tools/endpoint.md)). Set that as the context window in the tool, or raise it with `BRAIN_NP`. |

## Repo layout

```
foundry/
  README.md                 this file: overview, daily usage, tests, troubleshooting
  .env.example              every setting and placeholder, no real values
  docs/
    deploy.md               step-by-step deployment (native Windows + pod)
    pool.md                 instance pool: failover, adding and destroying members
  pod/                      runs on the Vast instance
    bootstrap.sh            one-time tooling setup; builds llama.cpp with CUDA
    start-servers.sh        starts the watchdog and the 3 llama-servers
    stop-servers.sh         graceful stop
    watchdog.sh             idle-detect, then `vast stop instance`
    healthcheck.sh          checks each /health, reports status
    fetch-models.sh         downloads the files named in YOUR model list (pool provisioning only)
  lib/
    common.sh               shared helpers for the pod/ scripts
  windows/                  runs on the Windows box
    install.ps1             venv, litellm[proxy], the scheduled tasks
    uninstall.ps1           removes the tasks, stops the processes
    tunnel.ps1              ssh -N -L 8001-8003, reconnecting forever
    tunnel-heavy.ps1        the same loop for the heavy instance (port 8000)
    start-litellm.ps1       activates the venv, runs the LiteLLM proxy
    start-bot.ps1           runs the Telegram bot (optional)
    provision.ps1           adds a pool member: rent, set up, test, stop (asks first)
    provision.py            the work behind provision.ps1 (standard-library Python)
    tests/                  mock Vast API, ssh and scp; nothing is rented
    config.yaml             LiteLLM model list
  telegram/                 optional: control bot, runs on the Windows box
    README.md               setup, commands, security notes
    foundry_bot.py          the bot (long polling, one authorised chat, pool failover)
    requirements.txt        python-telegram-bot
    tests/                  mock Vast API + mock Telegram; no internet needed
  heavy/                    optional: the heavy tier (2x GPU instance)
    README.md               how it fits together, setup, daily use
    heavy-watchdog.sh       idle auto-stop for the heavy instance (runs there)
    install-watchdog.sh     installs it on the heavy instance (runs there)
    config-heavy.yaml       LiteLLM snippet adding the "heavy" route
    tests/                  mock model server, Vast API and CLI
  tools/
    cline.md                exact provider settings
    roo.md                  exact settings + per-mode model mapping
    endpoint.md             generic: any OpenAI-compatible client
```

Created at run time and git-ignored: `C:\foundry\.env`, `.venv\`,
`.venv-bot\` (only with the Telegram bot), `keys\`, `logs\`, and your
`models.txt` (only for the pool).

## Design notes

Decisions that go beyond, or resolve an ambiguity in, the original spec.

**Cost safety**

- The watchdog starts *before* the model servers. If a model fails to load,
  the instance still stops itself instead of idling unattended.
- `start-servers.sh` refuses to start anything if the watchdog could not
  stop the instance (no CLI, no id, no key). Idle auto-stop is not optional.
- A server that is down or still loading counts as idle, so a crashed server
  cannot keep a paid instance alive.
- If `vast stop` fails, the watchdog keeps retrying every minute and logs it
  loudly, rather than exiting.
- The watchdog stops only the instance it runs on (it prefers the id Vast
  injects into the container over any `VAST_ID` in `.env`), and by default
  uses the instance-scoped `CONTAINER_API_KEY`, so no account key has to
  live on the rented machine.
- `stop-servers.sh` keeps the watchdog running unless told otherwise
  (`--all`).

**Serving**

- Flags added to the specified llama-server flags because they are required
  in practice: `-m`, `--alias <role>`, `--host 127.0.0.1`, `--port`,
  `-ngl 999` (put all layers on the GPU) and `--slots` (the endpoint the
  watchdog reads).
- "If CUDA OOM on load: halve -c" is automated per server, down to
  `MIN_CTX` (8192), with a clear message about the resulting context.
- `-c` is the total across `-np` slots, so one request gets 32,768 tokens
  with the specified values. The tool docs use that number, and
  `healthcheck.sh` prints what each server actually reports.
- The CLI installed by `pip install vastai` is called `vastai`;
  `bootstrap.sh` also links it as `vast`, and the scripts accept either.
- `huggingface_hub` is installed because the spec lists it, but nothing uses
  it and `HF_HUB_OFFLINE=1` is set. Python tools live in a venv at
  `/workspace/venv` so they survive a container rebuild.

**Windows side**

- `windows/config.yaml` uses LiteLLM's `os.environ/POD_KEY` form for the
  spec's `${POD_KEY}`, and adds `general_settings.master_key`, so no secret
  is ever written into the config file. `start-litellm.ps1` supplies the
  values from `.env`.
- `tunnel.ps1` adds four ssh options to the specified command for
  unattended use: `BatchMode=yes` (never prompt), `ConnectTimeout=15`,
  `IdentitiesOnly=yes`, and a dedicated `UserKnownHostsFile` under
  `C:\foundry\keys\`. It re-reads `.env` on every reconnect.
- The tasks are registered as "Run whether user is logged on or not" with
  "Do not store password" (S4U), so the installer never handles your
  password; `-PromptForPassword` switches to the stored-password variant.
- Besides Task Scheduler's restart-on-failure, each task has a 5-minute
  repeating trigger as a safety net, and each script loops internally.
- `install.ps1` restricts `.env` and the SSH key to you, SYSTEM and
  Administrators (Windows OpenSSH refuses keys readable by others).

**Not verified on real hardware**

- The pod scripts were exercised end to end against a stand-in
  `llama-server` and a stand-in `vast` CLI (start, health, out-of-memory
  halving, idle stop, pause file, failed-stop retry, stale PID files,
  overlapping starts), not on a GPU.
- The PowerShell scripts were written for Windows PowerShell 5.1 and
  reviewed by hand, but have **not been executed**; expect to iron out small
  issues on the first `install.ps1` run.
- Phase 2: see the status note at the top of [heavy/README.md](heavy/README.md).
  Its start/stop scripts are bash and do not run natively on this box.
- Cursor's built-in chat cannot use a localhost endpoint (its requests come
  from Cursor's servers). Use Cline or Roo Code inside Cursor instead; see
  [tools/endpoint.md](tools/endpoint.md).
