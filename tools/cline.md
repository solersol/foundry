# Cline settings

Works the same in VS Code and in Cursor (install the Cline extension there).
Setting labels can differ slightly between Cline versions; the values are
what matter.

Before you start: the proxy must be up (`windows\install.ps1` reported
`LiteLLM proxy : UP`). The pod only needs to be running when you actually
send a message.

## Provider settings

Open Cline → the gear icon (Settings) → **API Configuration**.

| Field                         | Value                                           |
|-------------------------------|-------------------------------------------------|
| API Provider                  | **OpenAI Compatible**                           |
| Base URL                      | `http://localhost:4000/v1`                      |
| OpenAI Compatible API Key     | your `LITELLM_MASTER_KEY` (`sk-...`)            |
| Model ID                      | `brain`                                         |
| Custom headers                | leave empty                                     |
| Azure API version             | leave empty / unticked                          |

Expand **Model Configuration** and set:

| Field                          | Value      | Why                                                   |
|--------------------------------|------------|-------------------------------------------------------|
| Supports Images                | off        | `brain` is text-only (see "Images" below)             |
| Supports browser / Computer Use| off        | needs image input                                     |
| Context Window Size            | `32768`    | one request gets one slot; see [endpoint.md](endpoint.md) |
| Max Output Tokens              | `8192`     | leaves room for the prompt inside the window          |
| Input Price / Output Price     | `0`        | you pay for GPU hours, not tokens                     |
| Temperature                    | `0`–`0.2`  | steadier edits and tool calls                         |

Click **Done** / **Save**. If your version has a **Verify** button, use it.

> The context window value matters. Cline decides when to trim or summarise
> the conversation from this number. If it is left at a large default, long
> tasks will fail with "context exceeded" errors from the server instead of
> being compacted cleanly. If `pod/healthcheck.sh` shows a different
> "tokens per request" for brain, enter that number.

## Plan mode and Act mode

Cline can use a different model for each. In the API Configuration panel,
turn on **"Use different models for Plan and Act modes"**, then fill in the
panel once per mode (the Plan/Act toggle at the bottom of the chat selects
which one you are editing).

| Mode | Model ID | Reason                                        |
|------|----------|-----------------------------------------------|
| Plan | `brain`  | planning quality matters most                 |
| Act  | `brain`  | writes the code and makes the tool calls      |

Both use `brain` by default. Using `fast` for Act is possible for trivial
mechanical work, but the 3B model makes noticeably more mistakes with tool
calls and multi-file edits; switch to it per task rather than as the default.

## Images and screenshots

`brain` cannot see images. For a task that involves a screenshot or mock-up:

1. Change **Model ID** to `vision` and tick **Supports Images**.
2. Do the image task (attach the screenshot in the chat).
3. Change back to `brain` and untick **Supports Images**.

Keep Context Window at `32768` for `vision` too.

A convenient way to avoid retyping: keep `vision` + Supports Images in the
**Plan** mode slot and `brain` in the **Act** slot. Then "look at this
screenshot and plan the change" runs on vision, and pressing Act hands the
plan to brain.

## Recommended Cline options for a 32k window

In Cline → Settings → **Features** (names vary by version):

- **Auto Compact / auto-condense**: on. Cline then summarises older turns as
  the window fills instead of failing.
- **MCP servers**: enable only the ones you need. Every enabled server adds
  its tool descriptions to every request and eats into the 32k window.
- **Checkpoints**: fine to leave on; it does not use the model.

For long tasks, prefer "New Task" between unrelated pieces of work. A fresh
conversation is faster and more accurate than a full one.

## Check that it works

1. Start the pod (main README, "Daily usage") and wait for it to be healthy.
2. In Cline, send: `Reply with the single word: ready`
3. You should get `ready` within a few seconds, and the cost display should
   stay at $0.00.

If it fails, see the table at the end of [endpoint.md](endpoint.md). The two
most common causes are a wrong key (must be the `sk-...` master key) and a
stopped pod.
