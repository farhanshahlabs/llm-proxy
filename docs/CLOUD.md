# Cloud models and the privacy gatekeeper

LocalLLMProxy can send chosen requests to paid cloud models (Claude, GPT, DeepSeek, and many more through
OpenRouter). Before anything leaves your network, every request is checked locally: by code, and by one of your own
local models. Secrets and personal data are replaced by placeholders, and the real values are put back into the
reply. Anything doubtful is answered by a local model instead.

It is **off by default**. Nothing goes to a cloud provider until you set it up and switch it on.

Typical use: a coding agent (OpenCode, pi, Aider, Continue ...) works on configuration files, for example a Home
Assistant setup, and you want a stronger model for a hard task without sending your tokens, passwords, addresses and
family names to a provider.

## Contents

- [What it protects, and what it doesn't](#what-it-protects-and-what-it-doesnt)
- [Requirements](#requirements)
- [Setup](#setup)
- [Using cloud models from an app](#using-cloud-models-from-an-app)
- [What happens to a request](#what-happens-to-a-request)
- ["Kept local" and the reply headers](#kept-local-and-the-reply-headers)
- [Privacy settings](#privacy-settings)
- [Budgets](#budgets)
- [Accounts and failover](#accounts-and-failover)
- [Models and prices](#models-and-prices)
- [The 7-day record](#the-7-day-record)
- [What left for the first time](#what-left-for-the-first-time)
- [Ask first](#ask-first)
- [Trial mode](#trial-mode)
- [Preview and self-test](#preview-and-self-test)
- [Claude Code subscription (optional add-on)](#claude-code-subscription-optional-add-on)
- [Admin API](#admin-api)
- [Troubleshooting](#troubleshooting)

---

## What it protects, and what it doesn't

**It does:**

- Find secrets and personal data by code: passwords, tokens and API keys, JWTs (incl. Home Assistant long-lived
  tokens), PEM private keys, IP and MAC addresses, e-mail addresses, phone numbers, URLs with `user:password`, card
  numbers (Luhn check), IBANs (checksum), serial numbers, GPS coordinates, Wi-Fi keys, long random strings, and the
  value of any key named like `password`, `token`, `ssid`, `latitude` ... in YAML, JSON, INI, `.env`, URL queries,
  HTTP headers and command-line flags.
- Know the words that tell of a secret in 26 languages ("salasana on ...", "Mein Passwort ist ...", "use 4471 for the front
  door"), and personal numbers where the form or a word beside it says what they are: identity numbers of 11 countries,
  passports, dates of birth, number plates, card codes, accounts, streets with a number, places in links.
- Hide a name everywhere once it was found: with endings, in Finnish forms (`Mikko`, `Mikon`) and inside other words
  (`SaraPhone`). In texts about Home Assistant the names of things and places are found without a model.
- Ask a local model about what code can't recognise (next list).
- Check every part of the request: system prompt, all messages, tool definitions, tool calls and tool results
  (file contents, command output), images.
- Replace each value with a placeholder that stays the same for the whole conversation of one API key, and put the real values back
  into the reply, also inside streamed tool-call arguments, so an agent writes the right values to disk.
- Never put a real value into a web address that you or your system prompt didn't mention (`protect_links`). A page that
  an agent reads could otherwise make the cloud model write a link or a command that carries your password away. The
  placeholder stays there, and `X-LocalLLM-Note` (streams: `localllm_note` in the last event) says why.
- Send nothing that identifies the client: fresh headers (only the provider key), no `user` or `metadata` fields, no
  `X-Forwarded-For`.
- **Fail closed:** if a check can't run (the local model is offline or too slow, an image can't be read), the
  request is answered locally instead of being sent.

**Only the local model can find:** names of people in a sentence ("my boss Liisa said no"), a password that is an
ordinary word without anything beside it that says so, a street without a number, and everything that is private by its
meaning: illnesses, money, plans, when nobody is at home. Without a checking model these leave.

**It doesn't:**

- Make leaks impossible. It lowers the risk. A local model can miss a name; code can't know that "Rosewood" is your
  street. Measure it on your own data with [Preview and self-test](#preview-and-self-test), and read the
  [7-day record](#the-7-day-record).
- Hide who you are from the provider. Fully cleaned text can still identify you through distinctive project names,
  code or writing. The provider also sees your public IP address (a VPN hides that).
- Protect against the provider itself. What is sent is stored under the provider's own terms and privacy policy, in
  the provider's country. Read them, especially for providers outside your jurisdiction.
- Fetch or check images given as web links, or read attachments other than text, images and PDF. Such requests stay
  local.
- Replace provider-side spending limits. Budgets are enforced by the proxy, approximately (see [Budgets](#budgets)).

---

## Requirements

| What | Why | How |
|---|---|---|
| Admin key | Cloud features refuse to turn on without one | Docker: `PROXY_ADMIN_KEY` in `.env`. Direct: `admin_key` in `config/config.json` |
| Vault key | Encrypts the cloud API keys and the placeholder vault (AES-256-GCM) | Docker: `PROXY_VAULT_KEY` in `.env`. Direct: `vault_key` in `config/config.json`, or `PROXY_VAULT_KEY` in the environment. 16+ characters: `openssl rand -base64 32` |
| `cryptography` package | AES-GCM isn't in Python's standard library | Included in the Docker image. Direct: `python3 -m pip install --user cryptography` |
| At least one local model for the checks | The gatekeeper model reviews text code can't judge | Default: category `fast`, fallback `best`. Any local model works; a mid-size instruction model is enough |
| A local vision model (for images) | Images are read locally before anything is decided | Default: category `best`. Without one, requests with images stay local |
| A local model for "kept local" answers | Requests that must not leave are answered here | Default: category `best` |
| A cloud account | An API key from a provider | Anthropic, OpenAI, DeepSeek, OpenRouter |

**Keep a copy of the vault key** somewhere safe, outside the proxy machine. Without the exact same key the saved cloud
keys can't be read and must be entered again. Never change it on a running install. Backups of the data folder or
Docker volume need the key to be useful.

After setting the keys, restart the proxy (Docker: `docker compose up -d`; direct: `./install.sh`).

---

## Setup

Open `http://<proxy>:8333/settings` (direct install: port 8000) and sign in with the admin key. The Settings page is
for the admin only. Every step can also be done through the [admin API](#admin-api); the examples use `curl` with
`K` set to the admin key and `P` to the proxy's URL:

```sh
K='<admin key>'; P='http://localhost:8333'
```

### 1. Check the status

The Settings page shows what is missing. Or:

```sh
curl -s -H "X-Admin-Key: $K" $P/api/cloud/status
```

`problems` lists what still blocks cloud requests, e.g. `PROXY_VAULT_KEY is not set`, `no cloud account is set up
yet`, `cloud models are switched off`. `encryption: true` means the vault key and `cryptography` work.

### 2. Choose the local models for the checks

Section **Privacy gatekeeper**. Each field takes a local category or model name:

| Setting | Default | Meaning |
|---|---|---|
| Gatekeeper model (`gatekeeper.model`) | `fast` | Reviews the text for names, addresses and secrets in sentences. Empty = code only (not recommended) |
| Fallback (`gatekeeper.fallback`) | `best` | Used when the gatekeeper model doesn't answer |
| Model required (`gatekeeper.model_required`) | on | No answer from either model: keep local. Off: code alone decides then |
| Timeout (`gatekeeper.timeout`) | `90` s | Per model call (text review or reading an image); the whole review of one request may take twice that |
| Images (`gatekeeper.images`) | on | Read images with the vision model. Off: requests with images always stay local |
| Vision model (`gatekeeper.vision_model`) | `best` | A local model that reads images |
| Second model for text (`gatekeeper.second_model`) | empty = off | Another local model that checks again, see [Second look](#second-look) |
| Second vision model (`gatekeeper.second_vision_model`) | empty = off | Another local model that reads images again |
| Kept-local answers (`keep_local_category`) | `best` | What answers a request that must not leave |

Make sure these categories (or models) exist and reach a machine that is usually online. If they don't, every cloud
request is kept local.

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/gatekeeper \
  -d '{"gatekeeper":{"model":"fast","fallback":"best","vision_model":"best"},"keep_local_category":"best"}'
```

#### Second look

A small model misses a name now and then. Another one misses other names. With a **second model** set, a request goes to a cloud model only if both agree:

- It looks at requests in which a name, an address or one of your always-hide words was found, in which something is **written like a name** (a word with a capital
  inside a sentence, or a script without capitals), or that came with images. Others, like "what is two plus two?", are not worth the time.
- **They disagree** if the second one finds something private that could still be read in what is about to leave, or would keep it local. Then the request stays
  local, with the reason `two local models disagree about what is private in it`. What only the first one found is hidden, so that is no disagreement.
- **No answer from the second one keeps the request local**, also if *Model required* is off.
- **Images:** a second vision model reads the picture again. Without one, the second model for text judges what the first one read. If it finds anything, the
  request stays local.

It costs time: one more answer of a local model for each new piece of text. What was checked is remembered, so later turns of a conversation are quick. More requests stay
local. Choose a model that is really a different one; the same name twice is refused, but the proxy can't see if a category leads to the same model.
A name that both miss still goes out: [always-hide words](#privacy-settings) stay the most reliable protection.

### 3. Add a cloud account

Section **Add an account**: provider, a label, the API key. They then show under **Cloud accounts**. After saving, the key is shown only as its last 4 characters.
**Test** checks the key: DeepSeek and OpenRouter report the balance; for Anthropic and OpenAI it sends a 5-token
request to the cheapest model of that provider (a tiny cost).

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/accounts \
  -d '{"provider":"anthropic","label":"Anthropic main","api_key":"<provider key>"}'
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/accounts/test -d '{"id":"<account id>"}'
```

Providers: `anthropic`, `openai`, `deepseek`, `openrouter` (and `claude_code`, see the
[add-on](#claude-code-subscription-optional-add-on)). An optional `base_url` points an account at another
OpenAI-compatible endpoint of the same provider style.

Use API keys, which are billed per token. Consumer subscriptions (Claude Pro/Max, ChatGPT Plus) aren't meant to be
used by other apps through a proxy. Also set a spending limit in each provider's own console, as a backstop.

### 4. Check models and prices

Section **Cloud models**: the cloud models the proxy knows, their prices, and which accounts offer each one. Switch off
models you don't want offered. Check the prices against the providers' pages (see [Models and prices](#models-and-prices)).

### 5. Set budgets

Section **Budgets**: at least one money limit for all models, e.g. $20 per month. See [Budgets](#budgets).

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/budgets \
  -d '{"scope":"all","unit":"usd","period":"month","limit":20}'
```

### 6. Try the checks on your own data

Section **Preview**: paste a typical file or conversation and see exactly what would be sent. Run the **Self-test**.
See [Preview and self-test](#preview-and-self-test). Add family names or project words that must always be hidden
([Privacy settings](#privacy-settings)).

Better still, let it run on your real requests for some days: [Trial mode](#trial-mode).

### 7. Switch cloud models on

The switch is in the **Status** section, or:

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/enable -d '{"enabled":true}'
```

This is refused (409) while the admin key, the vault key or the privacy modules are missing.

### 8. Allow API keys to use the cloud

Only approved **API keys** with **cloud allowed** may use cloud models. Tick it for a key on the Settings page
(**Clients allowed the cloud**), or through the API; or create a new key with it:

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/keys/create -d '{"name":"laptop-agent","cloud":true}'
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/keys/update -d '{"id":"<key id>","cloud":true}'
```

The first returns the new key once (`"key": "llm_..."`).

### 9. Optional: cloud categories

A cloud category is a name for an ordered list of cloud models, e.g. `cloud-best` = Claude Sonnet, then GPT. The
proxy tries the next model only when no account can serve the previous one.

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/categories \
  -d '{"name":"cloud-best","models":["claude-sonnet-5-5","gpt-6.2-sol"],"description":"Hard tasks"}'
```

---

## Using cloud models from an app

Point the app at the proxy as for local models:

| Setting | Value |
|---|---|
| Base URL | `http://<proxy>:8333/v1` |
| API key | an approved key with cloud allowed (`llm_...`) |
| Model | a cloud model name (e.g. `claude-sonnet-5-5`, `gpt-6.2-sol`, `deepseek-v4-pro`) or a cloud category |

- Model names are the proxy's own canonical names, the same for every provider (case doesn't matter). The proxy maps
  them to each provider's id. `GET /v1/models` lists them (`"owned_by": "cloud"` and `"cloud-category"`) while the
  cloud is ready, with context length and image support.
- The cloud is used **only** when the request names a cloud model or cloud category. There is no automatic switch
  between local and cloud models.
- Programs can speak three formats, each with every cloud model: OpenAI chat (`/v1/chat/completions`), Anthropic's Messages
  (`/v1/messages`) and OpenAI's Responses (`/v1/responses`). See [Three formats](#three-formats).
- Inside, everything is the OpenAI chat format, also for Claude: the proxy translates to Anthropic's Messages API and back
  (system prompt, tools and tool calls, images, thinking, streaming, prompt caching). `temperature`, `top_p` and
  `top_k` are dropped for Claude. Claude's signed thinking blocks come back in the vendor field
  `message.thinking_blocks` (streaming: `delta.thinking_blocks`); clients that keep unknown fields send them back
  unchanged, which keeps thinking working across tool calls. Only blocks this proxy received itself in the same
  conversation go back to Claude; all others are left out, because nothing in them can be checked and changed.
- Only fields the proxy knows are passed on. Left out on purpose: `user`, `metadata`, `store`, audio output, the place in
  `web_search_options`, providers' own tools, and OpenRouter's `models`, `route`, `plugins` and `transforms`. Call ids are
  replaced by `call_1`, `call_2` ...
- `reasoning_effort` works for all providers.

### Three formats

| Your program speaks | Address | Base URL to enter |
|---|---|---|
| OpenAI chat | `/v1/chat/completions` | `http://<proxy>:8333/v1` |
| OpenAI Responses | `/v1/responses` | `http://<proxy>:8333/v1` |
| Anthropic Messages | `/v1/messages` | `http://<proxy>:8333` (these programs add `/v1` themselves) |

The format has nothing to do with the provider: a program for Anthropic's format can use an OpenAI model, and the other way round. A request in
one of the last two is translated into the chat format **before** anything is checked, and the answer is translated back after your real values
were put in. So the same checks, budgets and records count for all three, and **the 7-day record shows the request in the chat format**.
Streaming, tools, pictures, PDFs, thinking and answers by a JSON schema work in all of them.

- **Thinking blocks** come with your real values, to read. The signed original, with placeholders, travels in the field that programs send back
  unread (`signature`, or `encrypted_content` for Responses). It is longer than Anthropic's own, and only this proxy can use it.
- **Responses:** the proxy keeps no answers. `previous_response_id`, `conversation`, `background`, stored `prompt`s and `item_reference` get a `400`
  that says so; programs have to send the whole conversation (`store: false`, as Codex does). Tools that take plain text (`custom`) work.
- **Not passed on:** a provider's own tools (web search, computer use, code execution), `metadata`, and the accounting line that Claude Code puts before
  its system prompt. Parts of a kind the proxy doesn't know, like a file given by its id, keep the request local.
- `/v1/messages/count_tokens`, `/v1/embeddings` and `/v1/completions` get `400 format_not_supported` with a cloud model.
- **Kept local?** Then a local machine gets the request as your program sent it, at the same address. Not every model server speaks
  `/v1/messages` and `/v1/responses`.

**Who may use cloud models:**

| Caller | Cloud models |
|---|---|
| Approved API key with **cloud allowed** | yes |
| Approved API key without it | `403 cloud_not_allowed` |
| Unapproved key, a name only (`X-Client`), an IP address, no key | `403 cloud_not_allowed` (names and IPs can be faked) |
| The admin key used as an API key | `403`: create an API key for the app |
| Any caller while no admin key is set | `503 cloud_unavailable` |

---

## What happens to a request

1. **Ready?** The admin key, the vault key and `cryptography` are there, the cloud is switched on, at least one
   account is enabled. Else `503 cloud_unavailable`.
2. **Who is asking.** An approved API key with cloud allowed, else `403 cloud_not_allowed`.
3. **Known fields only** (`outgoing.py`). The request is built anew from a list of known fields with known types. A
   message part of an unknown kind: kept local.
   **Images.** Each image (a `data:` URL; JPEG, PNG or WebP) is read by the local vision model, which writes out its
   text and describes it. That description goes through the checks below. Nothing sensitive: the original image is
   sent, with its metadata removed (EXIF incl. GPS, PNG text chunks, XMP, thumbnails, further frames). Something
   sensitive: only the anonymised description is sent, as text. Web links, or an image that wasn't provably read as a
   whole: kept local. For that the model has to say that it saw the picture and could read all of it, its answer must not
   be cut off at the length limit (2,048 tokens), and it must have read a random number from a test picture on that
   machine in the last 6 hours. A model that is too small may never manage this; then pictures stay local. A picture is read once
   in a conversation, not again each time the program sends the history. PDF attachments are turned
   into their text and page images first (poppler), so they go through the same checks.
4. **Code checks** (`privacykit/sanitize.py`) every text in the request. A PEM private key, or the contents of Home Assistant's
   `secrets.yaml` or `.storage/auth*`: kept local at once.
5. **The gatekeeper model** (`privacykit/gatekeeper.py`) gets what code couldn't judge, in chunks of about 2,000 tokens, with
   thinking off. It can only *add* findings or make the verdict stricter, never relax it. An item it
   writes differently than the text is looked for word by word; if it can't be found, the model is asked once more, and then
   the request is kept local. Results are cached per chunk, so an agent's resent history isn't checked again.
6. **Placeholders.** Every finding is replaced (see [Placeholders](#placeholders)). Then code scans the outgoing
   request once more; anything it still recognises: kept local.
   Steps 4 and 6 run in processes of their own (up to four, at most two for one client) with a time limit: 20 seconds, and one more for
   every 20,000 characters (`LLM_PROXY_CHECK_SECONDS` changes the 20). What takes longer is kept local, and nobody else waits for it.
7. **Budget.** The most this request could cost is reserved. A limit would be passed: `429 budget_exceeded`.
8. **Account.** The best account that offers this model; on failure the next one ([Accounts and failover](#accounts-and-failover)).
9. **Send**, with fresh headers and a body rebuilt from the fields the provider understands.
10. **Reply.** Placeholders are turned back into the real values, also across stream chunks and inside tool-call
    arguments (JSON-escaped where needed). Cost is settled. The anonymised request is kept 7 days for the admin (what is older is deleted every hour).

### Placeholders

| Found | Sent as |
|---|---|
| Secrets, names, addresses ... | `__SECRET_1__`, `__PERSON_2__`, `__ADDRESS_1__` ... (valid in YAML, JSON, Jinja and code) |
| A name inside an identifier | lower-case form: `light.alice_room` becomes `light.person_2_room` |
| IPv4 / IPv6 addresses | stand-ins from the documentation ranges: `192.0.2.x`, `198.51.100.x`, `203.0.113.x`, `2001:db8::` |
| MAC addresses | `02:00:00:xx:xx:xx` (same separator, case and length) |
| E-mail addresses | `user1@example.com` |

Stand-ins keep configs valid, and models treat them naturally. Each value gets the same placeholder in every turn of
a conversation, so the conversation stays coherent and the provider's prompt cache keeps working. The mapping is kept
in the vault (`vault.db` in the data folder), encrypted, and deleted 7 days after the conversation was last used, on the disk and in the memory.
Values that are not personal are sent as they are: loopback addresses, version numbers, UUIDs, generic room and device
names ("Kitchen", `light.bedroom_ceiling`), `!secret` references, `${ENV}` references, Jinja templates.

---

## "Kept local" and the reply headers

A request that must not leave is answered by the **kept-local** category (`best` by default) with the original,
unchanged request. The app gets a normal reply, from a local model. Replies tell you what happened:

| Header | Example | Meaning |
|---|---|---|
| `X-LocalLLM-Machine` | `cloud:anthropic` | Answered by a cloud provider (for kept-local replies: the local machine's name) |
| `X-LocalLLM-Model` | `claude-sonnet-5-5` | The cloud model that answered |
| `X-LocalLLM-Privacy` | `sent` / `anonymised (ip 2, person 1, secret 3)` | Cloud replies only: nothing was replaced, or what was replaced (counts per kind, never values) |
| `X-LocalLLM-Note` | `kept local (the gatekeeper model judged it too sensitive)` | The request was answered locally; the reason follows |
| `X-LocalLLM-Note` | `the model wrote placeholders it was never given: __SECRET_9__` | Non-streamed replies only: the cloud model invented a placeholder; it is left as is. For streams this shows up as an event on the dashboard |

Common reasons for "kept local": `the gatekeeper model didn't answer (...)`, `the gatekeeper model judged it too
sensitive`, `the final check still found ...`, `an image given as a web link can't be checked`, `the request has
images and image checks are off`, `the privacy check took too long`, `two local models
disagree about what is private in it`, a private key, Home Assistant secrets.

---

## Privacy settings

Section **Privacy gatekeeper** on the Settings page, or `POST /api/cloud/gatekeeper {"privacy": {...}}` (some settings only through the API):

| Setting | Default | Meaning |
|---|---|---|
| `kinds` | all on | On/off per kind: `secret`, `ip`, `mac`, `email`, `phone`, `url_credentials`, `jwt`, `api_key`, `private_key`, `card`, `iban`, `serial`, `gps`, `wifi_psk`, `person`, `address`, `custom`, `structured` |
| `extra_words` | `[]` | Always hidden, any case (5+ letters: also inside longer words): family names, your street, a company or project name |
| `extra_secret_keys` | `[]` | More key names whose values are secrets, e.g. `pairing_code` |
| `allow_words` | `[]` | Generic words the gatekeeper model must not flag (e.g. your own room naming scheme) |
| `structure` | on | Key-name based detection in YAML, JSON, INI ... |
| `entropy` / `entropy_min_length` | on / `20` | Long random-looking strings count as secrets |
| `protect_links` | on | A real value is not put back into a web address that nobody of the house mentioned. Fine are: addresses in your network, hosts that you or the system prompt named, and hosts that stood together with the value in one message, like in a configuration file. In a tool call the arguments are held back from the first private value to their end, to see all of them; there, a host name without `http://` counts too in a line with a network program (`curl`, `ssh`, `nslookup` ...), also when the value goes through a variable first. Not seen: a program or file that sends the value on later |
| `keep_local_private_keys` | on | A PEM private key anywhere keeps the request local |
| `keep_local_ha_secrets` | on | Home Assistant `secrets.yaml` and `.storage/auth*` contents keep the request local |

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/gatekeeper \
  -d '{"privacy":{"extra_words":["Smithson","Rosewood"],"extra_secret_keys":["pairing_code"]}}'
```

When unsure, the checks hide. Turning a kind off sends those values in the clear: only do it when you are sure.

---

## Trust levels

Every cloud account starts as *not trusted*. If a provider promised to keep nothing (zero data retention), its account can be set to *limited*
(Settings, *Models and trust*). An API key or a category that asks for *limited or better* is then served by such accounts only; a request for
which there is none is kept local. The privacy checks are the same at every level. More in [MODELS.md](MODELS.md#trust-levels).

---

## Budgets

Limits: `{scope, unit, period, limit}`.

| Field | Values |
|---|---|
| `scope` | `all`, or one cloud model name |
| `unit` | `usd` (money) or `tokens` |
| `period` | `day`, `week` (from Monday 00:00) or `month`, in the proxy's time zone (`TZ` in `.env`) |
| `limit` | a number above 0 |

Add several: e.g. $20 per month for all models, plus 2,000,000 tokens per day for an expensive model. A token isn't
one unit of cost (an expensive model costs many times a cheap one per token), so always keep a money limit.

**Reserve, then settle.** The real cost is known only after the reply, and several requests can run at once. So
before sending, the proxy holds the most the request could cost: the estimated prompt, tools included, at the dearest
input price plus `max_tokens` at the output price (when the client sets no `max_tokens`: Claude's default reply limit for
Claude models, 8,192 tokens for others), times the number of answers it asks for (`n`), and times 2.5 with
`service_tier: priority`. A request is refused when a
limit would pass 100% with that hold. After the reply the hold is replaced by the real cost, from the reported usage
(cached input and cache writes at their prices; OpenRouter's reported cost wins). A hold that is never settled stops
counting after 30 minutes. Set `max_tokens` in your app to keep holds realistic.

**When a reply breaks off,** the provider never says what it used, but it charges for it. That happens when a client hangs
up in the middle, when the line breaks, or when no answer comes in time. Then an estimate is booked, rather too high than
too low: the whole prompt, what was seen of the answer, and 150 tokens for every second before its first word, because the
model may have been thinking. Never more than `max_tokens`. A streamed reply is stopped at the provider within a second of
the client leaving; one that isn't streamed is let finish, so that its exact price is known. The provider's own page has
the exact numbers.

**Not counted:** what a provider charges besides tokens, like web searches (`web_search_options`), and the higher price of
sound. OpenRouter reports the full cost of finished replies, so there they are in.

| When | What happens |
|---|---|
| 80% of a limit used | One alert per limit per period (dashboard alerts: ntfy, Slack, Discord, webhook, macOS) |
| 100% used | One alert. Requests under that limit get `429` with code `budget_exceeded`, which limit, and when it resets; `Retry-After` is set |
| A model has no known price and a money limit applies | `429` with code `price_unknown`: add its price |
| A stream is already running | It finishes, even if it passes the limit by the cost of that one reply |

---

## Accounts and failover

Add several accounts per provider, or the same model at several providers (e.g. Claude at Anthropic and at
OpenRouter). The proxy switches only between accounts that offer **the same model**, never to a different model
(build a [cloud category](#9-optional-cloud-categories) for that).

**Choosing an account:** budget left, then healthy before ones that may be probed again, then the cheapest price
for this model at that provider, then your order (per model, or the default order), then the oldest. A conversation
stays on the account that last answered it while that account is healthy, so the provider's prompt cache keeps
working.

| Provider answer | Meaning | What the proxy does |
|---|---|---|
| 429 rate limit | Per-minute limit | Cool this account down for `Retry-After` (30 s if none, at most 1 h); try the next |
| 402, "insufficient quota", "credit balance" | Prepaid balance used up | Mark the account **empty**, alert; try the next. Tried again after 6 h (after every healthy one), or at once after **Reset** |
| 401 / 403 | Key wrong or revoked | **Disable** the account, alert; try the next. Stays off until you enter a new key or **Reset** |
| 5xx, 529, connection error | Provider trouble | Try the next. 3 failures in a row: skipped for 60 s, then probed again |
| 400 and other 4xx | The request itself is wrong | Returned to the app as `400 cloud_bad_request` (it would fail everywhere) |
| No account could serve it | | `503 no_cloud_account` with the last problem |

Switching happens only before anything reached the app. Once a reply streams, an error ends the stream with an error
event. Several keys of one organisation share one rate limit, so switching between them gains nothing; it helps
between separately funded accounts. Creating accounts only to get around limits can break the providers' terms.

---

## Models and prices

The model list and prices come with the proxy in `app/cloud_models.json`, taken from LiteLLM's public price list
(`_source` and `_updated` in the file; each model has a `price_source` link). Prices are USD per 1M tokens: `in`,
`out`, `cached_in` (cache read), `cache_write`, an optional separate `reasoning` price, and `above` for long-context
prices.

**Model ids and prices change. Check them against the providers' pricing pages** before you rely on budgets: wrong
prices mean wrong budgets. Changes made on the Settings page are saved in the data folder and survive updates.

```sh
# a price correction
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/models/price \
  -d '{"model":"deepseek-v4-pro","price":{"in":0.5,"out":2.0,"cached_in":0.05}}'
# a model the list doesn't have, offered by OpenRouter under its own id
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/models/price \
  -d '{"model":"my-model","price":{"in":1.0,"out":3.0},"providers":{"openrouter":"vendor/model-id"}}'
```

---

## The 7-day record

For every request sent to the cloud, the proxy keeps the **anonymised request as it was sent** (compressed), with the
client, model, provider, account, verdict, counts per kind of finding and cost, for 7 days. Only the admin can read
it (Settings page, **Activity and clients**, or `GET /api/cloud/log`, `?id=<n>` for one full request). Use it to check what really left.
For a request kept local, the entry gives a reason and no request body. Each image replaced by a description
counts as a change in Activity and in the reply header, for example `X-LocalLLM-Privacy: anonymised (image_description 1)`.

The request history (`requests.db`) also records provider, account, cost and verdict (`sent`, `anonymised`,
`kept_local`) per request, never values. Prompts of local traffic are never stored, unless you
switch that on in [Trial mode](#trial-mode).

---

## What left for the first time

The checks can miss a name they don't know. Settings, **Activity and clients**, lists every word that was in a request to a cloud model for the
first time in 7 days, newest first, with the client, the model and the request it was in. After a few days hardly any word is new, and the
list shows at a glance what to look at.

- **Likely names** are words that nobody wrote in small letters. **All words** has the others, also a name somebody wrote in small letters.
  **Field names** are those of data that programs sent, like `gateCode` in `{"gateCode": "..."}`.
- **Always hide** adds a word to the words that are always hidden, from the next request on. What has left has left. For a field name its value is
  hidden from then on.
- **I have looked at these** empties the list; the next new word begins it anew.
- The list is encrypted with the vault key. A word is deleted 7 days after it left last, with the last record that has it. At most 20,000 words.
- In [trial mode](#trial-mode) the same is done with what would have left, marked *trial, not sent*.
- Not in the list: numbers, text of more than 60 letters without a space, and what a picture shows.

---

## Ask first

The first requests of a new program can wait until you have seen them. Switch it on for one key (**Asks first**, Settings, **Activity and
clients**), or for every key that is newly allowed the cloud. It is off until you do.

- The next 3 requests of this program go through the privacy check as always and then wait. The page shows each one **as it would be sent**, with
  the words in it that never left before. The dashboard has a line that leads there, and an alert tells you, if you set those up
  (dashboard, **Log and alerts**); neither holds anything of the request. You get one alert per program, and the next
  one after you answered, or after 15 minutes.
- **Send it**, **Send, and don't ask again**, or **Answer locally**. Press one of the words to always hide it: the request is checked and shown again.
- Without an answer a local model takes the request after 5 minutes (1 to 60). Then the following requests of this program go to a local model at
  once for 15 minutes, so that it doesn't stand still while you are away. **Ask me again** ends that.
- A program that doesn't stream may give up before you answer: many wait for a minute or two only. Nothing is sent then.
- What waits is in the memory only.

---

## Trial mode

See what the privacy check does with your own requests, before anything leaves. Switch **Trial mode** on (Settings, **Overview**, or
`POST /api/cloud/trial` with `{"on": true}`). It needs the admin key and the vault key, but no cloud account.

- A request for a cloud model, from an API key with **Cloud allowed**, is answered by a local model at once (the one for requests that
  stay local). The reply header `X-LocalLLM-Note` says so. Afterwards the request goes through the whole check in the background.
- Settings, **Activity and clients**, shows the result: how many would have gone as they were, with something hidden, or not at all, and
  each request **as it would have been sent**. A name or a detail that you can still read there would have left your network.
- **Also check what clients with Cloud allowed ask of local models**: then no program has to be changed. It is more work for your local
  models. One request at a time is checked, and some are left out when there are many; the page says how many.
- Nothing is sent, charged or tried at a provider. Trial mode and cloud models are never on together: switching one on switches the other
  off. A request that is being checked at that moment is answered by a local model.

The records are kept for 7 days and at most 500 of them, encrypted with the vault key, with placeholders in place of what was hidden. The
values behind the placeholders are never written to the disk. **Delete these records** removes them at once. In trial mode cloud models
are not listed in `/v1/models`; ask for them by name.

---

## Preview and self-test

**Preview** (Settings, or `POST /api/cloud/preview`) runs the whole check on a text or a request and shows what would
be sent, with placeholders and the verdict. It never sends anything.

```sh
curl -s -H "X-Admin-Key: $K" -H 'Content-Type: application/json' $P/api/cloud/preview \
  -d '{"text":"Alice set the router at 192.168.1.1 to password hunter2"}'
```

`{"use_model": false}` checks with code only (fast). With a full request: `{"body": {"messages": [...]}}`.

**Self-test** (Settings, or `POST /api/cloud/selftest`) runs built-in fake samples (Home Assistant configuration,
`secrets.yaml`, a log, a script, a chat, an agent request) with planted secrets, addresses and names. It reports per
kind what was caught, partly caught and missed, and false positives, for code alone and with the gatekeeper model
(`{"use_model": true}`; takes as long as the model needs). On top stands the lasting test set of the project
(`app/privacykit/privacy_cases.json`): per kind how many cases the patterns miss, what is still missed with the model, and the missed
examples. These are the cases somebody thought of; your own texts can hold others. Run it after changing the gatekeeper model or the privacy
settings. Quality is measured, not assumed.

---

## Claude Code subscription (optional add-on)

Lets **chat** requests for Claude models use your own Claude Code subscription (`claude -p`) instead of an API key.

- **Personal use only.** The subscription is for you, not for serving other apps or people, and its limits are shared
  with your own Claude Code use. An always-on, automated integration looks more like API use. **Check Anthropic's
  current terms** before you turn it on. Apps with tools (coding agents) need an API key account anyway.
- **Chat only.** Requests with `tools`, tool messages, images or files are not sent this way: requests with tools skip
  this account; images and files are refused.
- **No tools at all.** Every run has all of Claude Code's tools, MCP servers, slash commands and settings turned off,
  in an empty temporary folder, with a minimal environment, so it can't read files or run commands on the proxy's
  machine (which would bypass the privacy checks). Nothing is saved.
- The request goes through the same privacy checks, budgets and record as every cloud request.

Setup:

1. Build the Docker image with the add-on (adds Node.js and the `claude` program):
   `docker compose build --build-arg WITH_CLAUDE_CODE=1`, then `docker compose up -d`. Direct install: install Claude
   Code so `claude` is on the service's `PATH`.
2. On a computer where you are signed in to Claude Code, run `claude setup-token` and copy the token.
3. Settings, **Status**: turn on the **Claude Code add-on** (`POST /api/cloud/gatekeeper {"claude_code":{"enabled":true}}`), then add an
   account with provider `claude_code` and the token as its key. **Test** checks that `claude` is installed.

Claude models then list this account next to any Anthropic API account.

---

## Admin API

All need the admin key (`X-Admin-Key: <key>` or the dashboard's sign-in cookie), reading too. Nothing about accounts
or budgets appears in `/api/state`. Bodies are JSON.

| Method and path | Body / query | Does |
|---|---|---|
| `GET /api/cloud/status` | | Ready or not, `problems`, encryption, Claude Code availability |
| `POST /api/cloud/enable` | `{enabled}` | Switch cloud models on or off |
| `GET /api/cloud/accounts` | | Accounts (key hints only), status, spend this month |
| `POST /api/cloud/accounts` | `{provider, label, api_key, base_url?}` | Add an account |
| `POST /api/cloud/accounts/update` | `{id, label?, enabled?, api_key?, reset?}` | Rename, switch off, new key, reset an empty/disabled account |
| `DELETE /api/cloud/accounts` | `{id}` or `?id=` | Remove an account |
| `POST /api/cloud/accounts/test` | `{id}` | Check the key (balance, or a 5-token request) |
| `GET /api/cloud/models` | | Models with prices and providers, account orders, cloud categories |
| `POST /api/cloud/models/enable` | `{model, enabled}` | Offer a model or not |
| `POST /api/cloud/models/price` | `{model, price: {in, out, cached_in, cache_write}, providers?}` | Correct a price, or add a model |
| `POST /api/cloud/models/order` | `{model, ids}` | Account order for a model (`"*"` = default order) |
| `POST /api/cloud/categories` | `{name, models, description}` | Add or change a cloud category |
| `DELETE /api/cloud/categories` | `{name}` | Remove a cloud category |
| `GET /api/cloud/budgets` | | Limits with use, reset time; spend per day/week/month |
| `POST /api/cloud/budgets` | `{scope, unit, period, limit}` | Add a limit |
| `DELETE /api/cloud/budgets` | `{id}` | Remove a limit |
| `GET /api/cloud/gatekeeper` | | Gatekeeper and privacy settings, kinds |
| `POST /api/cloud/gatekeeper` | `{gatekeeper?, privacy?, keep_local_category?, claude_code?}` | Change them (merged into the current settings) |
| `GET /api/cloud/trial` | | Trial mode: state, numbers and the last 50 records; `?id=<n>` for one with its request |
| `POST /api/cloud/trial` | `{on?, local?}` | Start or end trial mode; also check requests to local models |
| `DELETE /api/cloud/trial` | | Delete its records |
| `GET /api/cloud/firsts` | `?show=names\|words\|fields`, `all=1`, `find=`, `limit=100` | Words that left for the first time, newest first |
| `POST /api/cloud/firsts` | `{hide: <number>}` or `{seen: <number>}` | Always hide this one; mark the list as looked at up to this number |
| `GET /api/cloud/ask` | | Requests that wait for an approval, and the settings; `?id=<n>` for what would be sent |
| `POST /api/cloud/ask` | `{id, answer: send\|always\|local}`, `{id, hide: <word>}`, `{key, ask}`, `{key, again: true}`, `{new?, minutes?}` | Answer; hide a word in it; ask about a key or not; ask again; settings |
| `POST /api/cloud/preview` | `{text}` or `{body}`, `use_model?` | What would be sent |
| `POST /api/cloud/selftest` | `{use_model?}` | Run the self-test |
| `GET /api/cloud/log` | `?limit=50`, `?id=<n>` | The 7-day record |
| `POST /api/keys/create` | `{name, weight?, cloud}` | New API key, optionally cloud allowed |
| `POST /api/keys/update` | `{id, name?, weight?, cloud}` | Allow or forbid cloud models for a key |

Prometheus (`/metrics`, with the admin key or, once *Figures for Prometheus* is on, a key for figures): `llmproxy_cloud_ready`, `llmproxy_budget_used_ratio`, `llmproxy_cloud_account_healthy`.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `503 cloud_unavailable` | Something is missing. As admin, the error names it; or `GET /api/cloud/status`. |
| `PROXY_VAULT_KEY is not set` / `is too short` | Set a vault key of 16+ characters and restart. |
| `the Python package 'cryptography' is not installed` | Direct install: `python3 -m pip install --user cryptography` for the Python the service uses, then `./install.sh`. |
| `no admin key is set` | Set `PROXY_ADMIN_KEY` (Docker) or `admin_key` (direct) and restart. |
| `cannot decrypt (wrong PROXY_VAULT_KEY ...)` | The vault key changed. Put the original back. Without it: remove the accounts and add them again with their keys. |
| `403 cloud_not_allowed` | The app sends no key, an unapproved key, or a key without cloud allowed. Allow it ([step 8](#8-allow-api-keys-to-use-the-cloud)). |
| Everything is kept local, reason "the gatekeeper model didn't answer" | The gatekeeper model and its fallback don't reach an online machine, or answer too slowly. Check those categories on the dashboard; raise `privacy.call_timeout` / `privacy.deadline`; pick a smaller, faster model. |
| Everything with images is kept local | The vision model couldn't read the test picture or not all of the image (the reason in `X-LocalLLM-Note` says which), no vision model online, image checks off, images given as web links, or the gatekeeper model is off (images then always stay local). |
| A harmless word is always replaced | If the gatekeeper model flags it, add it to `allow_words`. Values under secret-looking key names (`password`, `token` ...) are always hidden by design. |
| A name went out | Add it to `extra_words`. Run the self-test with the model; consider a stronger gatekeeper model. |
| `429 budget_exceeded` | A limit is used up until the time in the message. Raise the limit, or wait. Holds are large when the app sets no `max_tokens`: set one. |
| `429 price_unknown` | A money limit applies but the model has no price. Add the price. |
| `503 no_cloud_account` | No enabled, healthy account offers this model. Check the accounts' status (empty, disabled, cooling down) and the model's providers. |
| `400 format_not_supported` | The address isn't one of the [three formats](#three-formats). |
| `400 invalid_request` that names `previous_response_id` | The program relies on answers stored at the provider. Switch that off in it (often called `store`), so that it sends the whole conversation. |
| `400 cloud_bad_request` | The provider refused the request itself (e.g. a parameter the model doesn't accept). The message has the provider's reason. |
| Account shows **empty** after a top-up | **Reset** it, or wait up to 6 h. |
| Account shows **disabled** | The key was refused. Enter a new key or **Reset**. |
| The app times out before a cloud reply starts | The privacy checks run before the reply starts; a slow gatekeeper model can take a minute on a long request. Raise the app's timeout, or use a faster gatekeeper model. Unchanged history is answered from the check cache on later turns. |
| A reply contains `__SECRET_1__`-style text | The model invented a placeholder the vault never issued, or changed one. It is left as is (`X-LocalLLM-Note` on non-streamed replies, an event on the dashboard for streams). |
| Claude Code account: "not installed" | Rebuild with `--build-arg WITH_CLAUDE_CODE=1`. |
| Claude Code: requests with tools fail with no account | Tools never use the subscription. Add an Anthropic or OpenRouter API key account. |
