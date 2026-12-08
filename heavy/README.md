# The heavy tier (2x GPU instance)

A second, separate Vast.ai instance with **two GPUs** that serves one large
model. It is optional and independent of the A6000 pool: it has its own
tunnel, its own idle watchdog and its own bot commands, and it may run at
the same time as a pool member.

**Status.** The pieces in this folder and their Windows and bot
counterparts were written without access to the instance. They are tested
against stand-ins (a mock model server, mock Vast API, mock CLI); none of
them has run on the real instance yet. Section 8 lists exactly what is and
is not verified. Do section 3's checks before you rely on the auto-stop.

## 1. How it fits together

```
tools -> localhost:4000   LiteLLM proxy, model "heavy"
      -> localhost:8000   SSH tunnel, task FoundryTunnelHeavy (windows\tunnel-heavy.ps1)
      -> heavy instance   127.0.0.1:8000, one model server, 2 GPUs
```

| Piece | Where it runs | What it does |
|-------|---------------|--------------|
| `/workspace/start-heavy.sh` | heavy instance | Starts the model server. **It lives on the instance and is not in this repo.** `/root/onstart.sh` runs it at every boot. |
| `/workspace/heavy-watchdog.sh` | heavy instance | Stops the instance after 25 idle minutes. From this repo: `heavy/heavy-watchdog.sh`. |
| `FoundryTunnelHeavy` | Windows box | Forwards `127.0.0.1:8000` to the instance's `127.0.0.1:8000`, reconnecting forever. |
| Telegram bot | Windows box | `/start heavy`, `/stop heavy`, `/health heavy`; `/status` shows the heavy instance under the pool. |
| LiteLLM proxy | Windows box | Exposes the server as model `heavy` once you add the route (section 5). |

About the model server, as set up on the instance by its owner:

- It is one `llama-server`-style process bound to `127.0.0.1:8000`, using
  both GPUs. Nothing listens on a public address.
- It runs with **DSpark**: speculative decoding with a small drafter model.
  The drafter proposes the next tokens and the main model checks them, so
  the answers are the same as without it and generation is faster. The
  drafter is one more model file next to the main one.
- Measured speed on this instance: about **62 tokens per second**. That is
  the owner's measurement; nothing in this repo measures it.
- The model files are yours and stay on the instance. This repo does not
  name them, download them or replace them.

The heavy instance and a pool member serve different models through
different tunnels, so **both may run at once**. The bot only makes sure the
heavy instance itself is never started twice.

## 2. Cost protection

Two GPUs cost more per hour than an A6000. Three things keep the instance
from running paid and unused:

1. **The idle watchdog on the instance** (section 3). It stops the instance
   after 25 minutes without a request, also when the model server crashed
   or never loaded. This is the one that matters; the other two only help.
2. **The bot cancels a start that did not work.** If the instance does not
   reach "running", `/start heavy` sets it back to stopped and confirms it.
3. **The bot checks the watchdog.** When the instance comes up, and on
   `/health heavy`, the bot asks the instance whether the watchdog is
   running and warns you if it is not.

A stopped instance still bills a storage fee for its disk until you destroy
it. Destroying it deletes the model files.

## 3. Install the idle watchdog on the instance (once)

You need the instance running and its SSH address. Either send
`/start heavy` to the bot (it writes `HEAVY_SSH_HOST` and `HEAVY_SSH_PORT`
into `C:\foundry\.env`), or take host and port from the instance's
**Connect** button in the Vast console.

**[PowerShell]** Copy the two scripts and run the installer. Replace
`<host>` and `<port>`:

```powershell
scp -i C:\foundry\keys\vast_key -P <port> C:\foundry\heavy\heavy-watchdog.sh C:\foundry\heavy\install-watchdog.sh root@<host>:/workspace/
ssh -i C:\foundry\keys\vast_key -p <port> root@<host> "bash /workspace/install-watchdog.sh"
```

The installer:

1. keeps the script as `/workspace/heavy-watchdog.sh`;
2. creates `/workspace/heavy-watchdog.env` with its settings;
3. adds three marked lines at the top of `/root/onstart.sh` and of
   `/workspace/start-heavy.sh`, so the watchdog starts at every boot,
   **before** the model server (a model that never loads must still end in
   a stop). The original of each file is kept next to it as
   `<name>.before-watchdog`;
4. checks the watchdog and starts it.

It is safe to run again, for example after pulling a new version.

### Check it: three things, in this order

**a. It can stop the instance and can see the server.** On the instance
(`ssh -i C:\foundry\keys\vast_key -p <port> root@<host>`):

```bash
bash /workspace/heavy-watchdog.sh --check
```

Expected, with the model server loaded:

```
[heavy-watchdog] ok: can stop the instance: mode=slots url=http://127.0.0.1:8000/slots idle_limit=1500s ...
[heavy-watchdog] ok: can see the server's activity (slots readable; idle right now)
```

If the second line says `PROBLEM: cannot see the server's activity`, the
watchdog still works as a cost guard, but it would stop the instance after
25 minutes **even while you are using it**. The line names the cause:

| It says | Fix, in `/workspace/heavy-watchdog.env` |
|---------|------------------------------------------|
| `answered HTTP 401` | Set `HEAVY_KEY=` to the server's API key. |
| `answered HTTP 000` | The server is not up (still loading?) or `HEAVY_PORT` is wrong. |
| `answered HTTP 404` or `501`, or "not with llama-server slot data" | This server has no `/slots` endpoint. Use `HEAVY_WATCH_MODE=gpu` (busy while a GPU is working) or, if it has a Prometheus `/metrics` page, `HEAVY_WATCH_MODE=metrics`. |

After a change, run `bash /workspace/install-watchdog.sh` again (it re-runs
the check and restarts the watchdog).

**b. It really sees a request.** While a long answer is being generated:

```bash
bash /workspace/heavy-watchdog.sh --status
```

must print `watchdog: running (pid ...) - active`. If it shows `idle ...`
during a request, it cannot see the work: fix the mode as in the table.

**c. It survives a restart.** Stop and start the instance once
(`/stop heavy`, `/start heavy`). The bot's "is live" message must end with
`Idle watchdog: running ...`. If it ends with
`WARNING: no idle watchdog is running on it`, the start scripts on the
instance were replaced at boot: add the line from "By hand" below to the
instance's **On-start Script** in the Vast console.

Optional, to watch it stop the instance: set `IDLE_LIMIT=120s` and
`WATCHDOG_BOOT_GRACE=0` in `/workspace/heavy-watchdog.env`, run
`bash /workspace/heavy-watchdog.sh --daemon`, wait two idle minutes, then
put the values back.

### Settings: `/workspace/heavy-watchdog.env` (on the instance)

| Setting | Default | Meaning |
|---------|---------|---------|
| `IDLE_LIMIT` | `25m` | idle time before the instance stops itself (`1500`, `120s`, `25m`, `1h`) |
| `WATCHDOG_BOOT_GRACE` | `10m` in the file the installer writes | extra time before the idle timer starts, to cover the model load |
| `CHECK_INTERVAL` | `60` | seconds between checks |
| `HEAVY_PORT` | `8000` | port of the model server |
| `HEAVY_KEY` | empty | the server's API key, if it has one |
| `HEAVY_WATCH_MODE` | `slots` | `slots`, `metrics` or `gpu` (see the table above) |
| `HEAVY_GPU_BUSY_PERCENT` | `10` | `gpu` mode: busy at or above this utilization |
| `HEAVY_ID` | empty | only needed if the instance cannot tell its own id |

The instance identifies itself and authenticates with the `CONTAINER_ID`
and `CONTAINER_API_KEY` that Vast puts into every instance, so **your Vast
account key is not needed on the instance and should not be copied
there**. The watchdog can only ever stop the instance it runs on. It uses
the `vastai` command when it is installed (`vast stop instance <id>`), and
otherwise sends the same request to the Vast API with `curl`.

Useful commands on the instance:

```bash
bash /workspace/heavy-watchdog.sh --status     # running? idle for how long?
tail -n 20 /workspace/logs/heavy-watchdog.log  # what it has been doing
touch /workspace/DISABLE_WATCHDOG              # pause: it will NOT stop the instance
rm /workspace/DISABLE_WATCHDOG                 # resume (the idle timer starts from zero)
```

### By hand (if you do not want the installer to edit your scripts)

```bash
bash /workspace/install-watchdog.sh --no-hook
```

installs and starts the watchdog without touching any file of yours. Then
add this line yourself, before the line that starts the model server, to
`/workspace/start-heavy.sh`, to `/root/onstart.sh`, or to the instance's
On-start Script in the Vast console:

```bash
bash /workspace/heavy-watchdog.sh --daemon || echo 'WARNING: the heavy watchdog did not start' >&2
```

To remove everything again: `bash /workspace/install-watchdog.sh --uninstall`.

## 4. The tunnel on the Windows box

**[PowerShell]** Put the heavy values into `C:\foundry\.env` (section 4 of
`.env.example` explains each):

```
HEAVY_ID=<the instance id>
HEAVY_KEY=<the model server's API key>
HEAVY_SSH_HOST=
HEAVY_SSH_PORT=
HEAVY_SSH_USER=root
HEAVY_PORT=8000
HEAVY_LOCAL_PORT=8000
```

Leave `HEAVY_SSH_HOST` and `HEAVY_SSH_PORT` empty if you use the bot: it
fills them in on `/start heavy` and updates them whenever the address
changes. Without the bot, copy them from the **Connect** button in the Vast
console each time they change. Do not add the heavy id to `VAST_POOL`.

**[PowerShell, admin]** Run the installer again. With `HEAVY_ID` set it
registers and starts a hidden task `FoundryTunnelHeavy`, with the same
settings as `FoundryTunnel` (at startup, whether you are logged on or not,
restarted on failure):

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\install.ps1
```

While the heavy instance is stopped, the tunnel simply fails to connect and
tries again every 10 seconds. That is normal and costs nothing. Check it
while the instance is up:

```powershell
Get-Content C:\foundry\logs\tunnel-heavy.log -Tail 5
curl.exe -s http://127.0.0.1:8000/health
```

To remove the task: put the `${HEAVY_ID}` placeholder back in `.env` and
re-run `install.ps1`.

## 5. The `heavy` route in the proxy (once)

1. Open `C:\foundry\heavy\config-heavy.yaml` and copy the entry that starts
   with `- model_name: heavy`.
2. Paste it into `C:\foundry\windows\config.yaml`, inside `model_list:`,
   after the `fast` entry, with the same indentation as the other entries.
3. Make sure `HEAVY_KEY` is set in `C:\foundry\.env`.
4. Restart the proxy. **[PowerShell, admin]**

   ```powershell
   Stop-ScheduledTask FoundryLiteLLM; Start-ScheduledTask FoundryLiteLLM
   ```

`heavy` then appears in `/v1/models` next to `brain`, `vision` and `fast`.
While the heavy instance is stopped, requests for `heavy` fail fast with a
connection error; the other three models are unaffected.

In your tools, add a profile like the others with model `heavy`. Set its
context window to what the server reports for one request, not to a number
from this repo.

## 6. Daily use

From Telegram ([telegram/README.md](../telegram/README.md) for the setup):

| Command | What it does |
|---------|--------------|
| `/start heavy` | Starts the heavy instance, points the tunnel at it, waits for the model server, and reports when it answers, together with the state of the idle watchdog. |
| `/stop heavy` | Stops the heavy instance and confirms once it has stopped. It also cancels a `/start heavy` that is still in progress. |
| `/health heavy` | Whether the model server answers through the tunnel, and the watchdog's status line. |
| `/status` | The pool as before, then one line for the heavy instance (state and price), and whether its server answers while it runs. |

Plain `/start` and `/stop` still mean the A6000 pool. They never touch the
heavy instance; the answer to `/stop` reminds you when heavy is still up.

What it looks like:

```
Heavy: starting heavy (12345678). I will message you when the model server answers.
Heavy: heavy (12345678) is running (took 1m 40s). Waiting for the tunnel and the model server.
Heavy: heavy (12345678) is live (6m 10s after /start heavy): model server ok. It costs $1.200/h until it stops. Idle watchdog: running (pid 4321) - idle 0s of 1500s.
```

When the watchdog stops it later:

```
Heavy: heavy (12345678) is now STOPPED (was running). If you did not stop it, the idle watchdog did.
```

The name (`heavy` here) is the instance's label in Vast; without a label it
shows as `instance 12345678`.

What the bot guarantees for heavy:

- **It is never started twice.** A running instance is used as it is, a
  start that is already under way (also one from the console) is waited
  for, and a second `/start heavy` while one is in progress is answered
  with who started it.
- **A failed start is cancelled** and confirmed stopped, so it does not come
  up later with nobody waiting.
- **It rewrites two lines of `.env`** when the instance comes up:
  `HEAVY_SSH_HOST` and `HEAVY_SSH_PORT`. The tunnel follows within seconds.

Without the bot: start and stop the instance in the Vast console, and keep
`HEAVY_SSH_HOST` / `HEAVY_SSH_PORT` in `.env` current by hand. The tunnel
and the watchdog work the same either way.

## 7. What the instance must provide

`/workspace/start-heavy.sh` belongs to the instance, not to this repo, so
these are the things the rest depends on. Check them when you change it:

- The server binds **`127.0.0.1`**, port 8000. Never `0.0.0.0`.
- `/root/onstart.sh` (or the instance's On-start Script) runs it at every
  boot. The bot only starts the instance; it does not start the server.
- For the watchdog: the server answers `GET /slots` in llama-server's
  format, which `llama-server` does when started with `--slots` (and with
  the API key, if it has one). If your server has no such endpoint, use
  another `HEAVY_WATCH_MODE` (section 3).
- For the bot: `GET /health` returns 200 once the model is loaded (503
  while loading). A server without `/health` is also accepted if
  `/v1/models` answers.

## 8. What is tested, and what is not

Tested here, against stand-ins only:

- `heavy-watchdog.sh` and `install-watchdog.sh`: 35 tests with a mock model
  server, a mock Vast API and a mock `vastai` command (idle stop, busy
  server left alone, stop through the CLI and through the API, a server
  that cannot be seen, the three watch modes, pause file, daemon, the edits
  to the start scripts). Run them on Linux or macOS:
  `python -m unittest discover -s heavy/tests`
- The bot's heavy commands: part of
  `python -m unittest discover -s telegram/tests`.

Not tested:

- The two shell scripts were tested on macOS only (bash 3.2). On the
  instance they run under Linux, where two small branches are used that the
  tests did not reach: detaching the background watchdog with `setsid`, and
  reading the instance's id and key from `/proc/1/environ`.
- **Nothing has run on the real instance.** In particular, whether its
  model server answers `/slots` and `/health` the way llama-server does is
  an assumption; section 3's checks settle it in two minutes.
- Whether Vast keeps edits to `/root/onstart.sh` across a stop and start.
  That is why the installer also edits `/workspace/start-heavy.sh`, and why
  check **c** in section 3 exists.
- That the instance's own `CONTAINER_API_KEY` is allowed to stop it. The
  A6000 watchdog relies on the same thing; `--check` confirms a key exists,
  not that Vast accepts it. The optional two-minute test in section 3 does.
- `windows\tunnel-heavy.ps1` and the changes to `install.ps1` /
  `uninstall.ps1` have not been executed (no PowerShell on the development
  machine). The tunnel script is `tunnel.ps1` with other setting names and
  one forwarded port.
- The 62 tokens per second figure and the DSpark setup are reported by the
  instance's owner, not measured or configured by anything here.

## 9. Troubleshooting

| Symptom | What to do |
|---------|------------|
| `/start heavy`: "did not start: not running after ..." | While an instance is stopped its GPUs can be rented by someone else; it cannot start until they are free. The bot cancelled the start. Try again later. |
| "is running, but the model server does not answer" | The instance is up and billing. `/health heavy`, then on the instance read the server's log; `Get-Content C:\foundry\logs\tunnel-heavy.log -Tail 20` shows whether the tunnel connected. The watchdog stops it after the idle limit if nothing is fixed. |
| "WARNING: no idle watchdog is running on it" | Section 3. Until it is installed, stop the instance yourself with `/stop heavy`. |
| "I could not check its idle watchdog" | The bot could not reach the instance over SSH (the message says why). `/health heavy` tries again. |
| The instance stops while you are using it | The watchdog cannot see the requests. On the instance: `bash /workspace/heavy-watchdog.sh --check` and the table in section 3. |
| The instance stopped during the model load | Loading took longer than `WATCHDOG_BOOT_GRACE` plus `IDLE_LIMIT`. Raise `WATCHDOG_BOOT_GRACE` in `/workspace/heavy-watchdog.env`. |
| `tunnel-heavy.log`: "HEAVY_SSH_HOST is not set" | Send `/start heavy`, or fill in host and port by hand (section 4). |
| `tunnel-heavy.log`: "REMOTE HOST IDENTIFICATION HAS CHANGED" | The address now belongs to another machine. Delete the matching line from `C:\foundry\keys\known_hosts` (or the file); the tunnel reconnects by itself. |
| `heavy` missing from `/v1/models` | The entry was not pasted into `windows\config.yaml` (section 5), or the `FoundryLiteLLM` task was not restarted afterwards. |
| Port 8000 is already used on the Windows box | Set `HEAVY_LOCAL_PORT` in `.env` to a free port and use the same port in the `api_base` of the `heavy` entry in `windows\config.yaml`. |

## 10. Changed from the earlier design

This folder used to describe a 4x H200 tier that was never rented. What
changed:

- The instance has 2 GPUs and one llama-server-style server instead of
  vLLM or SGLang across four GPUs.
- `heavy/start-heavy.sh` and `heavy/stop-heavy.sh` (bash scripts for a
  Linux or macOS client) are gone. The bot's `/start heavy` and
  `/stop heavy` and the `FoundryTunnelHeavy` task replace them, and the
  name `start-heavy.sh` now only means the script on the instance.
- The tunnel's local port is 8000 (was 8010), and it is a permanent task
  instead of something to re-open by hand.
- The watchdog is its own self-contained script and reads `/slots`; the
  A6000 pods keep `pod/watchdog.sh`.
