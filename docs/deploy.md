# Deploying Foundry (native Windows + Vast.ai pod)

For the Windows box that cannot run WSL2 (Windows Server 2019, build 17763).
Everything on the Windows side is plain PowerShell plus two Task Scheduler
tasks. No WSL, no Docker, no Linux knowledge needed on the box.

What ends up running:

| Where        | What                                             | How it is kept running          |
|--------------|--------------------------------------------------|---------------------------------|
| Windows box  | SSH tunnel to the pod (`windows\tunnel.ps1`)      | scheduled task `FoundryTunnel`  |
| Windows box  | LiteLLM proxy on `http://localhost:4000/v1`       | scheduled task `FoundryLiteLLM` |
| Windows box  | optional: Telegram control bot (`telegram\foundry_bot.py`) | scheduled task `FoundryBot` |
| Vast.ai pod  | three llama-servers + idle watchdog (`pod/*.sh`)  | started by the pod's on-start script |

Every command block says where to type it: **[PowerShell]** is a normal
PowerShell window on the Windows box, **[PowerShell, admin]** is one opened
with "Run as administrator", **[pod]** is a shell on the Vast instance.

---

## Part A: the Windows box

### 1. Prerequisites

**[PowerShell]** check all three:

```powershell
git --version
python --version
ssh -V
```

| Needs                         | If missing                                                                 |
|-------------------------------|----------------------------------------------------------------------------|
| Git for Windows               | install from https://git-scm.com/download/win                              |
| Python **3.10 or newer** on PATH (the box has 3.12.10) | install from https://www.python.org/downloads/windows/ and tick "Add python.exe to PATH" |
| OpenSSH client 7.6 or newer   | **[PowerShell, admin]** `Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0` |

The box needs outbound internet for `pip` (one time) and for SSH to the pod.
No inbound ports are opened, and nothing listens on anything but `127.0.0.1`.

### 2. Get the repo to `C:\foundry`

**[PowerShell]**

```powershell
git clone https://github.com/solersol/foundry.git C:\foundry
```

If the repository is set to private, Git asks you to sign in to GitHub the
first time (a browser window opens; sign in as the account that owns the
repo). While it is public, no sign-in is needed.
If you have the repo as a folder or zip instead, copy it so that
`C:\foundry\windows\install.ps1` exists.

Use exactly `C:\foundry`. The scripts work from wherever they sit, but the
path must not contain spaces, and this guide assumes `C:\foundry`.

### 3. Create the SSH key and give it to Vast

**[PowerShell]**

```powershell
New-Item -ItemType Directory -Force C:\foundry\keys | Out-Null
ssh-keygen -t ed25519 -f C:\foundry\keys\vast_key -C foundry
```

When it asks for a passphrase, **press Enter twice (no passphrase)**. The
tunnel runs as a hidden background task and cannot type one. `install.ps1`
later restricts the key file so only you, SYSTEM and Administrators can read
it.

Show the public half and copy the single line it prints:

```powershell
Get-Content C:\foundry\keys\vast_key.pub
```

In the Vast.ai console: **Keys → SSH Keys → New**, paste it, save.

Do this **before** creating the instance: Vast copies your account's keys
into an instance when it is created. (For an instance that already exists,
add the key from the instance card's key/SSH button instead.)

### 4. Rent the instance (manual, in the Vast console)

| Setting        | Value                                                                  |
|----------------|------------------------------------------------------------------------|
| GPU            | 1x RTX A6000 (48 GB)                                                   |
| Pricing        | **On-demand**. Never interruptible/bid.                                |
| Disk           | **260 GB or more** (cannot be grown later)                             |
| Image/template | a CUDA **devel** image, e.g. `nvidia/cuda:12.4.1-devel-ubuntu22.04`. "runtime" images cannot build llama.cpp. |
| Launch mode    | SSH                                                                    |
| Ports          | none. Do not open or map any ports.                                    |

When it is running, click the instance's **SSH** button. It shows something
like `ssh -p 41022 root@203.0.113.7`. Note the port and the address, and the
instance id (the number on the card).

> From this moment the instance bills by the hour. Until `start-servers.sh`
> has run once (Part B), nothing stops it automatically. If you have to walk
> away before finishing Part B, stop it in the console.

### 5. Create `.env`

**[PowerShell]**

```powershell
Copy-Item C:\foundry\.env.example C:\foundry\.env
notepad C:\foundry\.env
```

Fill in section 1 and 2. To generate the two keys, run this twice
(**[PowerShell]**):

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); -join ($b | ForEach-Object { $_.ToString('x2') })
```

| Variable             | Value                                                        |
|----------------------|--------------------------------------------------------------|
| `POD_KEY`            | first generated value                                        |
| `LITELLM_MASTER_KEY` | `sk-` followed by the second generated value                 |
| `VAST_SSH_IP`        | the address from the SSH button                              |
| `VAST_SSH_PORT`      | the port from the SSH button                                 |
| `VAST_SSH_USER`      | `root` (already filled in)                                   |
| `VAST_SSH_KEY`       | `C:\foundry\keys\vast_key` (already filled in)               |

Everything else can stay as it is. Save and close Notepad.

### 6. Run the installer

**[PowerShell, admin]**, logged in as the account you normally use on this
box (the tasks will run as that account):

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\install.ps1
```

It checks that `python` exists and is 3.10+, creates the venv with
`python -m venv C:\foundry\.venv`, installs `litellm[proxy]` (several
minutes), restricts permissions on `.env` and the key, registers the two
tasks, starts them, and tests the proxy. The run should end with:

```
LiteLLM proxy : UP at http://localhost:4000/v1
models        : brain, vision, fast
tunnel        : not connected to a healthy pod yet. ...
```

The tunnel line is expected at this point: the pod has no servers yet.

If the tasks do not start at boot on a domain-joined box, re-run with
`-PromptForPassword` (stores your Windows password with the tasks, the
classic "Run whether user is logged on or not"). The default uses the same
setting with "Do not store password", which needs no password.

It is safe to re-run `install.ps1` any time, for example after `git pull`.

### 7. Verify the tasks in Task Scheduler

Open **Task Scheduler** (`taskschd.msc`) → **Task Scheduler Library**.

The tasks are registered as **hidden**, so first tick **View → Show Hidden
Tasks**. You should then see:

| Task             | Status  | Triggers                          | "Run whether user is logged on or not" |
|------------------|---------|-----------------------------------|----------------------------------------|
| `FoundryTunnel`  | Running | At system startup; every 5 min    | yes                                    |
| `FoundryLiteLLM` | Running | At system startup; every 5 min    | yes                                    |

The 5-minute trigger is a safety net: it does nothing while the task is
running (the task is set to "do not start a new instance") and restarts it
within 5 minutes if it ever dies. Each task is also set to restart itself on
failure, and each script reconnects/restarts internally (tunnel after 10 s,
proxy after 5 s).

The same check from **[PowerShell]**:

```powershell
Get-ScheduledTask FoundryTunnel, FoundryLiteLLM | Select-Object TaskName, State
```

Both should say `Running`. Logs are in `C:\foundry\logs\`:

| File               | Contents                                            |
|--------------------|-----------------------------------------------------|
| `tunnel.log`       | every connection attempt and why ssh exited         |
| `litellm.log`      | proxy starts/restarts                               |
| `litellm.err.log`  | the proxy's own log (requests, errors)              |

Controlling them by hand (**[PowerShell, admin]**):

```powershell
Stop-ScheduledTask FoundryTunnel;  Start-ScheduledTask FoundryTunnel     # reconnect now
Stop-ScheduledTask FoundryLiteLLM; Start-ScheduledTask FoundryLiteLLM    # reload config.yaml / .env
```

To remove everything from the Windows box:
`powershell -ExecutionPolicy Bypass -File C:\foundry\windows\uninstall.ps1`
(keeps `.env`, your key and the venv; see the options at the top of that
file).

---

## Part B: the pod

Do this once per instance. Set these three variables in the PowerShell window
you use for the rest of Part B (**[PowerShell]**, with your values):

```powershell
$IP   = "203.0.113.7"
$PORT = "41022"
$KEY  = "C:\foundry\keys\vast_key"
```

### 8. Copy the pod scripts to the instance

```powershell
ssh -i $KEY -p $PORT root@$IP "mkdir -p /workspace/foundry"
scp -i $KEY -P $PORT -r C:\foundry\pod C:\foundry\lib root@${IP}:/workspace/foundry/
```

The first `ssh` asks whether to trust the host; answer `yes`. Only `pod` and
`lib` are copied. Your `.env`, key and venv stay on the Windows box.

### 9. Give the pod its `.env`

The pod needs exactly one secret: `POD_KEY`, the same value as in
`C:\foundry\.env`. Replace `PASTE_POD_KEY_HERE`:

```powershell
ssh -i $KEY -p $PORT root@$IP "umask 077; echo 'POD_KEY=PASTE_POD_KEY_HERE' > /workspace/foundry/.env"
```

Do not copy `C:\foundry\.env` to the pod: it contains the proxy's master
key, which a rented machine has no reason to hold.

### 10. Bootstrap (builds llama.cpp, about 10 to 20 minutes)

```powershell
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/bootstrap.sh"
```

It installs build tools, builds `llama-server` with CUDA into
`/workspace/bin/`, installs the Vast CLI, and creates the folders. At the
end it lists which model files it found (none yet). Safe to re-run; it skips
the build once the binary exists.

### 11. Place your model files

The model weights are yours to provide. Nothing in this setup path downloads
models. Put them here on the pod:

| Role   | Directory on the pod          | Files                                     |
|--------|-------------------------------|-------------------------------------------|
| brain  | `/workspace/models/brain/`    | one `*Q4_K_M*.gguf` (~16 GB)              |
| vision | `/workspace/models/vision/`   | `*Q4_K_M*.gguf` (~5 GB) and `mmproj*.gguf` |
| fast   | `/workspace/models/fast/`     | one `*Q4_K_M*.gguf` (~2 GB)               |

If the files are on the Windows box, upload them like this (one command per
file, with your paths):

```powershell
scp -i $KEY -P $PORT "D:\models\your-brain-model-Q4_K_M.gguf" root@${IP}:/workspace/models/brain/
scp -i $KEY -P $PORT "D:\models\your-vision-model-Q4_K_M.gguf" root@${IP}:/workspace/models/vision/
scp -i $KEY -P $PORT "D:\models\mmproj-your-vision-model.gguf" root@${IP}:/workspace/models/vision/
scp -i $KEY -P $PORT "D:\models\your-fast-model-Q4_K_M.gguf" root@${IP}:/workspace/models/fast/
```

File names do not matter beyond the patterns in the table (matching ignores
upper/lower case). If a directory holds several matches, the largest is used.

### 12. Start the servers

```powershell
ssh -i $KEY -p $PORT root@$IP "/workspace/foundry/pod/start-servers.sh"
```

It starts the idle watchdog, then loads brain, vision and fast one after the
other (a few minutes), and prints a health table ending in
`RESULT: 3/3 servers healthy`.

If a file is missing it says exactly which one and starts nothing.

### 13. Make the servers start by themselves

In the Vast console, edit the instance and set its **On-start Script** to:

```bash
#!/bin/bash
mkdir -p /workspace/logs
if [ -x /workspace/foundry/pod/start-servers.sh ]; then
  /workspace/foundry/pod/start-servers.sh >> /workspace/logs/onstart.log 2>&1
fi
```

From then on, pressing **Start** on the instance is all it takes: the
servers and the watchdog come up on their own, and the tunnel on the Windows
box reconnects by itself.

### 14. Confirm end to end

Back on the Windows box, **[PowerShell]** (your master key in place of
`sk-...`):

```powershell
curl.exe -H "Authorization: Bearer sk-..." http://localhost:4000/v1/models
```

Then run the acceptance tests in the main [README](../README.md#acceptance-tests)
and set up your tools: [tools/cline.md](../tools/cline.md),
[tools/roo.md](../tools/roo.md), [tools/endpoint.md](../tools/endpoint.md).

### 15. Optional: the Telegram bot

To see the instance state and start/stop it from your phone, follow
[telegram/README.md](../telegram/README.md). It adds two lines to
`C:\foundry\.env` and a re-run of `install.ps1`, which then registers a
third hidden task, `FoundryBot`, next to the two from step 7.

### 16. Optional: spare instances (the pool)

A stopped instance can become unstartable when someone else rents its GPU.
To have spares on other hosts that `/start` fails over to, and to set them
up with one command, follow [pool.md](pool.md).

### 17. Optional: the heavy tier

To use a second, larger instance (2 GPUs, one model, model name `heavy`)
next to the pool, follow [heavy/README.md](../heavy/README.md). It adds the
`HEAVY_*` lines to `C:\foundry\.env`, a hidden task `FoundryTunnelHeavy`
through a re-run of `install.ps1`, and an idle watchdog that you install on
that instance once.

---

## After an instance restart: has the SSH address changed?

Vast can give a restarted instance a different SSH port (and sometimes
address). If `C:\foundry\logs\tunnel.log` keeps showing "Connection refused"
or timeouts while the instance is running:

1. Click the instance's **SSH** button in the Vast console and compare.
2. Update `VAST_SSH_IP` / `VAST_SSH_PORT` in `C:\foundry\.env` and save.

That is all. `tunnel.ps1` re-reads `.env` before every attempt, so it picks
up the new values within 10 seconds. No reinstall, no task restart.

## If the container was rebuilt

`/workspace` (models, the built `llama-server`, the scripts, logs) survives
instance stop/start. If Vast ever rebuilds the container itself, system
packages are gone but `/workspace` is not. One command restores everything:

```powershell
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/bootstrap.sh && /workspace/foundry/pod/start-servers.sh"
```
