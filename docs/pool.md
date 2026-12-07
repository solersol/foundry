# The instance pool: failover and provisioning

## Why a pool

A Vast instance that is **stopped** keeps its disk, but its GPU goes back on
the market. If someone else rents that GPU, your instance cannot start until
they are done, which can be hours or days. One instance alone can therefore
be unstartable exactly when you want to work.

The pool is a short list of interchangeable instances on **different
hosts**. Each one is fully set up (llama.cpp built, models on disk) and
normally stopped. `/start` in Telegram tries them in order until one runs.

| Term            | Meaning |
|-----------------|---------|
| member          | one instance in the pool |
| active member   | the member the tunnel currently points at (`VAST_ID` in `.env`; marked `*` in `/status`) |
| spare           | a stopped member waiting its turn. It bills only for its disk. |

Everything on the Windows box is as before: one tunnel, one proxy, one
endpoint (`http://localhost:4000/v1`). Only the instance behind the tunnel
changes.

## How the bot uses the pool

Settings, in `C:\foundry\.env`:

```
VAST_POOL=12345678,23456789,34567890
```

Instance ids, separated by commas. **The order is the failover priority.**
The bot reads this line again every time it needs it, so after editing it
you do not restart anything. Without `VAST_POOL`, the pool is the single
instance `VAST_ID`, and everything below still applies to that one.

| Command   | With a pool |
|-----------|-------------|
| `/status` | one line per member: name, id, state, price per hour; `*` marks the active one |
| `/start`  | brings the stack up, with failover (below) |
| `/stop`   | stops the active member only |
| `/health` | the active member's healthcheck |

What `/start` does:

1. Reads the state of every member. If one is **already running**, it uses
   that one and starts nothing.
2. Otherwise it asks Vast to start the first member and waits up to 5
   minutes for it to run.
3. If that member does not come up, the bot **cancels the start and waits
   until Vast confirms it**, then tries the next member.
4. When a member runs, the bot reads its SSH address from the Vast API and
   rewrites three lines of `.env`: `VAST_ID`, `VAST_SSH_IP`,
   `VAST_SSH_PORT`. The tunnel task re-reads `.env` before every connection
   attempt, so it follows within seconds. Nothing else in `.env` changes.
5. It waits (up to 15 minutes) until brain, vision and fast answer through
   the tunnel, then tells you which member is live.
6. If every member fails, it lists each member's state and the reason.

**Two members never run at once.** The bot starts a member only when it
knows that no other member is running or about to run. If it cannot read a
member's state, or cannot confirm that a failed start was cancelled, it
stops and tells you instead of risking a second running instance. If you
start a second member yourself in the Vast console, the bot warns you.

Messages you get without asking:

- a member changed between running and stopped (for example the idle
  watchdog stopped it);
- **no pool member is running any more**;
- two members are running at once.

If a member is started from the Vast console, the bot notices within a
minute, points the tunnel at it and tells you.

## The model list

Provisioning downloads the model files onto the new instance. Which files is
up to you and is **not** part of this repo: you list them in a file on the
Windows box that Git ignores.

```
MODEL_SPECS_FILE=C:\foundry\models.txt
```

(That path is the default; the line is only needed for a different one.)
One line per download:

```
<huggingface repo>  <include-pattern>  <role>
```

- `<huggingface repo>`: `owner/name`
- `<include-pattern>`: which file(s) of that repo, for example `*Q4_K_M*.gguf`
- `<role>`: `brain`, `vision` or `fast`

Example with placeholder names:

```
# brain
some-owner/some-coder-model-GGUF     *Q4_K_M*.gguf   brain
# vision needs the model and its projector
some-owner/some-vision-model-GGUF    *Q4_K_M*.gguf   vision
some-owner/some-vision-model-GGUF    mmproj*.gguf    vision
# fast
some-owner/some-small-model-GGUF     *Q4_K_M*.gguf   fast
```

Every role needs at least one line. The servers still pick files the way
they always did: the largest `*Q4_K_M*.gguf` in the role's directory, plus
`mmproj*.gguf` for vision. The total has to fit on the disk you ask for (60
GB by default) together with about 5 GB for the build.

This is the only place where anything downloads model weights, and only what
your list names. `bootstrap.sh` and `start-servers.sh` never download.

## Adding a member (automatic)

**[PowerShell]** (no administrator rights needed):

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\provision.ps1 -Member beta
```

`beta` is a name you choose; it becomes the instance's label in Vast and in
the bot's messages. To see what it would rent without renting anything:

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\provision.ps1 -Member beta -DryRun
```

Before you run it: stop the running member (`/stop`). The script refuses to
start while a pool member runs, because the new instance has to run for
about an hour. `-AllowRunningMember` overrides that; you then pay for both.

What it does, and how long it takes:

| Step | What | Time |
|------|------|------|
| 1 | reads `.env` and the model list | seconds |
| 2 | looks up which hosts the existing members are on | seconds |
| 3 | searches offers: 1x RTX A6000, **on-demand**, 60 GB disk, reliability above 0.98, **a different host than every member**, cheapest storage first. Shows the best five and **asks before renting**. | seconds |
| 4 | creates the instance: CUDA devel image, 60 GB, SSH launch mode, label = member name, on-start script | seconds |
| 5 | waits until it runs, works out its SSH address | 2 to 10 min |
| 6 | copies `pod\` and `lib\`, writes the pod's `.env` | seconds |
| 7 | runs `bootstrap.sh` (builds llama.cpp) | 10 to 20 min |
| 8 | downloads the models from your list | depends on size |
| 9 | starts all three servers once as a test, then stops them | 3 to 10 min |
| 10 | stops the instance and prints the id | 1 min |

It ends with the line to put into `.env`:

```
VAST_POOL=12345678,23456789
```

Edit `C:\foundry\.env`, save, send `/status`. The new member is listed.

**If a step fails** after the instance exists, the script stops the instance
(it is not destroyed, and what was done stays on its disk) and prints the
command to continue from where it failed:

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\provision.ps1 -Member beta -InstanceId 23456789
```

Options are listed at the top of `windows\provision.ps1`.

**What it costs.** While it runs, the hourly price shown in step 3. Once it
is a stopped spare, only its disk: the offer line shows the monthly figure
(for example "about $6.00/month for 60 GB while stopped"). Each extra member
adds that amount per month.

### What the pod's `.env` contains

Provisioning writes these lines on the new instance (and nothing else: the
proxy's master key and your Vast key never go to a rented machine):

```
POD_KEY=<the same value as in C:\foundry\.env>
BRAIN_CTX=262144
BRAIN_NP=1
VISION_CTX=32768
FAST_CTX=32768
BRAIN_EXTRA_ARGS=--rope-scaling yarn --rope-scale 2
```

> **This changes the context sizes the tools should use.** With these
> settings one request can use up to 262,144 tokens on `brain` (one slot),
> and 16,384 on `vision` and `fast` (32,768 shared by two slots). The tool
> guides in `tools\` still say 32,768 for all three. Set each tool's context
> window to what `/health` (or `pod/healthcheck.sh`) reports for that model.
> If the brain context does not fit in GPU memory, `start-servers.sh`
> halves it automatically and `/health` shows the smaller number.

## Adding a member by hand (every step)

Use this if `provision.ps1` fails at a step, or if you prefer the console.
The steps have the same numbers as the table above. Wherever a step is done
by hand, you can still let the script do the rest with `-InstanceId`.
Button and field names in the Vast console change now and then; the values
are what matter.

Set these once in the PowerShell window (**[PowerShell]**):

```powershell
[Net.ServicePointManager]::SecurityProtocol = 'Tls12'
$KEY  = "C:\foundry\keys\vast_key"
$vast = (Select-String '^VAST_API_KEY=' C:\foundry\.env).Line.Split('=', 2)[1]
$h    = @{ Authorization = "Bearer $vast" }
$api  = "https://cloud.vast.ai/api/v0"
```

### Step 1: settings

`C:\foundry\.env` needs `VAST_API_KEY` and `POD_KEY`. `C:\foundry\models.txt`
must exist (see "The model list").

### Step 2: which hosts are the members on?

For each id in `VAST_POOL`:

```powershell
(Invoke-RestMethod -Headers $h "$api/instances/12345678/?owner=me").instances |
  Select-Object id, label, host_id, machine_id, actual_status
```

Write down every `host_id` and `machine_id`. In the console, the same
numbers are on the instance card ("Host" and "Machine").

### Step 3: find an offer

Console: **Search** → GPU `RTX A6000`, quantity `1`, **On-demand** (not
Interruptible), disk slider `60 GB`, reliability above 98%. Sort by storage
price. Open each candidate and check that its host and machine are **not**
among the numbers from step 2. A member on the same host as another is
useless as a spare.

Or list candidates from PowerShell:

```powershell
$q = @{ verified = @{ eq = $true }; rentable = @{ eq = $true }; rented = @{ eq = $false }
        gpu_name = @{ eq = "RTX A6000" }; num_gpus = @{ eq = 1 }
        reliability = @{ gt = 0.98 }; disk_space = @{ gte = 60 }
        type = "on-demand"; allocated_storage = 60; limit = 100 } | ConvertTo-Json -Depth 5
(Invoke-RestMethod -Method Post -Headers $h -ContentType "application/json" -Body $q "$api/bundles/").offers |
  Where-Object { -not $_.is_bid } | Sort-Object storage_cost, dph_total |
  Select-Object -First 15 id, host_id, machine_id, storage_cost, dph_total, reliability2, geolocation |
  Format-Table
```

`storage_cost` is dollars per GB per month; `dph_total` is dollars per hour
while running. Leave out every row whose `host_id` or `machine_id` you wrote
down in step 2.

### Step 4: create the instance

Console: press **Rent** on the offer, with these settings:

| Setting         | Value |
|-----------------|-------|
| Image           | a CUDA **devel** image: `nvidia/cuda:12.4.1-devel-ubuntu22.04` |
| Disk            | `60` GB (cannot be grown later) |
| Pricing         | **On-demand**. Never interruptible. |
| Launch mode     | SSH (direct connection, if offered) |
| Ports           | none |
| On-start script | the script in step 9 below |
| Label           | the member name, e.g. `beta` (set on the instance card afterwards) |

Note the new instance id (the number on its card).

### Step 5: wait for it, get its SSH address

When the card says **Running**, press its **SSH** button. It shows
`ssh -p PORT root@ADDRESS`. Set:

```powershell
$IP = "ADDRESS"; $PORT = "PORT"
ssh -i $KEY -p $PORT root@$IP "echo connected"
```

Answer `yes` to the host question. "Permission denied" means the public half
of your key is not on your Vast account (docs\deploy.md, step 3).

### Step 6: copy the scripts, write the pod's `.env`

```powershell
ssh -i $KEY -p $PORT root@$IP "mkdir -p /workspace/foundry"
scp -i $KEY -P $PORT -r C:\foundry\pod C:\foundry\lib root@${IP}:/workspace/foundry/
```

Create `C:\foundry\.env.pod` in Notepad with exactly the six lines from
"What the pod's `.env` contains" above (your real `POD_KEY`), then:

```powershell
scp -i $KEY -P $PORT C:\foundry\.env.pod root@${IP}:/workspace/foundry/.env
ssh -i $KEY -p $PORT root@$IP "chmod 600 /workspace/foundry/.env"
Remove-Item C:\foundry\.env.pod
```

### Step 7: bootstrap

```powershell
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/bootstrap.sh"
```

10 to 20 minutes. Safe to run again if the connection drops.

### Step 8: the models

```powershell
scp -i $KEY -P $PORT C:\foundry\models.txt root@${IP}:/workspace/foundry/models.txt
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/fetch-models.sh /workspace/foundry/models.txt; rm -f /workspace/foundry/models.txt"
```

Safe to run again: files that are already complete are kept. For a repo that
needs a login, put `HF_TOKEN=your_token` in front of `bash` in that command.
You can also copy model files up yourself instead (docs\deploy.md, step 11).

### Step 9: the on-start script

If you did not set it when creating the instance: Vast console → the
instance → edit → **On-start Script**:

```bash
#!/bin/bash
mkdir -p /workspace/logs
if [ -f /workspace/foundry/pod/start-servers.sh ]; then
  bash /workspace/foundry/pod/start-servers.sh >> /workspace/logs/onstart.log 2>&1
fi
```

Without it the servers do not start when the bot starts the instance, and
the idle watchdog does not run either.

### Step 10: test, stop, add to the pool

```powershell
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/start-servers.sh"
```

It must end with `RESULT: 3/3 servers healthy`. Then stop the servers and
the instance:

```powershell
ssh -i $KEY -p $PORT root@$IP "bash /workspace/foundry/pod/stop-servers.sh --all"
Invoke-RestMethod -Method Put -Headers $h -ContentType "application/json" -Body '{"state":"stopped"}' "$api/instances/23456789/"
```

(or press **Stop** on its card). Check that the card says **Stopped**. Then
add the id to `VAST_POOL` in `C:\foundry\.env` and send `/status`.

## Destroying an old member: checklist

Destroying is permanent: the disk, the built llama.cpp and the downloaded
models are gone, and the storage bill for it ends. Do it in this order.

1. **Check the pool first.** Send `/status`. You need at least one *other*
   member that works.
2. **Prove the other member starts.** If the member you want to destroy is
   the active one (marked `*`): send `/stop`, wait for the confirmation.
   Then take its id out of `VAST_POOL` in `C:\foundry\.env` (step 4) and
   send `/start`. Another member must come up and be reported live. Do not
   destroy anything until that has worked once.
3. **Make sure it is stopped.** In `/status` the member to destroy must say
   `stopped`, and it must not carry the `*`.
4. **Remove its id from `VAST_POOL`** in `C:\foundry\.env` and save. Send
   `/status`: it must no longer be listed. (If it still is, it is still the
   active member: go back to step 2.)
5. **Anything to keep?** Its logs are in `/workspace/logs/` on its disk.
   Models can be downloaded again; nothing else lives only there.
6. **Destroy it** in the Vast console: the instance card → the bin icon →
   confirm. Check the id twice; the console does not ask which pool it
   belongs to.
7. **Confirm.** The instance is gone from the console's instance list, and
   `/status` shows the remaining members. On the Vast billing page its
   storage charge stops.
8. **Keep the pool at two or more.** If that left you with a single member,
   provision a replacement (`provision.ps1 -Member <name>`). With one member
   there is no failover.

## Troubleshooting

| Symptom | What to do |
|---------|------------|
| `/start`: "No pool member could be started" | Every member's GPU is taken, or Vast has a problem. The message lists the reason per member. Nothing is running. Try again later, or add a member on another host. |
| `/start`: "I could not confirm that ... is stopped" | The bot refused to go on, to avoid two running members. Look at that instance in the Vast console; stop it there if needed; send `/start` again. |
| `/start`: "I cannot read the state of ..." | The Vast API did not answer for one member. Nothing was started. Send `/start` again. |
| A member is running but "the model servers do not all answer" | Send `/health`. If SSH works, the pod's own view shows which server failed (logs in `/workspace/logs/` on the pod). If `/health` fails too, look at `C:\foundry\logs\tunnel.log`. |
| `tunnel.log`: "REMOTE HOST IDENTIFICATION HAS CHANGED" | A new instance got an address an old one used. Delete `C:\foundry\keys\known_hosts`; the tunnel reconnects within 10 seconds. |
| `/status` shows a member as "not found on this Vast account" | It was destroyed. Remove its id from `VAST_POOL`. |
| The bot warns that two members are running | One was started outside the bot. Stop the one you do not want in the Vast console. |
| `provision.ps1`: "no suitable offer right now" | No on-demand A6000 on a new host under the price ceiling. Try later, or raise `-MaxPricePerHour`. |
| `provision.ps1` stops at "SSH ... does not work" | The public key is not on your Vast account, or the instance's SSH is not up yet. Re-run with `-InstanceId`. |

## What is and is not tested

The pool logic of the bot and the provisioning tool are tested against local
stand-ins for the Vast API, Telegram, ssh and scp (`telegram\tests`,
`windows\tests`). They have **not** run against the real Vast service, and
`provision.ps1` itself (the PowerShell wrapper) has not been executed. The
first real provisioning is the real test: run it with `-DryRun` first, and
watch the Vast console during the first full run.
