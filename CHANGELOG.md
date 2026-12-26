# Changelog

Updating an existing install: [docs/UPDATING.md](docs/UPDATING.md) (it has a "From 3.x to 4.0" section).

## 4.0.1

- **Thinking levels for apps.** `/v1/models` lists each model's thinking levels in the field names apps read:
  `reasoning` (`supported_efforts`, `default_effort`, like OpenRouter), `supported_parameters` and `capabilities`
  (`thinking`, `vision`), next to `reasoning_efforts`. Categories and aliases show the levels of their first model.
  Taken from LocalLLMServer 1.4.1+ (`reasoning` in `/admin/info`), or built from `reasoning_efforts` of older ones.
  New: `GET /v1/models/{id}`.
- **A level always turns thinking on.** A request with a level and `enable_thinking: false` no longer fails on
  templates such as Qwen4's (the level wins).
- **Chat page:** the Thinking checkbox is now a level picker with the levels of the selected model.
- **Dashboard:** the live queue and recent requests show each request's thinking level (grey = the model's default).
  The levels come from the machines every few seconds, so a different model brings its own levels automatically.

## 4.0.0

The proxy now scales to dozens of machines and hundreds of clients, survives busy machines better, routes images,
long prompts and PDFs to machines that can take them, and can optionally send requests to paid cloud models behind a
local privacy gatekeeper. Settings, approved keys and history from 3.x carry over.

### Scaling

Measured with `tools/loadtest.py` (30 fake machines, 300 clients, one laptop): about 81 requests/s routed instead of
4.9, and about 12 ms of proxy CPU per request instead of 210 ms.

- Settings are read from a shared snapshot instead of being copied on every look-up.
- Waiting requests are indexed per machine slot and woken only when a slot they can use frees up, instead of every
  request re-checking every 0.5 s.
- The place-in-line estimate is worked out every few seconds instead of on every wake-up.
- Request logs are written in batches by one thread.
- The listen queue is 4,096 connections (was 128).
- Dashboards share a 5-second stats cache.
- Paused machines aren't health-checked any more (they are checked again when resumed).

### Reliability

- **Slow health checks don't mark a busy machine offline.** A machine that connects but answers slowly stays online
  until `health_misses` (3) slow answers in a row, each allowed `health_timeout` (10 s). A refused connection still
  counts at once. Busy machines keep their prompt-cache memory.
- **A machine that answers "busy" gets fewer requests for 10 minutes.** If it answers 409/429 while the proxy
  thought it had room, the proxy learns its real capacity: at most what it was running then.
- **Retries of a busy machine back off** (2, 4, 8 ... 30 s) instead of every 2 s.
- **The circuit breaker forgets old failures** when a machine comes back after an outage, so one later failure can't
  trip it.

### Routing

- **Queue status in the reasoning field** (opt-in). With the request header `X-LocalLLM-Status: reasoning`, a
  waiting streamed request also gets its place in line as real chunks in `delta.reasoning_content` /
  `delta.reasoning` ("Queued: 2 ahead of you, 1 running, about 5 min."), which apps like OpenCode show. Sent when
  the numbers change, else once a minute, always before any model output.
- **Early headers for background streams.** A streamed background request gets its headers and `: working`
  keep-alives at once, even when a machine takes it straight away (its reply is still collected completely before it
  is sent). Clients with header timeouts no longer give up and retry.
- **Keep-alives before the first byte.** While a machine reads a long prompt, a streamed request starts its stream
  after `keepalive_seconds` (15 s) and gets SSE comments (and, with the status header, "Reading your prompt on
  ..."), so idle timeouts don't drop it. A failure after that still moves to the next machine.
- **Images only to vision models.** A request with images skips models a machine serves text-only, instead of a
  wasted round trip or a model switch. If no model in its chain reads images: a clear `400 images_not_supported` at
  once.
- **Context-aware routing.** A long prompt skips machines whose context window is too small, as long as some machine
  can take it whole (a smaller machine might silently compact the conversation).
- **Richer `/v1/models`.** Each model, category and alias lists `context_length` (also as `max_context_length` and
  `max_model_len`), `vision`, `reasoning_efforts` and, for categories, `priority` and `description`.
- **PDF attachments.** `file` / `input_file` parts with a PDF become its text plus page images (first 20 pages at
  110 dpi; `LLM_PROXY_PDF_MAX_PAGES`, `LLM_PROXY_PDF_DPI`), which any vision model can read. Needs poppler
  (`pdftoppm`, `pdftotext`; in the Docker image). Without it: a clear `400 pdf_not_supported`.
- **Queue timeouts aren't retried at once.** A request that waited too long in line gets `503 queue_timeout` with
  `x-should-retry: false` and `Retry-After: 600`, so SDKs don't put it straight back in line for hours.
  `queue_timeout_status` changes the status (e.g. `422` for clients that retry every 5xx).

### Security

- **Clients' `Authorization` headers are never passed on** to machines or providers. A machine that requires a key
  gets the one set for it (`backends[].api_key`, or `POST /api/machines/settings`). Machine keys never appear in
  `/api/state`.
- **`X-Forwarded-For` / `X-Real-IP` are believed only from `trusted_proxies`** (default: this machine only;
  `PROXY_TRUSTED_PROXIES` in `.env`).
- **Signed-out `/api/state` is reduced** to routing health: no client names, keys, addresses, machine URLs, errors,
  alert targets or limits.

### Cloud & privacy (optional, off by default)

Details: [docs/CLOUD.md](docs/CLOUD.md).

- **Cloud models**: Anthropic, OpenAI, DeepSeek and OpenRouter with API keys, several accounts each. One canonical
  name per model, mapped to each provider's id. Only for approved API keys with *cloud allowed*; names, IP addresses
  and unapproved keys are refused. Used only when a request names a cloud model or cloud category.
- **Privacy gatekeeper**: every part of the request is checked by code (`sanitize.py`: secrets, keys, tokens,
  addresses, card numbers, IBANs, GPS ..., and values under secret-looking key names in YAML/JSON/INI/.env) and by a
  local model (`gatekeeper.py`: names, street addresses, secrets in sentences). The model can only make things
  stricter; it fails closed. Images are read by a local vision model first (`images.py`); metadata (EXIF/GPS, PNG
  text) is stripped from images that go out.
- **Placeholders and vault**: consistent per conversation, realistic stand-ins for IPs, MACs and e-mails, stored
  encrypted (`vault.py`, AES-256-GCM via `PROXY_VAULT_KEY`), deleted 7 days after last use. Real values are put
  back into replies, across stream chunks and inside tool-call arguments (`restore.py`).
- **Kept local**: anything doubtful is answered by a local category instead, with `X-LocalLLM-Note: kept local
  (<reason>)`. Cloud replies carry `X-LocalLLM-Privacy`.
- **Budgets** (`budget.py`): money and token limits per day, week or month; reserve before, settle after; alerts at
  80% and 100%; `429 budget_exceeded`.
- **Accounts and failover** (`accounts.py`): rate limits cool down, empty accounts are skipped and re-checked,
  revoked keys are disabled, provider errors open a circuit breaker; conversations stick to their account for the
  provider's prompt cache.
- **Anthropic translation** (`anthropic_api.py`): OpenAI chat format to the Messages API and back, incl. tools,
  streaming, images, thinking (signed thinking blocks round-trip via `thinking_blocks`) and prompt-cache markers.
- **Claude Code add-on** (`claude_code.py`): chat-only use of your own subscription, all tools off; personal use
  only; Docker build argument `WITH_CLAUDE_CODE=1`.
- **Settings page** (`/settings`, admin only), **Preview** (what would be sent), **Self-test** (fake samples with
  planted secrets and names; catch rate per kind), and a **7-day record** of the anonymised requests as sent.
- New dependency for these features only: `cryptography` (in the Docker image). Everything else stays standard
  library.

### Ops

- **`/metrics`** in Prometheus text format: machines up, running and capacity, queue waiting/running/oldest wait,
  uptime, and the cloud gauges. No labels with client names or IP addresses.
- **`tools/loadtest.py`**: the real proxy in front of many fake machines and clients; reports throughput, latency
  percentiles, proxy overhead, errors and CPU.
- New request-log columns (`backend_id`, `busy_retries`, `provider`, `account`, `cost_usd`, `verdict`, `findings`,
  `internal`), added automatically on the first start.
- The Docker image adds poppler (PDFs), tzdata (budget periods) and `cryptography`; the optional Claude Code variant
  adds Node.js.
- New docs: [docs/DOCKER_SETUP.md](docs/DOCKER_SETUP.md), [docs/UPDATING.md](docs/UPDATING.md),
  [docs/CLOUD.md](docs/CLOUD.md), [CONTRIBUTING.md](CONTRIBUTING.md).

## 3.x (summary)

Versions before 4.0 had no changelog. The main steps:

- **3.0**: the project layout used since (code in `app/`, settings in `config/config.json`, data in a separate data
  folder); background work waits for idle machines according to recent demand (`background_activity_window`,
  `background_busy_requests`).
- **3.2**: the admin key: changing settings needs it, API keys need approval for normal priority, unapproved and
  untagged callers count half (`unapproved_weight`, `unapproved_priority`); `strip_tools_models` for models too small
  to use tools.
- **3.4**: prompt-cache-aware ordering: an agent's next turn goes back to the machine that has its conversation
  cached (`cache_affinity_seconds`, `cache_conversations`, `cache_min_tokens`).
- Also during 3.x: client weights (`-2x`), timed boost / throttle / pause per client, the place in line
  (`/v1/queue`, `X-LocalLLM-Queue-Ahead`), thinking options retried without them when a model refuses them, and
  reasoning levels mapped onto what a model accepts.

Before 3.x: categories and priorities, background aging (2.x); failover between machines and the dashboard (1.x).
