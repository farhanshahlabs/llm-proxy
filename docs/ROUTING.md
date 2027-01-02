# Routing, priorities and clients

How the proxy decides which machine answers, who goes first, and what you can control. Settings are listed in
[CONFIGURATION.md](CONFIGURATION.md).

The examples are about two Macs: the "Studio" with 64 GB of memory, and the "Laptop" with 32 GB. Model machines with
[LocalLLMServer](https://github.com/farhanshahlabs/mac-llm-server) tell the proxy more than others.

## How routing works

- **Machines** are checked every 10 seconds. From a LocalLLMServer the proxy learns its models, which one is
  loaded, whether it is ready and how busy it is (`/admin/info`). From other servers it reads `/v1/models`.
  When a machine goes offline the proxy remembers what it had, so its routing is kept until it returns.
- **Each model has a machine order:** primary, then fallbacks. You set it on the dashboard (◀ ▶). New
  machines that report a model are added at the end of its order.
- **The same request moves on** to the next machine when one is unreachable (3 s connect timeout), busy
  (409/429), broken (5xx), doesn't have the model, or can't do images. This happens before anything is
  sent to your app, so your app just gets the answer. A genuine client error, such as a prompt that is too
  long, is returned as is, because it would fail everywhere. Once a reply is streaming it can't move.
- **Machines that can answer right away go first.** Among online machines, one that already has the model
  loaded goes before one that would have to switch (switching evicts its current model and LocalLLMServer
  refuses it while busy). Set `"prefer_loaded": 0` for a strict machine order.
- **Default models:** requests without `"model"` (or with `"model": "default"`) walk the default chain:
  the first default model on any of its machines, then the second default, then the third, and so on.
- **Aliases** give models short names.

## Categories and priorities

Apps ask for a **category** as the model name. Each category has an ordered list of models and a priority:

| Category | Models (in order) | Priority | Use it for |
|---|---|---|---|
| `chat` | 27B 8-bit (Studio) → fast MoE (Laptop) → 27B 4-bit (Laptop) | interactive | chat apps: answered first; if the Studio is busy the Laptop answers instead of making you wait |
| `fast` | fast MoE (Laptop) → 27B 4-bit (Laptop) → 27B 8-bit (Studio) | high | quick answers |
| `quick` | Qwen2.5-0.5B (resident on the Studio) | high | tiny decisions: yes/no, classify, extract |
| `best` | 27B 8-bit (Studio) | normal | best quality, may wait its turn |
| `background` | 27B 8-bit (Studio) | background | scheduled jobs that aren't time-critical |

Edit them on the dashboard (*Categories*) or seed them with `categories` in `config.json`. `"model": "default"`
inside a category means "the default models".

**How the scheduler decides** (`scheduler.py`):
- Each machine has slots: its main model takes `concurrency` requests at once (auto: **1** when LocalLLMServer
  reports `single_stream`, i.e. the model runs with a speculative-decoding drafter; else 2; 4 for other servers),
  and each *resident* small model takes 4 more. A free slot goes to the most urgent waiting request, then the oldest.
- Requests that can't run yet **wait in line** at the proxy (not rejected): up to `queue_max_wait` (30 min), or
  `background_max_wait` (6 h) for background. A streamed request that waits gets SSE `: waiting` comments every
  15 s so the client doesn't time out; a machine that answers "busy" (409/429) is simply retried.
- **Background** requests start only on a machine whose main model has had nothing to do (from the proxy *or*
  from clients calling it directly) for a while. How long follows recent demand: up to `background_idle_seconds`
  (60 s), scaled by how many other requests started there in the last `background_activity_window` (5 min) out of
  `background_busy_requests` (4). Nobody used it for 5 min: background starts at once; 1 request: 15 s; 4 or
  more: 60 s. The dashboard API shows each machine's current wait as `background_wait_s`. Their reply is collected completely
  before it is sent, so it can be paused without the client ever seeing half an answer.
- **Background requests age.** After `background_aging_start` (5 min) in line a background request starts gaining
  priority; at `background_aging_full` (10 min) it ranks like a `normal` ("best") request, so a background request
  that has waited 10 min goes ahead of a best request that has waited 1 min. From then on it no longer needs an
  idle machine and urgent requests no longer pause it. The queue on the dashboard marks it with ↑.
- **Urgent requests (interactive/high) never interrupt background work if another machine can take them.** Only
  when every reachable choice is busy with background work alone (e.g. the Laptop is offline) is the background
  request paused: cancelled on the machine, re-queued at its old place in line, and started again once the
  machine is idle. The client just sees a slower reply. (LocalLLMServer stops a cancelled generation after its
  `abandon_grace`, 15 s.)
- A category never makes a machine **switch models**, so a `fast` request can't evict the big model. If every machine that
  has one of its models is running another one, the request fails with an explanation. Tick machines under *Categories*
  (`"allow_switch": true`, or a list of machine ids) to let them switch. This applies to servers that report what they have
  loaded (`/admin/info`); Ollama, LM Studio and others manage that themselves.
  Requests for a model by its own name may still switch, as before.
- Priority can be overridden per request with an **`X-Priority`** header (`interactive`, `high`, `normal`,
  `background` or 0–3), and a client tag can have a default priority (used when the model isn't a category).

### Next in line

The button *Next* beside a waiting request in the live queue (`POST /api/queue/next {"id": 42}`, taken back with `"on": false`; admin only) marks it:

- **It goes before every other waiting request** on each machine it can use: before higher priorities, before older ones, before warm conversations, and before all
  that come later. A background request marked like this doesn't wait for an idle machine.
- **It never interrupts what runs.** It starts when a place gets free. (An interactive or high request can still pause background work, as without the
  mark.) Once it runs, no urgent request pauses it.
- **It is for one request.** After its answer, also an error from the model or when it is cancelled while it runs, the usual order goes on. A machine that only says "busy" doesn't use the mark up;
  it is asked again every 2 seconds.
- **The request that was pressed keeps the mark.** If it leaves before its turn, the first of the same client's other waiting requests gets it. If the client
  waits for nothing else, the mark is gone.
- **Several marked clients go in the order they were marked.** A client has one mark: pressing another of its requests moves it there, and it keeps its place.
- **It changes the order, never the place.** Trust levels, "must stay in the house", categories and paused machines count as before, and a machine that the marked
  request can't use goes on with others.
- A client on *pause* can't be marked; end the pause first. *Throttle* doesn't hold a marked request back.
- Marks are not stored: after a restart there is nobody in line to be next.

The activity log says who was marked, taken back, served or gone. Signed-out visitors see neither the button nor the mark, and a program that reads
`/v1/queue` sees its new place but not why.

Replies carry `X-LocalLLM-Priority` and `X-LocalLLM-Queue-Ms` (time spent in line) besides the machine headers.

**Place in line.** A request that has to wait is told where it stands:
- streamed requests get SSE comments every 15 s: `: waiting for a free machine (ahead of you: 2, running: 1,
  estimated wait: 140 s)`;
- every reply carries `X-LocalLLM-Queue-Ahead` and `X-LocalLLM-Est-Wait-S` (when it first had to wait) and
  `X-LocalLLM-Weight`;
- `GET /v1/queue` (same API key as the request; without a key the same `X-Client` name and the same address) lists the caller's own requests with `ahead`,
  `est_wait_s`, `waited_s` — for apps or scripts that want to show progress.
The estimate uses the median run time of recent requests on that machine; treat it as a rough guide.

**Thinking options never break a request.** If a machine answers `400`/`422` to a request carrying thinking or
reasoning fields (`reasoning_effort`, `reasoning`, `enable_thinking`, `thinking`, `think`, `chat_template_kwargs`
→ `enable_thinking`, …), the proxy sends it again without them and the reply carries
`X-LocalLLM-Note: thinking options ignored…`.

**Reasoning levels are mapped onto what the model accepts.** Some chat templates accept only certain levels and
fail the whole request otherwise — Qwen3.8 knows `low`, `medium`, `xhigh`, so OpenCode's `high` broke it. The
proxy sends the nearest accepted level instead (`high` → `xhigh`, `minimal` → `low`; on a tie the higher one;
`none` → thinking off), using the levels LocalLLMServer 1.2+ lists per model (`reasoning_efforts` in
`/admin/info` and `/v1/models`, also borrowed for the same model on an older machine). For other servers it
learns them from the first error that names them and retries that request at once. The reply says what changed in
`X-LocalLLM-Note` (e.g. `reasoning effort high -> xhigh`).

**Apps can show a thinking-level picker.** Each model, category and alias in `/v1/models` (and
`GET /v1/models/{id}`) lists its levels as `reasoning: {"supported_efforts": [...], "default_effort": ...}` (as
OpenRouter does, `none` = thinking off), plus `supported_parameters` and `capabilities` (`thinking`, `vision`).
The levels come from the machines on every health check, so a different model brings its own levels. The
dashboard's live queue and recent requests show the thinking level of each request.

## Client tags and real IPs

Give each app or device a **tag** so the dashboard shows traffic per client:

1. Put the tag in the app's **API key** field, e.g. `LaptopAgent` (works in every OpenAI client), or
2. send an **`X-Client: LaptopAgent`** header, or
3. set the OpenAI **`user`** field.

API keys that look like real secrets are never stored: they show as `key-1234` (last 4 characters). These are keys that begin like `sk-…`, ids in the form
of a UUID, and random strings of 20 to 24 characters or more. A short key, or one made of words, is taken as a name and shown: don't use a password as a key. Placeholders like `none`, `EMPTY`, `lm-studio` count as no tag. The proxy passes the tag
on to the machine as `X-Client`. An app that can't send headers just uses its API key field.

**No tag?** The caller is named by its IP address (e.g. `192.168.1.74`) instead of "untagged", and counts as
low priority: it gets half the turns, and its waiting time counts half (`unapproved_weight`, 0.5). Set `unapproved_priority` (e.g.
`background`) to make low-priority callers never more urgent than that.

**Clients take turns.** Among requests of the same priority, a machine serves one of each client in turn. A program that sends 200 requests at
once doesn't hold up another one with 5: that one waits for what is running and one or two more, and from then on they alternate. Clients
with one request each go by the time they have waited. Long waiting counts a little, so that nobody waits for ever.

**Weights (`-2x`).** End a tag or API key with `-<n>x` to give it `n` times the turns of others and make its waiting time count `n` times: `StudioMac-2x`
shows up as `StudioMac` and gets two requests answered for each one of a 1x client of the same priority; its background work also ages twice as fast. `0.1x`–`10x`; the dashboard's tag editor can set a
weight per tag too. A weight never lets a request jump a more urgent priority (chat stays first).

The caller's **IP** comes from `X-Forwarded-For` / `X-Real-IP` when a reverse proxy in front sets them, else
from the connection. Behind Docker Desktop (Windows/Mac) every connection appears to come from Docker's own
address, and there is no reliable way to see the real one; use tags there (or run the proxy natively).

On the dashboard (*Client tags*) each tag can get a default priority, a limit on requests at once and a limit per
hour (excess requests get `429` with `Retry-After`).

## Keeping agents' conversations cached

Agents resend their whole conversation every turn. A machine whose prompt cache still holds it starts answering
in seconds; otherwise it re-reads everything first (on the Studio: ~2 minutes for a 32k+ prompt instead of ~6 s), and
in single-stream mode everyone else waits meanwhile. When several agents take turns, each switch can push the
other's conversation out of the cache. So the proxy:

- recognises a conversation by a fingerprint of what stays the same across its turns (tools, system prompt,
  first user message), and remembers the last `cache_conversations` (2) conversations each machine answered;
- lets a long request (≥ `cache_min_tokens`, 8000) whose conversation is still cached on a machine count as
  having waited `cache_affinity_seconds` (60) longer there, so it tends to go before a cold one of the same
  priority — never before a more urgent priority, or a request that has waited more than that much longer;
- sends a conversation's next turn back to the machine that has it cached, when the same model is on several;
- forgets a machine's conversations when it switches models or restarts.

The dashboard's **Prompt cache** tile shows the share of prompt tokens served from cache, how many long prompts
were re-read and roughly how long that took (at the measured reading speed); *By client* shows each client's
cache share. Set `cache_affinity_seconds` to 0 to turn the ordering off.

## Admin key, approved API keys and timed control

A new install makes its own admin key on the first start and keeps it in the file `admin_key` in the data folder
(Docker: `docker exec llm-proxy cat /data/admin_key`). To choose your own, set **`admin_key`** in `config/config.json`
(Docker: `PROXY_ADMIN_KEY` in `.env`) and restart. Then:

- **The dashboard stays readable for everyone; changing anything needs the key.** Sign in at the top of the
  dashboard (after 5 wrong keys from one address, each further one costs a second). Scripts send `X-Admin-Key: <key>`.
- **API keys need your approval for normal access.** Apps may still send any API key, tag or nothing, and are
  served — but at low priority (waiting time counts `unapproved_weight`, 0.5) until you approve them on the
  *API keys* card. New keys show up there under "Waiting for approval" with the weight they ask for (`-2x`).
  Approving fixes the name shown and the weight; changing the key (even its `-2x` ending) needs a new approval.
  Clients that only send an `X-Client` header (no key) can be approved by name. **Create key** makes a random
  `llm_…` key, approved at once, shown only then. Only a hash of each key is stored; the keys never appear on
  the dashboard. Your own signed-in browser (e.g. the chat page) counts as approved.
- **Control card: timed overrides for a client tag**, ending by themselves (1–1440 min):
  - **boost** — its requests become interactive: they go first and may pause background work. Tick *throttle
    everyone else* to have all other clients throttled for the same time (e.g. while you work and agents run).
  - **throttle** — its requests run only when a machine is idle, like background work (without aging).
  - **pause** — nothing new of it starts; its requests wait (up to `background_max_wait`) until the pause ends.
  The same by API: `POST /api/overrides {"tag","mode","minutes","others"}`, `DELETE /api/overrides {"tag"}`.

Installs from before 4.1 that run without an admin key, and new ones with `"open_admin": true`, are open: anyone who can
reach the port can change settings (a warning shows on the dashboard), every tagged client has normal access and only
untagged ones count half.

**Small models and tools.** Models listed in `strip_tools_models` (the example lists the 0.5B) get requests
without `tools` / `tool_choice`: they are too small to call tools and would just echo the tool definitions as
JSON. The reply then carries `X-LocalLLM-Note: tools removed…`. Coding tools should use `fast` or `best`.

## Load, cost and alerts

- **Load over time** (1h / 6h / 24h / 7d / 30d / all time): tokens, requests, machine time or cost per time bucket, split by
  client tag, category, model, machine or priority.
- **What it would have cost:** map each local model to a cloud model on the dashboard; the same tokens are priced
  at that model's $ per 1M input/output tokens. Tick several cloud models to see all traffic priced at each, side by
  side. The built-in price list holds 2025 list prices as examples: check the providers' pricing pages and edit.
- **Alerts** (macOS notification on the proxy's Mac, and/or a webhook: ntfy topic URL for phone push, Slack or
  Discord incoming webhook, or any URL as JSON) when a machine goes offline or comes back, when requests wait in
  line too long, or when many requests fail. *Send test alert* checks the setup.
- **Live queue:** what is running and waiting, by priority and tag, with a cancel button.
- **Circuit breaker:** after `circuit_failures` (3) failures in a row a machine is skipped for `circuit_cooldown`
  (60 s). Machines without a configured order are tried fastest-first (measured writing speed).

### Example: two Macs

| Model | Machine order |
|---|---|
| Qwen3.8 27B **8-bit** | Studio |
| Qwen3.8 27B **4-bit** | Studio → Laptop |

Default chain: **1. 8-bit → 2. 4-bit**

| Situation | A request without a model goes to |
|---|---|
| Both Macs online | 8-bit on the Studio |
| Studio offline (asleep, travelling) | 4-bit on the Laptop (second default) |
| Studio busy with a long request | 4-bit on the Laptop, as long as the Studio says it's busy; then back to the Studio |
| Both offline | clear error: `503 no_machine_available`, listing what was tried |

A request for the **4-bit** goes to the Studio if it has the 4-bit loaded. If the Studio has the 8-bit loaded and
the Laptop has the 4-bit loaded, the Laptop answers, so the Studio keeps its 8-bit (with `prefer_loaded: 0` it would be
the Studio anyway).

## Scaling

Measured with `tools/loadtest.py` inside the Docker image (30 fake machines that each take 2 requests at once and
need 0.5 s per reply, 300 clients sending back to back, a mix of chat / best / background / streamed requests;
Docker Desktop on a laptop, 4 CPUs):

| | 3.4 | 4.0 |
|---|---|---|
| Requests served per second | 5.8 | 82.6 (the fake machines' limit is 120) |
| Requests that failed | 0 | 0 |
| Proxy CPU per routed request (on macOS) | ~210 ms | ~12 ms |

Run directly on macOS, the 3.4 proxy lost most requests under this load (macOS queues only 128 new connections;
Linux and Docker allow 4,096), 4.0 about 3%.

What changed: settings are read from a shared snapshot instead of being copied on every look-up; waiting requests
are indexed per machine slot and woken only when a slot they can use frees up (instead of every request re-checking
every 0.5 s); the place-in-line estimate is worked out every few seconds instead of on every wake-up; request logs
are written in batches by one thread; the listen queue is 4,096; dashboards share a 5 s stats cache.

Rules of thumb: one proxy handles dozens of machines and hundreds of connected clients (each open request holds
one thread; a few thousand are fine). The model machines are the bottleneck long before the proxy is. Health
checks run in parallel every `health_interval` s; paused machines aren't checked.
