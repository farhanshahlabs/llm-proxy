# LocalLLMProxy

One OpenAI-compatible endpoint in front of all your model machines - and, optionally, paid cloud models behind a
local privacy gatekeeper. Apps talk to one URL; the proxy decides which machine (or cloud account) answers, keeps
chat fast while agents and batch jobs run, and moves on to the next machine when one is offline or busy.

```
                     ┌──► Mac / PC / server: LocalLLMServer, Ollama, LM Studio, vLLM, llama.cpp ... (dozens)
apps & agents ──► LocalLLMProxy :8000 ──┤
 (hundreds)          │                  └──► cloud: OpenAI, Anthropic, DeepSeek, OpenRouter (optional)
                     └── dashboard, chat page, settings, metrics      ▲
                                                                       └── only after the privacy gatekeeper
```

- **Routing and failover:** model chains, categories (`chat`, `fast`, `best`, `background`, ...) with priorities,
  failover before anything reached the client, prompt-cache affinity, background work only on idle machines,
  images only to vision models, long prompts only to machines whose context fits.
- **For teams:** API keys you approve, per-key limits and weights, timed boost/throttle/pause, usage per client,
  a live queue, alerts (macOS, ntfy, Slack, Discord, webhook), Prometheus `/metrics`.
- **Cloud models, privately (optional, off by default):** approved keys may use Claude, GPT, DeepSeek or OpenRouter
  models. Every request is checked first by code and by a local model; secrets and personal data are replaced by
  placeholders (and restored in the reply), anything doubtful is answered locally instead. Money and token budgets,
  several accounts per provider with automatic failover. See [docs/CLOUD.md](docs/CLOUD.md).
- **Small and dependable:** Python standard library (cloud features add one package, `cryptography`), one folder,
  runs as a launchd/systemd service or in Docker.

## Tested with

| Role | Hardware | Notes |
|---|---|---|
| Model machine | MacBook Pro M5 Pro, 64 GB | LocalLLMServer (companion project) with Qwen3.8-27B 8-bit + MTP drafter, single stream |
| Model machine | MacBook Pro M1 Pro, 32 GB | LocalLLMServer with Qwen3.8-27B 4-bit |
| Proxy 3.4 (production) | Windows PC, Docker Desktop | ~39,000 requests / month from ~20 clients (agents, chat apps, scheduled jobs) |
| Proxy 4.0 | Docker on a MacBook Pro M5 Pro (4 CPUs) | All 313 tests in the container; load test with 30 machines and 300 concurrent clients, 83 requests/s, 0 errors (see [Scaling](#scaling)); migrated a real 3.4 database (settings and history kept) |

4.0 is new: its routing has run against fake machines and its cloud path against fake providers only. It hasn't
yet served real traffic or talked to a real cloud provider. Try it beside your current proxy before switching.

Any OpenAI-compatible server works as a machine; LocalLLMServer additionally tells the proxy what is loaded, how
busy it is, its context size and image support.

## Quick start

**Docker** (any Docker host; Windows PowerShell shown):

```powershell
Copy-Item .env.example .env                               # set PROXY_ADMIN_KEY (and PROXY_VAULT_KEY for cloud)
Copy-Item config\config.example.json config\config.json   # machine URLs (or add machines on the dashboard)
docker compose up -d --build
```

**Direct** (macOS / Linux, Python 3.9+):

```bash
git clone <this repo> ~/local-llm-proxy && cd ~/local-llm-proxy
cp config/config.example.json config/config.json   # edit the machine URLs, set "admin_key"
./install.sh                                       # tests, then a launchd / systemd --user service
```

Then open `http://<proxy>:8000/dashboard` (Docker: port 8333), sign in with the admin key, add machines, create an
API key per app (**API keys** card) and point the apps at `http://<proxy>:8000/v1` with that key. A local AI agent
can do the Docker setup for you: give it [docs/DOCKER_SETUP.md](docs/DOCKER_SETUP.md).

| What | Where |
|---|---|
| API for apps (OpenAI-compatible) | `http://<proxy>:8000/v1` - model = a category (`chat`, `best`, ...), a model id, an alias, or a cloud model |
| Dashboard | `/dashboard` (machines, routing, categories, queue, clients, statistics) |
| Settings (cloud, budgets, privacy) | `/settings` (admin only) |
| Chat page | `/` |
| Metrics | `/metrics` (Prometheus) |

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
| `chat` | 27B 8-bit (M5) → fast MoE (M1) → 27B 4-bit (M1) | interactive | chat apps: answered first; if the M5 is busy the M1 answers instead of making you wait |
| `fast` | fast MoE (M1) → 27B 4-bit (M1) → 27B 8-bit (M5) | high | quick answers |
| `quick` | Qwen2.5-0.5B (resident on the M5) | high | tiny decisions: yes/no, classify, extract |
| `best` | 27B 8-bit (M5) | normal | best quality, may wait its turn |
| `background` | 27B 8-bit (M5) | background | scheduled jobs that aren't time-critical |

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
  when every reachable choice is busy with background work alone (e.g. the M1 is offline) is the background
  request paused: cancelled on the machine, re-queued at its old place in line, and started again once the
  machine is idle. The client just sees a slower reply. (LocalLLMServer stops a cancelled generation after its
  `abandon_grace`, 15 s.)
- For a category, machines that would have to **switch models** are skipped while some machine can answer
  without switching, so a `fast` request never evicts the big model (`"allow_switch": true` to allow it).
  Requests for a model by its own name may still switch, as before.
- Priority can be overridden per request with an **`X-Priority`** header (`interactive`, `high`, `normal`,
  `background` or 0–3), and a client tag can have a default priority (used when the model isn't a category).

Replies carry `X-LocalLLM-Priority` and `X-LocalLLM-Queue-Ms` (time spent in line) besides the machine headers.

**Place in line.** A request that has to wait is told where it stands:
- streamed requests get SSE comments every 15 s: `: waiting for a free machine (ahead of you: 2, running: 1,
  estimated wait: 140 s)`;
- every reply carries `X-LocalLLM-Queue-Ahead` and `X-LocalLLM-Est-Wait-S` (when it first had to wait) and
  `X-LocalLLM-Weight`;
- `GET /v1/queue` (same API key / `X-Client` as the request) lists the caller's own requests with `ahead`,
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

1. Put the tag in the app's **API key** field, e.g. `MacM5Pi` (works in every OpenAI client), or
2. send an **`X-Client: MacM5Pi`** header, or
3. set the OpenAI **`user`** field.

API keys that look like real secrets (`sk-…`, long random strings) are never stored: they show as `key-1234`
(last 4 characters). Placeholders like `none`, `EMPTY`, `lm-studio` count as no tag. The proxy passes the tag
on to the machine as `X-Client`. An app that can't send headers just uses its API key field.

**No tag?** The caller is named by its IP address (e.g. `192.168.1.74`) instead of "untagged", and counts as
low priority: its waiting time counts half (`unapproved_weight`, 0.5). Set `unapproved_priority` (e.g.
`background`) to make low-priority callers never more urgent than that.

**Weights (`-2x`).** End a tag or API key with `-<n>x` to make its waiting time count `n` times: `MacM5Pro-2x`
shows up as `MacM5Pro` and, among requests of the same priority, goes ahead of a 1x request that has waited up to
twice as long; its background work also ages twice as fast. `0.1x`–`10x`; the dashboard's tag editor can set a
weight per tag too. A weight never lets a request jump a more urgent priority (chat stays first).

The caller's **IP** comes from `X-Forwarded-For` / `X-Real-IP` when a reverse proxy in front sets them, else
from the connection. Behind Docker Desktop (Windows/Mac) every connection appears to come from Docker's own
address, and there is no reliable way to see the real one; use tags there (or run the proxy natively).

On the dashboard (*Client tags*) each tag can get a default priority, a limit on requests at once and a limit per
hour (excess requests get `429` with `Retry-After`).

## Keeping agents' conversations cached

Agents resend their whole conversation every turn. A machine whose prompt cache still holds it starts answering
in seconds; otherwise it re-reads everything first (on the M5: ~2 minutes for a 32k+ prompt instead of ~6 s), and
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

Set **`admin_key`** in `config/config.json` (Docker: `PROXY_ADMIN_KEY` in `.env`) and restart. Then:

- **The dashboard stays readable for everyone; changing anything needs the key.** Sign in at the top of the
  dashboard (the key is checked once and replaced by a 30-day HttpOnly cookie; 5 wrong tries lock that address
  out for 10 minutes). Scripts send `X-Admin-Key: <key>`.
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

Without an admin key everything stays open as before (a warning shows on the dashboard), every tagged client has
normal access and only untagged ones count half.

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
| Qwen3.8 27B **8-bit** | MacBook Pro M5 |
| Qwen3.8 27B **4-bit** | MacBook Pro M5 → MacBook Pro M1 |

Default chain: **1. 8-bit → 2. 4-bit** (an M5 Pro 64 GB and an M1 Pro 32 GB)

| Situation | A request without a model goes to |
|---|---|
| Both Macs online | 8-bit on the M5 |
| M5 offline (asleep, travelling) | 4-bit on the M1 (second default) |
| M5 busy with a long request | 4-bit on the M1, as long as the M5 says it's busy; then back to the M5 |
| Both offline | clear error: `503 no_machine_available`, listing what was tried |

A request for the **4-bit** goes to the M5 if it has the 4-bit loaded. If the M5 has the 8-bit loaded and
the M1 has the 4-bit loaded, the M1 answers, so the M5 keeps its 8-bit (with `prefer_loaded: 0` it would be
the M5 anyway).

## Scaling

Measured with `tools/loadtest.py` inside the Docker image (30 fake machines that each take 2 requests at once and
need 0.5 s per reply, 300 clients sending back to back, a mix of chat / best / background / streamed requests;
Docker Desktop on a MacBook Pro M5 Pro, 4 CPUs):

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

## Configuration

`config/config.json` (not in git; another file with `LLM_PROXY_CONFIG`; the old `config.json` next to
`proxy.py` is still read if `config/config.json` doesn't exist). Settings can also be given as `LLM_PROXY_<NAME>` environment
variables. `backends`, `routes`, `default_chain`, `aliases`, `categories`, `pricing`, `tags` and `alerts` in the file only seed
the first start: after that
the dashboard owns them (saved in `state.json` in the data folder).

| Key | Default | Meaning |
|---|---|---|
| `name` | hostname | Shown on the dashboard |
| `listen_host` / `listen_port` | `0.0.0.0` / `8000` | Where the proxy listens |
| `health_interval` | `10` | Seconds between machine checks |
| `connect_timeout` | `3` | How long to wait for a machine before trying the next |
| `read_timeout` | `2700` | Longest silence allowed during a reply |
| `prefer_loaded` | `1` | Among online machines, ones that already run the model go first |
| `data_dir` | see below | Where `state.json` and `requests.db` live |
| `backends` | `[]` | `[{"id", "name", "url", "api_key"}]` |
| `routes` | `{}` | `{"<model>": ["<machine id>", ...]}` (primary first) |
| `default_chain` | `[]` | `["<model>", ...]` (first default first) |
| `aliases` | `{}` | `{"<short name>": "<model>"}` |
| `categories` | chat/fast/quick/best/background → `default` | `{"<name>": {"models": [...], "priority": "interactive\|high\|normal\|background", "description", "allow_switch"}}` |
| `pricing` | `{}` | `{"<local model>": "<cloud model in price_list>"}` |
| `price_list` | examples | `{"<cloud model>": {"in": $/1M, "out": $/1M}}` |
| `tags` | `{}` | `{"<tag>": {"priority", "max_in_flight", "max_per_hour"}}` |
| `alerts` | macOS on, no webhook | `{"macos", "webhook", "webhook_kind", "queue_backlog", "queue_wait_minutes", "error_rate_pct", "repeat_minutes"}` |
| `background_idle_seconds` | `60` | Longest idle time background work waits for (when the machine was busy recently) |
| `background_activity_window` / `background_busy_requests` | `300` / `4` | Background wait = idle seconds x (requests in this window / this many), capped at 1 (`0` requests = always the full wait) |
| `background_max_wait` | `21600` | A background request gives up after this long in line |
| `queue_max_wait` | `1800` | Other requests give up after this long in line |
| `background_aging_start` / `background_aging_full` | `300` / `600` | Background request starts gaining priority after this long in line / ranks as `normal` after this long (`0` = no aging) |
| `keepalive_seconds` | `15` | SSE comment interval while a streamed request waits |
| `resident_concurrency` | `4` | Requests at once to an always-loaded small model |
| `admin_key` | (none) | Needed to change settings; turns on API key approval |
| `unapproved_weight` / `unapproved_priority` | `0.5` / (off) | Unapproved or untagged callers: weight, and the most urgent priority they may get |
| `strip_tools_models` | `[]` | Models that get requests without `tools` |
| `cache_affinity_seconds` / `cache_conversations` / `cache_min_tokens` | `60` / `2` / `8000` | Prompt-cache-aware ordering (see above; `0` seconds = off) |
| `circuit_failures` / `circuit_cooldown` | `3` / `60` | Skip a machine after this many failures in a row, for this long |
| `health_timeout` / `health_misses` | `10` / `3` | A machine that connects but answers its health check slowly counts as offline only after this many slow answers in a row (busy machines stay online, and keep their prompt-cache memory) |
| `trusted_proxies` | loopback, Docker networks | Reverse proxies whose `X-Forwarded-For` is believed |
| `queue_timeout_status` | `503` | Status of a "waited too long in line" answer (sent with `x-should-retry: false` and `Retry-After`) |
| `backends[].api_key` | (none) | Key the proxy sends to that machine (also settable on the dashboard) |
| `vault_key` | (none) | Same as `PROXY_VAULT_KEY`, for direct installs; needed for cloud models |

Data folder: macOS `~/Library/Application Support/LocalLLMProxy`, Linux `~/.local/share/localllmproxy`.
Logs: macOS `~/Library/Logs/LocalLLMProxy/proxy.log`, Linux `journalctl --user -u localllmproxy`.

### Admin API (what the dashboard uses)

`GET /api/state`, `GET /api/stats?range=1h|6h|24h|7d|30d|all&group=tag|category|model|backend|priority`,
`GET /api/queue`, and JSON `POST`s:
`/api/machines` `{name, url}` (DELETE with `{id}` removes), `/api/machines/enable` `{id, enabled}`,
`/api/routes` `{model, order: [ids]}`, `/api/default_chain` `{models: [...]}`,
`/api/models/enable` `{model, enabled}`, `/api/aliases` `{alias, model}`, `/api/check`,
`/api/machines/settings` `{id, concurrency, api_key}`, `/api/categories` `{name, models, priority, description, allow_switch}`
(DELETE `{name}`), `/api/tags` `{tag, priority, max_in_flight, max_per_hour}` (DELETE `{tag}`),
`/api/pricing` `{model, cloud}`, `/api/price_list` `{name, in, out}` (DELETE `{name}`), `/api/compare` `{names}`,
`/api/alerts` `{...}`, `/api/alerts/test`, `/api/queue/cancel` `{id}`, `/api/keys/create` `{name, weight, cloud}`,
`/api/keys/update` `{id, name, weight, cloud}`. Cloud settings: `/api/cloud/...` (see [docs/CLOUD.md](docs/CLOUD.md)).
`GET /metrics` (Prometheus), `GET /v1/queue` (a client's own requests and place in line).

## Security

- **Admin key** (`admin_key` / `PROXY_ADMIN_KEY`): without it everything is open to anyone who can reach the
  port, and cloud features can't be switched on. With it, changes need the key, API keys need your approval, and
  signed-out visitors see only routing health (no client names, addresses or machine URLs).
- **Clients' API keys are never passed on** to machines or providers. A machine that needs a key (e.g.
  LocalLLMServer with `api_keys`) gets the one you set for it on the dashboard.
- **X-Forwarded-For is believed only from `trusted_proxies`** (default: this machine only), so callers can't
  pretend to be someone else by IP.
- Cloud keys and the privacy vault are encrypted (AES-256-GCM) with `PROXY_VAULT_KEY`; keys never appear in the
  dashboard, `/api/state`, logs or error messages. The gatekeeper fails closed. Details: [docs/CLOUD.md](docs/CLOUD.md).
- No TLS: keep it on a trusted network or a VPN (e.g. Tailscale), or put a reverse proxy with TLS in front.

## Updating

```bash
./package.sh     # -> dist/LocalLLMProxy-<version>-<date>.zip (never contains config/config.json or .env)
```

Copy the zip to the proxy machine, unzip it over the existing folder and follow [docs/UPDATING.md](docs/UPDATING.md)
(Docker: rebuild and swap the container; direct: re-run `./install.sh`). Settings, keys and history carry over.

## Tests

```bash
cd app && python3 -m unittest discover -s tests -v                              # direct (cloud tests need cryptography)
docker run --rm localllmproxy:latest python -m unittest discover -s /app/tests  # Docker image
python3 tools/loadtest.py --machines 30 --clients 300                           # load test
```

The end-to-end tests start the real proxy against fake machines and fake cloud providers: failover, categories,
priority scheduling, background work, tags and approvals, health checks, capacity learning, image and context
routing, keep-alives, the cloud path (anonymising, restoring across stream chunks, header stripping, keep-local,
budgets, account failover, fail-closed gatekeeper), Anthropic translation, PDFs and more (313 tests).

## Uninstall

```bash
./uninstall.sh            # stops the service; keeps config and data
./uninstall.sh --purge    # also deletes routing settings and request history
```

## License

[GPL-3.0](LICENSE): use it, change it, share it; changed versions you distribute stay open source under the same
license.
