# Telegram control bot (optional)

From Telegram on your phone: see whether the stack is alive, and start or
stop the Vast instance without opening the Vast console.

| Command   | What it does |
|-----------|--------------|
| `/status` | Instance state from Vast, plus one line saying whether the stack answers (it calls `http://localhost:4000/v1/models` with your master key). While the instance runs, it also shows whether each model server answers through the tunnel. |
| `/start`  | Starts the instance, then messages you when Vast reports it running. |
| `/stop`   | Stops the instance, then confirms once it has stopped. |
| `/health` | Runs `pod/healthcheck.sh` on the pod over SSH and shows the three servers (brain, vision, fast), the watchdog and GPU memory. |
| `/help`   | Lists the commands. |

Without being asked, it also:

- checks the instance every 60 seconds and messages you when it changes
  between **running** and **stopped** (for example when the idle watchdog
  stops it, or when someone starts it in the console);
- optionally sends one cost line per day (see [Daily cost line](#daily-cost-line)).

## How it stays private

- **Long polling only.** The bot asks Telegram for new messages over an
  outbound HTTPS connection. There is no webhook, no listening port, and
  nothing on the Windows box becomes reachable from the internet.
- **One chat only.** It obeys the chat whose id is `TELEGRAM_CHAT_ID` and
  nobody else. Messages from any other chat get no reply at all; the bot
  only notes the chat id in its log.
- **Secrets stay in `C:\foundry\.env`.** The bot token, the Vast key and the
  master key are read from there and are blanked out of the log and of every
  message the bot sends.
- **Old commands are thrown away.** Anything you send while the bot is not
  running is dropped when it comes back, so a `/start` from hours ago cannot
  start a paid instance after a reboot.

Use your **private chat** with the bot. If you put a group's id in
`TELEGRAM_CHAT_ID`, every member of that group can start and stop the
instance.

## Setup

You need the main install working first ([docs/deploy.md](../docs/deploy.md)),
and `VAST_ID` and `VAST_API_KEY` filled in in `C:\foundry\.env`.

### 1. Create your bot

In Telegram, open a chat with **@BotFather** and send `/newbot`. Choose any
name and a username ending in `bot`. BotFather replies with a **token** that
looks like `1234567890:AAH...`. Whoever has the token controls the bot, so
treat it like a password.

### 2. Find your chat id

**[PowerShell]** Put the token into `.env` and leave `TELEGRAM_CHAT_ID` as it
is for now:

```powershell
notepad C:\foundry\.env
```

```
TELEGRAM_BOT_TOKEN=1234567890:AAH...
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}
```

**[PowerShell, admin]** Run the installer again. It sees the token, creates
`C:\foundry\.venv-bot`, and registers and starts the `FoundryBot` task:

```powershell
powershell -ExecutionPolicy Bypass -File C:\foundry\windows\install.ps1
```

In Telegram, open your new bot and press **Start** (or send it any message).
It does not answer yet; that is correct. **[PowerShell]**:

```powershell
Select-String "TELEGRAM_CHAT_ID=" C:\foundry\logs\bot.log | Select-Object -Last 1
```

The line contains exactly what to put into `.env`, for example
`TELEGRAM_CHAT_ID=123456789`.

### 3. Switch it on

**[PowerShell]** Enter that number in `C:\foundry\.env`:

```
TELEGRAM_CHAT_ID=123456789
```

**[PowerShell, admin]** Restart the bot so it reads the new value:

```powershell
Stop-ScheduledTask FoundryBot; Start-ScheduledTask FoundryBot
```

Send `/status` to the bot. You should get an answer within a few seconds.

> **`/start` starts the instance.** Telegram's own **Start** button sends
> the text `/start`. During setup that is harmless, because the bot ignores
> everyone until `TELEGRAM_CHAT_ID` is set. From then on, `/start` always
> means "start the Vast instance" and costs money from that moment.

### Verify the task

Task Scheduler (`taskschd.msc`) → **View → Show Hidden Tasks** → `FoundryBot`
is listed with the same settings as `FoundryTunnel` and `FoundryLiteLLM`:
hidden, at system startup, "Run whether user is logged on or not",
restarted on failure. Or **[PowerShell]**:

```powershell
Get-ScheduledTask FoundryBot | Select-Object TaskName, State
```

## What the answers look like

`/status` with the pod stopped:

```
Instance 12345678: stopped
1x RTX A6000, $0.452/h while running
Stack: reachable (proxy lists brain, vision, fast)
```

`/status` with the pod running and still loading one model:

```
Instance 12345678: running
1x RTX A6000, $0.452/h while running
Stack: reachable (proxy lists brain, vision, fast)
Model servers: brain ok, vision ok, fast loading
```

**Read the two lines differently.** "Stack: reachable" is the test of the
proxy on this box. The proxy lists its models even while the pod is stopped,
so that line alone does not mean you can work. The "Model servers" line is
the one that tells you the pod is actually answering.

`/start`:

```
Start requested for instance 12345678. I will message you when Vast reports it running.
Instance 12345678 is running (took 1m 40s). The model servers need a few more minutes to load; /status shows when they answer.
```

`/health`:

```
Pod health: 3/3 servers healthy
brain :8001 ok (32768 tokens per request, 4 slots)
vision :8002 ok (32768 tokens per request, 2 slots)
fast :8003 ok (32768 tokens per request, 2 slots)
watchdog: running (pid 4321) - idle 120s of 1500s
gpu memory: 41000 MiB, 49140 MiB
```

A change the bot noticed by itself:

```
Instance 12345678 is now STOPPED (was running). If you did not stop it, the idle watchdog did.
```

## Daily cost line

Off by default. To switch it on, add to `C:\foundry\.env` and restart the
`FoundryBot` task:

```
TELEGRAM_DAILY_COST=1
TELEGRAM_DAILY_COST_TIME=09:00
```

Once a day at that time (the Windows box's local time) you get:

```
Daily cost: instance 12345678 ran about 3.2 h since the last report, roughly $1.45 at $0.452/h. It is stopped now. Vast credit: $23.10 (-1.61 since the last report).
```

What the numbers are:

- **Running time and its cost** are the bot's own tally: every 60 seconds it
  notes whether the instance was running, and multiplies by the hourly price
  Vast reports (`dph_total`). Time while the bot itself was not running is
  not counted.
- **Vast credit** is your account balance as the Vast API reports it, and the
  change since the previous report. That difference is the real total,
  including storage while the instance is stopped. A top-up shows as a plus.
- The first day only records a starting point; the first line arrives the
  next day.

## Settings

All in `C:\foundry\.env` (see `.env.example`).

| Setting                     | Needed | Meaning |
|-----------------------------|--------|---------|
| `TELEGRAM_BOT_TOKEN`        | yes    | the token from @BotFather. Not set = the bot is not installed. |
| `TELEGRAM_CHAT_ID`          | yes    | the only chat the bot obeys (a number). Not set = it answers nobody. |
| `VAST_ID`                   | yes    | the instance to watch and control |
| `VAST_API_KEY`              | yes    | your Vast API key (Vast console → Keys) |
| `LITELLM_MASTER_KEY`        | already there | used for the "stack reachable" test |
| `VAST_SSH_IP`, `VAST_SSH_PORT`, `VAST_SSH_KEY` | already there | used by `/health`; read again on every use |
| `TELEGRAM_DAILY_COST`       | no     | `1` switches the daily cost line on |
| `TELEGRAM_DAILY_COST_TIME`  | no     | local time for it, `HH:MM`, default `09:00` |
| `BOT_POLL_INTERVAL`         | no     | seconds between checks of the instance, default `60` |
| `BOT_START_TIMEOUT`         | no     | how long `/start` waits for "running", default `600` seconds |

The bot reads `.env` when it starts. After changing a value:
`Stop-ScheduledTask FoundryBot; Start-ScheduledTask FoundryBot`.

The Vast key on this box is your account key. If Vast lets you create a key
with reduced permissions, one that can only read and start/stop instances is
enough for the bot.

## Things to know

- **A stopped instance may not start at once.** While it is stopped, its GPU
  can be rented by someone else. `/start` then reports after 10 minutes that
  it is still not running. The start request stays active on Vast, so the
  instance can start later by itself and cost money: send `/stop` to cancel.
- **The SSH address can change when the instance restarts.** Then the
  instance is running but "Model servers" shows `no answer` and `/health`
  fails. The bot cannot fix that from the phone: `VAST_SSH_IP` /
  `VAST_SSH_PORT` in `C:\foundry\.env` have to be updated on the box
  ([docs/deploy.md](../docs/deploy.md), "After an instance restart").
- **Starting the instance is not starting the servers.** The model servers
  come up through the instance's On-start Script (deploy step 13) and need a
  few minutes to load. Watch `/status` or `/health`.
- **The watchdog still rules.** A started instance that nobody uses stops
  itself after about 25 idle minutes; the bot tells you when that happens.
- **The bot is separate from the proxy.** It has its own venv
  (`C:\foundry\.venv-bot`) because `python-telegram-bot` and LiteLLM need
  different versions of the same HTTP library. Installing, upgrading or
  removing the bot cannot affect the tunnel or the proxy.

## Logs and troubleshooting

| File (in `C:\foundry\logs\`) | Contents |
|------------------------------|----------|
| `bot.log`                    | the bot: starts, commands, state changes, problems. Start here. |
| `bot-launcher.log`           | the launcher script: restarts of the bot |
| `bot.err.log`                | Python errors from before the bot's own log exists |
| `bot-state.json`             | last known instance state and the daily tally (safe to delete) |

| Symptom | What to do |
|---------|------------|
| The bot never answers | Is `TELEGRAM_CHAT_ID` your id? `bot.log` shows `ignored a message from chat id ...` with the id it saw. Is the task running (`Get-ScheduledTask FoundryBot`)? |
| `bot.log`: "Telegram rejected TELEGRAM_BOT_TOKEN" | The token in `.env` is wrong or was revoked. Fix it; the bot retries every minute. |
| `bot.log`: "Telegram not reachable" | No route to `api.telegram.org` from the box (firewall, proxy, no internet). The bot keeps retrying. |
| "Vast API rejected the key" | `VAST_API_KEY` in `.env` is wrong. |
| "instance ... not found on this Vast account" | `VAST_ID` is wrong, or the instance was destroyed. |
| `/health` could not get the pod's healthcheck | The pod is up but SSH failed: see "The SSH address can change" above, and `C:\foundry\logs\tunnel.log`. |
| No `FoundryBot` task after `install.ps1` | The installer's output says why (token not set, or a warning that the bot's packages could not be installed). |
| I sent a command while the box was rebooting and nothing happened | By design: commands sent while the bot is down are dropped. Send it again. |

To remove the bot only: clear `TELEGRAM_BOT_TOKEN` in `.env` (put the
`${TELEGRAM_BOT_TOKEN}` placeholder back) and re-run `install.ps1`; it
removes the `FoundryBot` task. `uninstall.ps1` removes it along with the
other two tasks. To retire the bot for good, also send `/deletebot` to
@BotFather.

## Tests

The tests need no internet, no Vast account and no Telegram account. A local
server plays Telegram, the Vast API, the proxy and the model servers, and a
small script stands in for `ssh`; the real bot runs against them.

```powershell
C:\foundry\.venv-bot\Scripts\python.exe -m unittest discover -s C:\foundry\telegram\tests
```

They cover the commands, the one-chat rule, dropped stale commands, state
change messages, the daily line, API and network failures, and that no
secret reaches the log.

What the tests do not prove: they have been run on macOS with Python 3.12,
not yet on Windows, and never against the real Telegram or Vast services.
The Windows parts (`windows\start-bot.ps1`, the `FoundryBot` task) are not
covered by them at all.
