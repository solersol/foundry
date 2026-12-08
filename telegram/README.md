# Telegram control bot (optional)

From Telegram on your phone: see whether the stack is alive, and start or
stop the Vast instances behind it without opening the Vast console.

| Command   | What it does |
|-----------|--------------|
| `/status` | One line per instance in the pool: name, id, state, price per hour, and a `*` on the active one. Then one line saying whether the stack answers (it calls `http://localhost:4000/v1/models` with your master key). While the active instance runs, it also shows whether each model server answers through the tunnel. |
| `/start`  | Brings the stack up. Tries the pool members in order until one runs, points the tunnel at it, waits for the model servers, and tells every authorized chat which member is live. Only one `/start` runs at a time. |
| `/stop`   | Stops the active member, then confirms to every authorized chat once it has stopped. |
| `/health` | Runs `pod/healthcheck.sh` on the active member over SSH and shows the three servers (brain, vision, fast), the watchdog and GPU memory. |
| `/who`    | Lists the chats that are allowed to use the bot, so you can check who can control it. |
| `/help`   | Lists the commands. |
| `/start heavy`, `/stop heavy`, `/health heavy` | The same three for the heavy instance, when `HEAVY_ID` is set. See [The heavy instance](#the-heavy-instance). |

Without being asked, it also (to every authorized chat, see
[More than one person](#more-than-one-person)):

- checks every pool member once a minute and messages you when one changes
  between **running** and **stopped** (for example when the idle watchdog
  stops it, or when someone starts it in the console);
- tells you when **no member is running any more**, and warns if two run at
  once;
- optionally sends one cost line per day (see [Daily cost line](#daily-cost-line)).

"The pool" is `VAST_POOL` in `.env`: the ids of several interchangeable
instances. With no `VAST_POOL`, the pool is the single instance `VAST_ID`
and the bot works the same way with just that one. Why you want more than
one, and how to add them: [docs/pool.md](../docs/pool.md).

## How it stays private

- **Long polling only.** The bot asks Telegram for new messages over an
  outbound HTTPS connection. There is no webhook, no listening port, and
  nothing on the Windows box becomes reachable from the internet.
- **Listed chats only.** It obeys the chats whose ids are in
  `TELEGRAM_CHAT_ID` (one id, or several separated by commas) and nobody
  else. Messages from any other chat get no reply at all; the bot only
  notes the chat id in its log. `/who` shows the list it is using.
- **Secrets stay in `C:\foundry\.env`.** The bot token, the Vast key and the
  master key are read from there and are blanked out of the log and of every
  message the bot sends.
- **Old commands are thrown away.** Anything you send while the bot is not
  running is dropped when it comes back, so a `/start` from hours ago cannot
  start a paid instance after a reboot.

Use **private chats** with the bot: one id per person. If you put a group's
id in `TELEGRAM_CHAT_ID`, every member of that group can start and stop the
instances, including people added to the group later.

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

> **`/start` starts an instance.** Telegram's own **Start** button sends
> the text `/start`. During setup that is harmless, because the bot ignores
> everyone until `TELEGRAM_CHAT_ID` is set. From then on, `/start` always
> means "bring the stack up" and costs money from that moment.

### More than one person

`TELEGRAM_CHAT_ID` can hold several chat ids, separated by commas. Every
chat in the list has the same rights: all commands, `/start` and `/stop`
included. There are no read-only chats.

To add someone:

1. They open the bot in Telegram and press **Start**. The bot does not
   answer them; that is correct. This step is not optional: Telegram only
   lets a bot write to a chat that has written to it first, so without it
   that person gets no messages at all.
2. **[PowerShell]** Read their chat id from the log:

   ```powershell
   Select-String "ignored a message from chat id" C:\foundry\logs\bot.log | Select-Object -Last 1
   ```

   Make sure the line is theirs: its time should match the moment they
   pressed Start. A stranger who finds the bot leaves the same kind of
   line, and whoever's id you add can start and stop the instances.
3. **[PowerShell]** Add the id to the line in `C:\foundry\.env`, after a
   comma:

   ```
   TELEGRAM_CHAT_ID=123456789,987654321
   ```

4. **[PowerShell, admin]** Restart the bot:

   ```powershell
   Stop-ScheduledTask FoundryBot; Start-ScheduledTask FoundryBot
   ```

5. Either of you sends `/who`:

   ```
   Authorized chats (2):
   - 123456789 Sam (this chat)
   - 987654321 Alex
   Only these chats can use me; every other chat is ignored. The list is TELEGRAM_CHAT_ID in .env (restart the FoundryBot task after changing it).
   ```

   The names come from Telegram. A chat marked `has not opened me yet` has
   skipped step 1 and receives nothing until it does.

To remove someone, delete their id from the line and restart the bot.

How the bot behaves with several chats:

- **The pool is shared.** `/start` and `/stop` do the same thing whichever
  chat sends them. There is one stack, not one per person.
- **Answers go to whoever asked.** The replies to `/status`, `/health`,
  `/who` and `/help` are sent only to the chat that sent the command.
- **Everything that changes the pool goes to everyone.** The progress of a
  `/start` or `/stop`, the changes the bot notices by itself, the "no
  member is running" line and the daily cost line reach every chat. The
  others are also told who sent the command:

  ```
  Alex (987654321) sent /start.
  Starting alpha (12345678). I will message you when the stack is up.
  ```

- **One `/start` at a time.** A `/start` while another is still in progress
  starts nothing and is answered with:

  ```
  Start already in progress, started by Alex (987654321). I will message you when the stack is up.
  ```

- **`/stop` always wins.** It cancels a `/start` in progress, also one that
  somebody else sent, and the others are told:

  ```
  Sam (123456789) sent /stop. The /start from Alex (987654321) was cancelled. Stop requested for alpha (12345678). I will confirm when it has stopped.
  ```

The only separators in the list are commas (spaces around them are fine).
An entry that is not a number, for example an `@name` or two ids with a
space between them, lets nobody in; the bot says so in `bot.log` when it
starts and keeps obeying the valid ids.

### Verify the task

Task Scheduler (`taskschd.msc`) → **View → Show Hidden Tasks** → `FoundryBot`
is listed with the same settings as `FoundryTunnel` and `FoundryLiteLLM`:
hidden, at system startup, "Run whether user is logged on or not",
restarted on failure. Or **[PowerShell]**:

```powershell
Get-ScheduledTask FoundryBot | Select-Object TaskName, State
```

## What the answers look like

Names like `alpha` are the labels the instances have in Vast. An instance
without a label shows as `instance 12345678`.

`/status` with everything stopped:

```
Pool: 2 members, active: alpha (12345678)
* alpha (12345678): stopped, $0.452/h
- beta (23456789): stopped, $0.431/h
Stack: reachable (proxy lists brain, vision, fast)
```

`/status` with the active member running and one model still loading:

```
Pool: 2 members, active: alpha (12345678)
* alpha (12345678): running, $0.452/h
- beta (23456789): stopped, $0.431/h
Stack: reachable (proxy lists brain, vision, fast)
Model servers: brain ok, vision ok, fast loading
```

**Read the last two lines differently.** "Stack: reachable" is the test of
the proxy on this box. The proxy lists its models even while every instance
is stopped, so that line alone does not mean you can work. The "Model
servers" line is the one that tells you the pod is actually answering.

`/start` when the first member's GPU is taken:

```
Starting alpha (12345678). I will message you when the stack is up.
alpha (12345678) did not start: not running after 5m 00s (state: starting (exited)). Its GPU is probably rented to someone else
Trying beta (23456789) next.
beta (23456789) is running (took 6m 10s) and is the active member. Waiting for the tunnel and the model servers.
beta (23456789) is live (11m 30s after /start): brain ok, vision ok, fast ok. It costs $0.431/h until it stops.
```

`/start` when nothing can be started:

```
No pool member could be started:
- alpha (12345678): stopped - not running after 5m 00s (state: starting (exited)). Its GPU is probably rented to someone else
- beta (23456789): stopped - start request failed: resources_unavailable
Nothing is running, so nothing is billed for compute. Try /start again later, or add a member (docs/pool.md).
```

`/health`:

```
beta (23456789)
Pod health: 3/3 servers healthy
brain :8001 ok (262144 tokens per request, 1 slots)
vision :8002 ok (16384 tokens per request, 2 slots)
fast :8003 ok (16384 tokens per request, 2 slots)
watchdog: running (pid 4321) - idle 120s of 1500s
gpu memory: 41000 MiB, 49140 MiB
```

A change the bot noticed by itself:

```
beta (23456789) is now STOPPED (was running). If you did not stop it, the idle watchdog did.
No pool member is running now. /start brings one up.
```

## What `/start` guarantees

- **It never starts a second member while one is up.** Before starting a
  member it reads the state of all of them. If one is already running, it
  uses that one. If one is already starting (for example from the console),
  it waits for that one.
- **A failed start is cancelled before the next one is tried.** Otherwise
  the first member could come up later, next to the second. The bot waits
  until Vast confirms the cancel.
- **When in doubt it stops.** If it cannot read a member's state, or cannot
  confirm a cancel, it starts nothing further and tells you why.
- **It rewrites three lines of `.env`** when the active member changes:
  `VAST_ID`, `VAST_SSH_IP` and `VAST_SSH_PORT`, with the address Vast
  reports. The tunnel task re-reads `.env` before every connection attempt
  and follows within seconds. No other line is touched.

`/stop` cancels a `/start` that is still in progress and stops the member it
was working on. A second `/start` while one is in progress starts nothing;
the bot answers who started the one that is running.

## The heavy instance

With `HEAVY_ID` in `.env` the bot also controls the heavy tier, a separate
instance with its own model and its own tunnel
([heavy/README.md](../heavy/README.md)):

| Command | What it does |
|---------|--------------|
| `/start heavy` | Starts it, writes its SSH address to `.env` for the heavy tunnel, waits for the model server, and reports when it answers, together with whether its idle watchdog is running. |
| `/stop heavy` | Stops it and confirms. Cancels a `/start heavy` in progress. |
| `/health heavy` | Whether its model server answers through the tunnel, and the watchdog's status line. |

`/status` gets one more line for it, and a second one while it runs:

```
Heavy: heavy (34567890): running, $1.200/h
Heavy server: ok
```

How it relates to the pool:

- **It is not a pool member.** Plain `/start` and `/stop` never touch it,
  and failover never reaches it, even if its id is typed into `VAST_POOL`
  by mistake.
- **It may run next to a pool member.** They serve different models. The
  "two members are running at once" warning is about the pool only.
- **It is never started twice.** A running instance is used as it is, a
  start that is already under way is waited for, and a second
  `/start heavy` is answered with
  `Start of heavy already in progress, started by <name> (<chat id>).`
- **`/stop` tells you when heavy is still up**, so "No pool member is
  running now" cannot be read as "everything is off".
- **Anything typed after a command that is not `heavy` does nothing.**
  `/start heavyy` starts nothing; it does not fall back to the pool.
- It is announced like the pool members when it starts or stops by itself,
  and the daily cost line gets a "Heavy ran ..." part.
- The bot rewrites two more lines of `.env` when heavy comes up:
  `HEAVY_SSH_HOST` and `HEAVY_SSH_PORT`.

If the "is live" message carries
`WARNING: no idle watchdog is running on it`, the instance will not stop
itself: stop it with `/stop heavy` when you are done, and install the
watchdog (heavy/README.md, section 3).

## Daily cost line

Off by default. To switch it on, add to `C:\foundry\.env` and restart the
`FoundryBot` task:

```
TELEGRAM_DAILY_COST=1
TELEGRAM_DAILY_COST_TIME=09:00
```

Once a day at that time (the Windows box's local time) you get:

```
Daily cost: the pool ran about 3.2 h since the last report, roughly $1.45 at $0.452/h. Nothing is running now. Vast credit: $23.10 (-1.61 since the last report).
```

What the numbers are:

- **Running time and its cost** are the bot's own tally: once a minute it
  notes whether a member was running, and multiplies by the hourly price
  Vast reports (`dph_total`). Time while the bot itself was not running is
  not counted.
- **Vast credit** is your account balance as the Vast API reports it, and the
  change since the previous report. That difference is the real total,
  including the disks of stopped members. A top-up shows as a plus. Compare
  the figure with the Vast console the first time; the field it comes from
  could not be confirmed in Vast's documentation.
- The first day only records a starting point; the first line arrives the
  next day.

## Settings

All in `C:\foundry\.env` (see `.env.example`).

| Setting                     | Needed | Meaning |
|-----------------------------|--------|---------|
| `TELEGRAM_BOT_TOKEN`        | yes    | the token from @BotFather. Not set = the bot is not installed. |
| `TELEGRAM_CHAT_ID`          | yes    | the chats the bot obeys: one chat id (a number), or several separated by commas, e.g. `123456789,987654321`. Not set = it answers nobody. |
| `VAST_API_KEY`              | yes    | your Vast API key (Vast console → Keys) |
| `VAST_ID`                   | yes    | the active instance. **The bot rewrites this line** when another member takes over. |
| `VAST_POOL`                 | no     | instance ids in failover order, e.g. `12345678,23456789`. Read again on every use: no restart after editing. |
| `VAST_SSH_IP`, `VAST_SSH_PORT` | already there | the tunnel's target. **The bot rewrites these two lines** on `/start`. |
| `VAST_SSH_KEY`              | already there | used by `/health` |
| `LITELLM_MASTER_KEY`        | already there | used for the "stack reachable" test |
| `TELEGRAM_DAILY_COST`       | no     | `1` switches the daily cost line on |
| `TELEGRAM_DAILY_COST_TIME`  | no     | local time for it, `HH:MM`, default `09:00` |
| `BOT_POLL_INTERVAL`         | no     | seconds between checks of the pool, default `60` |
| `BOT_START_TIMEOUT`         | no     | how long `/start` waits for one member to run before trying the next, default `300` seconds |
| `BOT_SERVERS_TIMEOUT`       | no     | how long `/start` then waits for the model servers, default `900` seconds |
| `HEAVY_ID`                  | no     | the heavy instance. Not set = no heavy commands. |
| `HEAVY_SSH_HOST`, `HEAVY_SSH_PORT` | no | the heavy tunnel's target. **The bot rewrites these two lines** on `/start heavy`. |
| `HEAVY_KEY`, `HEAVY_LOCAL_PORT` | no  | the heavy server's API key, and the local port of its tunnel (default `8000`) |
| `HEAVY_START_TIMEOUT`       | no     | how long `/start heavy` waits for the instance to run, default `600` seconds |
| `HEAVY_BOOT_TIMEOUT`        | no     | how long it then waits for the model server, default `1800` seconds |

Apart from `VAST_POOL`, the bot reads `.env` when it starts. After changing
a value: `Stop-ScheduledTask FoundryBot; Start-ScheduledTask FoundryBot`.

The Vast key on this box is your account key. If Vast lets you create a key
with reduced permissions, one that can only read and start/stop instances is
enough for the bot. (Provisioning new members needs more: it rents.)

## Things to know

- **Failover takes time.** A member whose GPU is taken costs 5 minutes of
  waiting before the next one is tried, and model loading takes a few
  minutes after that.
- **A failed start is cancelled.** A member that could not start is set back
  to stopped, so it does not come up by itself later and bill you. That also
  means it will not start on its own when its GPU frees up: send `/start`
  again.
- **Starting an instance is not starting the servers.** The model servers
  come up through the instance's On-start Script (deploy step 13) and need a
  few minutes to load. `/start` waits for them and reports when they answer.
  If they never do, the instance keeps running and billing until you send
  `/stop`; the bot tells you so.
- **The watchdog still rules.** A started instance that nobody uses stops
  itself after about 25 idle minutes; the bot tells you when that happens.
- **`/stop` stops the active member only.** If another member is running too
  (started in the console), the bot says so and leaves it alone. `/start`
  makes a running member the active one; then `/stop` stops it.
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
| `bot-state.json`             | last known state of each member and the daily tally (safe to delete) |

| Symptom | What to do |
|---------|------------|
| The bot never answers | Is your id in `TELEGRAM_CHAT_ID`? `bot.log` shows `ignored a message from chat id ...` with the id it saw. Was the bot restarted after the line was changed? Is the task running (`Get-ScheduledTask FoundryBot`)? |
| One person gets no notifications, the others do | That person has not opened the bot and pressed **Start** (or has blocked it). `/who` marks such a chat with `has not opened me yet`, and `bot.log` has `could not send a Telegram message to chat ...`. |
| `bot.log`: "TELEGRAM_CHAT_ID has ... not a chat id" | One entry of the list is not a number. Separate ids with commas only; use numeric ids, not `@names`. |
| `bot.log`: "Telegram rejected TELEGRAM_BOT_TOKEN" | The token in `.env` is wrong or was revoked. Fix it; the bot retries every minute. |
| `bot.log`: "Telegram not reachable" | No route to `api.telegram.org` from the box (firewall, proxy, no internet). The bot keeps retrying. |
| "Vast API rejected the key" | `VAST_API_KEY` in `.env` is wrong. |
| A member shows "not found on this Vast account" | Its id in `VAST_POOL` / `VAST_ID` is wrong, or the instance was destroyed. Remove it from `VAST_POOL`. |
| `/start` stopped with "I will not start a second member" | The bot could not make sure that only one member would run. The message says which member; check it in the Vast console, then send `/start` again. |
| A member is running but the model servers never answer | `/health` shows the pod's own view. If `/health` fails too, read `C:\foundry\logs\tunnel.log` (see [docs/pool.md](../docs/pool.md), Troubleshooting). |
| No `FoundryBot` task after `install.ps1` | The installer's output says why (token not set, or a warning that the bot's packages could not be installed). |
| I sent a command while the box was rebooting and nothing happened | By design: commands sent while the bot is down are dropped. Send it again. |

To remove the bot only: clear `TELEGRAM_BOT_TOKEN` in `.env` (put the
`${TELEGRAM_BOT_TOKEN}` placeholder back) and re-run `install.ps1`; it
removes the `FoundryBot` task. `uninstall.ps1` removes it along with the
other two tasks. To retire the bot for good, also send `/deletebot` to
@BotFather.

## Tests

The tests need no internet, no Vast account and no Telegram account. A local
server plays Telegram, the Vast API (with three instances), the proxy and
the model servers, and a small script stands in for `ssh`; the real bot runs
against them.

```powershell
C:\foundry\.venv-bot\Scripts\python.exe -m unittest discover -s C:\foundry\telegram\tests
```

They cover the commands, the rule that only listed chats are answered (with
one id and with several), that a second `/start` from another chat starts
nothing, that notifications reach every chat, dropped stale commands,
failover across the pool (including that two members are never up or
starting at once), the `.env` rewrite, state change messages, the daily
line, API and network failures, and that no secret reaches the log.

What the tests do not prove: they have been run on macOS with Python 3.12,
not yet on Windows, and never against the real Telegram or Vast services.
The Windows parts (`windows\start-bot.ps1`, the `FoundryBot` task) are not
covered by them at all.
