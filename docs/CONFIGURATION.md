# Configuration and admin API

`config/config.json` (not in git; another file with `LLM_PROXY_CONFIG`; the old `config.json` next to
`proxy.py` is still read if `config/config.json` doesn't exist). Settings can also be given as `LLM_PROXY_<NAME>` environment
variables. `backends`, `routes`, `default_chain`, `aliases`, `categories`, `pricing`, `tags` and `alerts` in the file only seed
the first start: after that
the dashboard owns them (saved in `state.json` in the data folder). Beside it lie the version before (`state.json.1`) and one of at least
a day before (`state.json.2`). A damaged file is put aside, the version before is used, and the dashboard says so. With a vault key set,
the keys of the machines are encrypted in it.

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
| `admin_key` | made on first start | Needed to change settings; turns on API key approval. A new install without one writes a random key to `admin_key` in the data folder |
| `published_on` | (none) | In a container: the address on which the port is published. `docker-compose.yml` passes `PROXY_BIND`; only for the line "Other computers can't reach this proxy" |
| `open_admin` | `false` | `true`: a new install stays without an admin key, open to everyone who can reach it |
| `cors_origins` | `*` | Web pages on other sites that may call `/v1` from a browser. `*` = any; a list (`["https://chat.example.org"]`) = only those, which may then use the settings API too (with the admin key) |
| `max_body_mb` | `100` | Larger requests are refused (`413`) |
| `max_bodies_mb` | `400` | All requests over 64 KB that are in memory together; more get `503` with `Retry-After`. Callers without an approved key get half of it at most. Never less than two of the largest |
| `stats_seconds` | `5` | The figures of the dashboard are computed at most that often, those over a long time less often |
| `LLM_PROXY_MACOS_ALERTS` (only as a variable) | `1` | `0`: this proxy never shows a notification on the Mac it runs on, whatever the settings say. For trials and tests |
| `request_seconds` | `30` | A request has to arrive in that time, a long one has to keep coming |
| `idle_seconds` | `900` | A connection on which nothing is asked is closed after that |
| `max_connections` | `2000` | More at once get `503` |
| `unapproved_weight` / `unapproved_priority` | `0.5` / (off) | Unapproved or untagged callers: weight, and the most urgent priority they may get |
| `strip_tools_models` | `[]` | Models that get requests without `tools` |
| `cache_affinity_seconds` / `cache_conversations` / `cache_min_tokens` | `60` / `2` / `8000` | Prompt-cache-aware ordering ([how it works](ROUTING.md#keeping-agents-conversations-cached); `0` seconds = off) |
| `circuit_failures` / `circuit_cooldown` | `3` / `60` | Skip a machine after this many failures in a row, for this long |
| `health_timeout` / `health_misses` | `10` / `3` | A machine that connects but answers its health check slowly counts as offline only after this many slow answers in a row (busy machines stay online, and keep their prompt-cache memory) |
| `trusted_proxies` | this machine only | Reverse proxies whose `X-Forwarded-For` is believed |
| `queue_timeout_status` | `503` | Status of a "waited too long in line" answer (sent with `x-should-retry: false` and `Retry-After`) |
| `backends[].trust` | `trusted` | How far this machine is trusted with private data: `trusted`, `limited` or `untrusted` ([MODELS.md](MODELS.md)) |
| `categories.<name>.min_trust` | (none) | Lowest trust level for requests of this category: `limited` or `trusted` |
| `backends[].api_key` | (none) | Key the proxy sends to that machine (also settable on the dashboard) |
| `backends[].tls_fingerprint` | (none) | For a machine with an `https://` address and a certificate of its own: the certificate's SHA-256 fingerprint. The proxy then talks to the machine only while it shows this very certificate (also settable on the dashboard, see [below](#machines-with-an-https-address)) |
| `vault_key` | (none) | Same as `PROXY_VAULT_KEY`, for direct installs; needed for cloud models |

Data folder: macOS `~/Library/Application Support/LocalLLMProxy`, Linux `~/.local/share/localllmproxy`.
Logs: macOS `~/Library/Logs/LocalLLMProxy/proxy.log`, Linux `journalctl --user -u localllmproxy`.

## Machines with an https address

Everything to such a machine is encrypted: the check whether it is there, the requests, its key. Before the first of it goes out, the machine has
to prove who it is:

- **Its certificate is trusted by this computer** (from a public authority, for the name in the address, not expired): nothing to do.
- **It made its certificate itself**, or it is not valid for another reason: the machine is shown as *not used*, with the reason and the certificate's
  fingerprint. Compare it with the one on the machine (`openssl x509 -noout -fingerprint -sha256 -in <certificate file>`), then press
  *Trust this certificate*. From then on only this certificate counts. If the machine shows another one, it gets nothing until you compared again.
- **A certificate authority of your own**: in a container, mount its certificate and set `SSL_CERT_FILE` to a file with it and the public ones, or trust
  the machine's fingerprint, which is simpler.

An `http://` address is not encrypted: use it only in a network you trust.

## Backup and restore

Settings, tab *Export and import*, *Back up all settings*. One file with everything that was set up on the dashboard and in Settings: machines with
their keys, categories, API keys of your programs, limits, alerts, notes about models, cloud accounts with their keys, budgets, privacy settings, trust
levels and sharing. Everything but its first line is encrypted with the vault key, so it needs one (`PROXY_VAULT_KEY`).

**The vault key is not in the file. Keep it in another place,** like a password manager. Without it nobody can open the backup, not even you. Whoever has both
has all your keys.

Not in it: the admin key, the vault key, `.env` and `config.json`; statistics and logs ([a file of their own](SHARING.md#export-and-import)); what was hidden
from cloud models and the 7-day records, because they are promised to disappear.

**Restore** first shows what is in the file and what is here now. Then it replaces **all** settings, at once and without a restart. The settings from before stay as
a backup in the data folder (`before-restore-....llmproxy`, the last two), and can be restored the same way. If anything fails, the settings are put back.

- **A new computer:** install the proxy, sign in with its own admin key, restore. Has the new one another vault key? Enter the one of the backup once. From then
  on everything is encrypted with the new one. Your programs keep their API keys; only the address of the proxy is different for them.
- Were cloud models or sharing on when the backup was made, they are on afterwards. The page says so before.
- Machines that stand in the new computer's `config.json` are added again at its next start.
- A backup from a newer version is refused: update first.

From a shell:

```bash
curl -s -H "X-Admin-Key: YOUR_ADMIN_KEY" -o backup.llmproxy http://192.168.1.20:8333/api/backup
```

To restore: `POST /api/restore/check` with `{"file": "<the file in base64>", "vault_key": "<only if it is another one>"}` answers with what is in it and an `id`,
then `POST /api/restore/apply` with `{"id": "..."}`.

## Admin API (what the dashboard uses)

`GET /api/state`, `GET /api/stats?range=1h|6h|24h|7d|30d|all&group=tag|category|model|backend|priority`,
`GET /api/queue`, `GET /api/client?name=<client>&by=name|ip&range=24h|7d|30d` (everything about one client), `GET /api/client/monthly?name=<client>&month=YYYY-MM`, and JSON `POST`s:
`/api/machines` `{name, url}` (DELETE with `{id}` removes), `/api/machines/enable` `{id, enabled}`,
`/api/machines/start` `{id}` (a stopped LocalLLMServer loads its usual model; answers within seconds, `ready` says whether it is done),
`/api/routes` `{model, order: [ids]}`, `/api/default_chain` `{models: [...]}`,
`/api/models/enable` `{model, enabled}`, `/api/aliases` `{alias, model}`, `/api/check`,
`/api/machines/settings` `{id, concurrency, api_key, trust}`, `/api/machines/certificate` `{id, fingerprint}` (`""` = the usual check again), `/api/categories` `{name, models, priority, description, allow_switch, min_trust}`
(DELETE `{name}`), `/api/categories/trust` `{name, min_trust}`, `GET /api/models/facts` and `/api/models/facts` `{model, good_for, note, trust, price: {in, out}}`, `/api/tags` `{tag, priority, max_in_flight, max_per_hour}` (DELETE `{tag}`),
`/api/pricing` `{model, cloud}`, `/api/price_list` `{name, in, out}` (DELETE `{name}`), `/api/compare` `{names}`,
`/api/alerts` `{...}`, `/api/alerts/test`, `/api/queue/cancel` `{id}`, `/api/queue/next` `{id, on}`, `/api/keys/create` `{name, weight, cloud}`,
`/api/keys/update` `{id, name, weight, cloud, min_trust}`. Cloud settings: `/api/cloud/...` (see [docs/CLOUD.md](CLOUD.md)).
Sharing and history ([SHARING.md](SHARING.md)): `GET /api/share`, `GET /api/share/preview`, `/api/share/settings` `{enabled, prometheus}`,
`/api/share/keys` `{name, for: "figures"|"models"}` (DELETE `{id}`), `/api/share/names` `{id, name}`, `/api/share/mqtt` `{enabled, host, port, tls, user, password, prefix}`,
`GET /api/export?private=1|0`, `POST /api/import` (the file), `/api/import/apply` `{id}`; [backup](#backup-and-restore): `GET /api/backup`, `/api/restore/check` `{file, vault_key}`, `/api/restore/apply` `{id}`; with a key for figures: `GET /v1/stats`, `GET /v1/stats/stream`;
with a key for models: `GET /v1/models/info`.
`GET /metrics` (Prometheus), `GET /v1/queue` (a client's own requests and place in line), `GET /v1/models` and
`GET /v1/models/{id}` (context length, pictures, thinking levels).

**What is new since then.** Every answer below `/api/` that goes to the admin has a header `X-Rev`, a mark for all settings up to that moment. Another mark means that
something was changed. `GET /api/changes?since=<mark>` answers with the names of the parts that changed after it, like `{"parts": ["tags"]}`, as soon as there is one, or
with an empty list after 25 seconds (`wait=0`: at once). `"parts": null` means: read everything again, for example after a restart. At most 40 requests wait at the same time;
one more gets its answer at once, with `"full": true`, and asks again later. Visitors get neither the mark nor this address.

**Don't replace what somebody else has changed.** Send the mark you had when you read a setting as `X-Seen` with the request that replaces it. If that setting was changed in between, the answer is
`409` with `"changed_elsewhere": true`, and nothing is saved. Without the header it is saved, as before.
