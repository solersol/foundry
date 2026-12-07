# Roo Code settings

Works the same in VS Code and in Cursor (install the Roo Code extension
there). Setting labels can differ slightly between Roo versions; the values
are what matter.

Roo's strength for this setup is that each **mode** can use its own model.
You create three **API Configuration Profiles** (one per Foundry model) and
then map modes to profiles.

Before you start: the proxy must be up (`windows\install.ps1` reported
`LiteLLM proxy : UP`).

## 1. Create three profiles

Open Roo Code → the gear icon (Settings) → **Providers**. At the top is the
**Configuration Profile** selector; the **+** next to it creates a profile.
Create these three. Everything not listed stays at its default.

### Profile `foundry-brain`

| Field                              | Value                                  |
|------------------------------------|----------------------------------------|
| API Provider                       | **OpenAI Compatible**                  |
| Base URL                           | `http://localhost:4000/v1`             |
| API Key                            | your `LITELLM_MASTER_KEY` (`sk-...`)   |
| Model                              | `brain`                                |
| Context Window Size                | `262144`                               |
| Max Output Tokens                  | `8192`                                 |
| Image Support                      | off                                    |
| Computer Use / Browser             | off                                    |
| Prompt Caching                     | off                                    |
| Input Price / Output Price         | `0`                                    |
| Enable streaming                   | on                                     |
| Use Azure / R1 format / legacy API | off                                    |
| Custom temperature                 | on, `0.1`                              |

### Profile `foundry-vision`

Same as `foundry-brain`, except:

| Field               | Value     |
|---------------------|-----------|
| Model               | `vision`  |
| Context Window Size | `16384`   |
| Max Output Tokens   | `4096`    |
| Image Support       | **on**    |

### Profile `foundry-fast`

Same as `foundry-brain`, except:

| Field               | Value   |
|---------------------|---------|
| Model               | `fast`  |
| Context Window Size | `16384` |
| Max Output Tokens   | `4096`  |

Tip: after saving `foundry-brain`, Roo fills the model list from the proxy,
so `brain`, `vision` and `fast` appear in the Model dropdown. If the dropdown
stays empty, type the name by hand; that works too.

> The three profiles have different Context Window Sizes: **262144** for
> brain (one slot), **16384** for vision and fast (two slots each); see
> [endpoint.md](endpoint.md) for why. These are the values on instances set
> up by `windows\provision.ps1`. If `/health` in Telegram (or
> `pod/healthcheck.sh`) shows a different "tokens per request" for a model,
> use that number in its profile. If long tasks on brain end in "context
> exceeded" errors, lower its value to `240000`.

## 2. Map modes to profiles

Open Settings → **Modes** (called **Prompts** in older versions). Pick a mode
at the top, then choose its profile under **API Configuration**. Repeat for
each mode.

| Mode             | Profile          | Reason                                             |
|------------------|------------------|----------------------------------------------------|
| **Code**         | `foundry-brain`  | writes and edits code; needs the strongest model   |
| **Architect**    | `foundry-brain`  | planning and design quality matter most            |
| **Debug**        | `foundry-brain`  | multi-step reasoning over logs and code            |
| **Orchestrator** | `foundry-brain`  | splits work into subtasks; mistakes here multiply  |
| **Ask**          | `foundry-fast`   | quick questions and explanations, no edits         |

`fast` has only 16,384 tokens per request, and Roo's own instructions use a
large part of that, so Ask mode on `foundry-fast` suits short questions. If
it runs out of room, map **Ask** to `foundry-brain` instead, or see
"16,384 is small for agent tools" in [endpoint.md](endpoint.md).

Roo also remembers the last profile you used in each mode, so you can
override the mapping for one task with the profile dropdown under the chat
box, and switch back the same way.

### Background helpers

Roo uses a model for a few small jobs besides the chat itself. Point them at
the cheap model:

| Setting (where)                                          | Profile         |
|----------------------------------------------------------|-----------------|
| Enhance Prompt → API Configuration (Settings → Prompts)  | `foundry-fast`  |
| Context condensing → API Configuration (Settings → Context) | `foundry-fast` |
| Commit message / title generation, if your version has it | `foundry-fast` |

If condensed summaries turn out too lossy on long tasks, move context
condensing to `foundry-brain`.

## 3. Images and screenshots

Only `vision` can see images. Two ways to use it:

- **Per task:** select `foundry-vision` in the profile dropdown under the
  chat box, attach the image, ask your question, then switch back.
- **A dedicated mode (recommended):** Settings → Modes → **+** (create mode):

  | Field             | Value                                                        |
  |-------------------|--------------------------------------------------------------|
  | Name              | `Vision`                                                     |
  | Slug              | `vision`                                                     |
  | Role definition   | `You analyse screenshots, UI mock-ups and diagrams, and describe precisely what you see so that another engineer can implement or fix it.` |
  | Tools             | Read files only                                              |
  | API Configuration | `foundry-vision`                                             |

  Then "switch to Vision mode" whenever a screenshot is involved, and hand
  its description to Code mode.

## 4. Recommended Roo options

Settings → **Context**:

- **Automatically trigger intelligent context condensing**: on, threshold
  about **70%**. This keeps long tasks inside the window.
- **Open tabs / workspace files context limit**: lower them (for example 5
  open tabs, 50 files) so the automatic context stays small.

Settings → **MCP**: enable only the servers you actually use. Each one adds
its tool descriptions to every request.

Prefer a new task for each unrelated piece of work; with Orchestrator mode
that happens automatically through subtasks.

## 5. Check that it works

1. Start the pod (main README, "Daily usage") and wait until it is healthy.
2. In **Ask** mode send `Reply with the single word: ready` → answered by
   `fast`.
3. In **Code** mode send the same → answered by `brain`.
4. The cost shown for both should be $0.00.

To confirm which model answered, look at the pod: `tail -n 3
/workspace/logs/brain.log` (or `fast.log`) shows the request that just ran.

If something fails, see the table at the end of [endpoint.md](endpoint.md).
