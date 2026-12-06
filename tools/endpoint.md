# Pointing any OpenAI-compatible client at Foundry

Everything that can talk to the OpenAI API can use Foundry. There are only
three things to enter, whatever the tool calls them:

| Setting                | Value                                              |
|------------------------|----------------------------------------------------|
| Base URL / API base    | `http://localhost:4000/v1`                         |
| API key                | your `LITELLM_MASTER_KEY` from `.env` (`sk-...`)   |
| Model name             | `brain`, `vision` or `fast` (later also `heavy`)   |

Notes on each:

- **Base URL.** Most tools want it to end in `/v1`. A few append `/v1`
  themselves; if you see requests going to `/v1/v1/...`, enter
  `http://localhost:4000` instead. If a tool cannot resolve `localhost`, use
  `http://127.0.0.1:4000/v1`.
- **API key.** Always the LiteLLM master key. Never give a tool `POD_KEY`;
  that one is only between the proxy and the pod.
- **Model name.** Exactly as written, lower case. They are names the proxy
  defines, not the names of the underlying model files.

## Which model for what

| Model    | Use it for                                         | Images | Context per request |
|----------|----------------------------------------------------|--------|---------------------|
| `brain`  | main coding and agent work                         | no     | 32,768 tokens       |
| `vision` | screenshots, images, UI mock-ups                   | yes    | 32,768 tokens       |
| `fast`   | short cheap tasks: names, summaries, simple edits  | no     | 32,768 tokens       |
| `heavy`  | phase 2 only: hardest tasks, text and images       | yes    | see `heavy/README.md` |

**Why 32,768 and not 131,072?** The servers split their total context across
parallel slots so several requests can run at once: brain has 131,072 ÷ 4
slots, vision and fast have 65,536 ÷ 2. A single request gets one slot. When
a tool asks for the model's "context window", the right answer is **32768**.

If `pod/healthcheck.sh` shows a smaller "per request" number (that happens
when a server had to shrink to fit in GPU memory), use that number instead.

If you want a bigger window for `brain` and can live with fewer simultaneous
requests, set `BRAIN_NP=2` (65,536 per request) or `BRAIN_NP=1` (131,072) in
the pod's `.env` and restart the servers. It costs no extra GPU memory.

## Quick tests

Replace `sk-your-master-key` with your key.

**List models** (works even while the pod is stopped):

```powershell
curl.exe -H "Authorization: Bearer sk-your-master-key" http://localhost:4000/v1/models
```

**Chat completion** (needs the pod running):

```powershell
$headers = @{ Authorization = "Bearer sk-your-master-key" }
$body = @{
  model    = "brain"
  messages = @(@{ role = "user"; content = "Say hello in five words." })
} | ConvertTo-Json -Depth 5
(Invoke-RestMethod -Uri http://localhost:4000/v1/chat/completions -Method Post -Headers $headers -ContentType "application/json" -Body $body).choices[0].message.content
```

**Python (openai package):**

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:4000/v1", api_key="sk-your-master-key")
reply = client.chat.completions.create(
    model="brain",
    messages=[{"role": "user", "content": "Say hello in five words."}],
)
print(reply.choices[0].message.content)
```

**Environment variables** (many CLI tools and SDKs read these):

```powershell
$env:OPENAI_BASE_URL = "http://localhost:4000/v1"
$env:OPENAI_API_KEY  = "sk-your-master-key"
```

## What is supported

- Chat completions (`/v1/chat/completions`), streaming and non-streaming.
- Tool / function calling on all three models (the servers run with
  `--jinja`, which enables the models' native tool-call templates).
- Image input on `vision` (standard OpenAI `image_url` content parts,
  including base64 data URLs).
- Not available: embeddings, image generation, audio, the Responses API.
  Tools that require those need a different provider for that feature.

## Cursor

Cursor's own chat and agent **cannot** use this endpoint. When you set
"Override OpenAI Base URL" in Cursor, the request is made by Cursor's cloud
servers, not by your machine, so `localhost` is unreachable for them. Making
it work would mean exposing the endpoint to the public internet, which this
project rules out.

What works instead: Cursor is a VS Code fork, so install the **Cline** or
**Roo Code** extension inside Cursor and configure it as described in
[cline.md](cline.md) or [roo.md](roo.md). Those extensions call
`localhost:4000` directly from your machine, and your code stays private.

## When it does not work

| Symptom                                   | Meaning / fix                                                                 |
|-------------------------------------------|-------------------------------------------------------------------------------|
| `401` / "Authentication Error"            | Wrong API key. Use `LITELLM_MASTER_KEY`, including the `sk-` prefix.          |
| Connection refused on port 4000           | The proxy is not running. `Get-ScheduledTask FoundryLiteLLM`, then look at `C:\foundry\logs\litellm.log`. |
| Models list works, chat fails with a connection error | The pod is stopped (it stops itself after 25 idle minutes) or the tunnel is down. Start the pod; see the main README, "Daily usage". Check `C:\foundry\logs\tunnel.log`. |
| Very slow first reply after starting      | Models are still loading. Run `pod/healthcheck.sh` on the pod.                |
| "context" / "exceeds" errors on long tasks | The request outgrew the 32,768-token slot. Start a new task/conversation, or raise the window as described above. |
| Unknown model                             | Typo in the model name; it must be exactly `brain`, `vision` or `fast`.       |
