# Updating LocalLLMProxy (runbook for a local AI agent)

You are an AI agent updating a **LocalLLMProxy** that already runs on this machine. The user has put a newer
version of the project in place: usually by unzipping an update package (`./package.sh` makes one) over the old
folder, or with `git pull`. Neither touches `.env`, `config/config.json` or the saved data.

Pick the part that fits:

- **[Part A - Docker](#part-a---docker)**: the proxy runs in the container `llm-proxy`.
- **[Part B - Direct install](#part-b---direct-install-macos--linux)**: macOS launchd service `com.localllm.proxy`
  or Linux systemd user service `localllmproxy`.

Before you start:

- **Upgrading from 3.x to 4.0?** Read [From 3.x to 4.0](#from-3x-to-40) first and tell the user what changes.
- **Running version 1.x or 2.x**, or `proxy.py` sits at the top of the project folder instead of inside `app/`? That is
  the pre-3.0 layout, which this runbook doesn't cover. Install 4.0 fresh in a new folder
  ([DOCKER_SETUP.md](DOCKER_SETUP.md) or `./install.sh`) and add the machines again; stop the old one afterwards.
- **No proxy installed yet?** Use [DOCKER_SETUP.md](DOCKER_SETUP.md) or the README's quick start instead.

Examples use port 8333 (Docker) and 8000 (direct). Use the user's real port.

---

## From 3.x to 4.0

Settings, approved keys and history carry over: the 4.0 database changes are applied automatically on the first
start (tested on a real 3.4 database). What existing installs should know:

| Change | What it means for you |
|---|---|
| **Clients' `Authorization` headers are no longer passed to the machines.** | A machine that requires a key (e.g. LocalLLMServer with `api_keys`) used to receive the client's key. Now it gets only the key set for it on the proxy (`backends[].api_key`). Such a machine shows offline (`HTTP 401`/`403`) after the update until its key is set (Step A10). |
| **`X-Forwarded-For` is believed only from `trusted_proxies`.** | Default: this machine only. A reverse proxy elsewhere must be listed (`PROXY_TRUSTED_PROXIES` in `.env`, or `trusted_proxies` in `config.json`), or its clients all show as the reverse proxy's address. |
| **Signed-out `/api/state` is reduced.** | Without the admin key it shows only routing health: name, version, models, categories, default chain, aliases, queue counts, and machines without URLs or errors. Scripts that read API keys, tags, alerts or machine URLs from it must send `X-Admin-Key`. |
| **Health checks tolerate slow answers.** | A machine that connects but answers its health check slowly (busy reading a long prompt) stays online until `health_misses` (3) slow answers in a row, each allowed `health_timeout` (10 s). A refused connection still counts at once. Busy machines no longer flap offline and lose their prompt-cache memory. |
| **A machine that answers "busy" gets fewer requests for 10 minutes.** | If a machine answers 409/429 while the proxy thought it had room, the proxy sends it at most what it was running at that moment, for 10 minutes. Retries of a busy machine back off (2, 4, 8 ... 30 s). |
| **Queue timeouts say "don't retry now".** | A request that waited `queue_max_wait` (30 min) or `background_max_wait` (6 h) in line gets `503 queue_timeout` with `x-should-retry: false` and `Retry-After: 600`, so SDKs don't put it straight back in line. Set `queue_timeout_status` (e.g. `422`) for clients that retry every 5xx anyway. |
| **New database columns.** | `requests` gets `backend_id`, `busy_retries`, `provider`, `account`, `cost_usd`, `verdict`, `findings`, `internal`; cloud tables (`cloud_log`, `cloud_spend`, `budget_alerts`) are created. Automatic; nothing to do. |
| **Cloud models are new and stay off.** | Nothing goes to a cloud provider until an admin key and `PROXY_VAULT_KEY` are set, cloud models are switched on in Settings, an account is added and an API key is allowed to use them. See [CLOUD.md](CLOUD.md). |
| **The Docker image has three packages now.** | `cryptography` (cloud features), poppler (PDF attachments), tzdata (budget periods). The build needs internet access to Debian's and PyPI's mirrors. |
| **New `.env` lines.** | `PROXY_VAULT_KEY` and `PROXY_TRUSTED_PROXIES` (Step A6). The new `docker-compose.yml` passes them to the container. |

### Keep the same Docker volume

All saved data lives in one Docker volume. Since 4.0 its name is set explicitly by `PROXY_DATA_VOLUME` in `.env`
(default `llmproxydocker_proxy-data`, the name 3.x normally used), so it no longer depends on the folder or the
Compose project name.

**On an existing install the volume name must match the one the running container uses**, or `docker compose up`
creates a new, empty volume and the proxy starts as if freshly installed (no machines, no keys, no history; the old
volume is still there, but it looks like data loss). Some 3.x installs used `llmproxy_proxy-data` instead. Step A3
reads the real name and puts it in `.env`; nothing needs renaming.

If Compose warns that the volume "already exists but was not created by Docker Compose", that's expected and harmless.
If your Compose version refuses instead, mark it external at the end of `docker-compose.yml`:

```yaml
volumes:
  proxy-data:
    external: true
    name: ${PROXY_DATA_VOLUME}
```

`external: true` also means `docker compose down -v` can't delete it.

---

# Part A - Docker

Run the commands from the project folder (the one with `docker-compose.yml`). Each step shows PowerShell (Windows)
and sh (macOS, Linux).

Rules for you, the agent:

1. One step at a time. Compare each output with **Expected**; if it differs, stop and use
   [Troubleshooting](#troubleshooting).
2. Don't edit files inside `app/`. Edit `.env`, `config/config.json` and `docker-compose.yml` only where a step says so.
3. Never run `docker volume rm`, `docker compose down -v` or `docker system prune --volumes`: they delete the saved
   settings, keys and history.
4. Stop and ask when a step says **ASK THE USER**. Never print a secret.
5. If anything fails after Step A9, do [Rollback](#rollback) and tell the user what happened.

What the update keeps: everything in the Docker volume (machines, routes, categories, tags, approved API keys, prices,
alerts, request history, and the encrypted cloud accounts, budgets and privacy vault), `.env` and `config/config.json`.

## A1 - Check Docker and the running proxy

```powershell
docker version --format "{{.Server.Version}}"
docker ps --filter name=llm-proxy --format "{{.Names}} {{.Status}} {{.Image}}"
(Invoke-RestMethod http://localhost:8333/api/state).version
```

```sh
docker version --format '{{.Server.Version}}'
docker ps --filter name=llm-proxy --format '{{.Names}} {{.Status}} {{.Image}}'
curl -s http://localhost:8333/api/state | python3 -c "import json,sys;print(json.load(sys.stdin)['version'])"
```

Expected: a Docker version; `llm-proxy Up ... localllmproxy:latest`; the running version (e.g. `3.4.0`). Write it
down as **OLD_VERSION**.

- Docker not running: ask the user to start it.
- No `llm-proxy` container: this isn't an update. Use [DOCKER_SETUP.md](DOCKER_SETUP.md).
- OLD_VERSION starts with `1.` or `2.`: stop, see "Before you start" above.

## A2 - Check the new files are in place

```powershell
Select-String -Path app\proxy.py -Pattern '^VERSION = ' | ForEach-Object { $_.Line }
Test-Path app\tests, config\config.json, .env
```

```sh
grep '^VERSION = ' app/proxy.py
ls -d app/tests config/config.json .env
```

Expected: the **new** version (e.g. `VERSION = "4.0.0"`); all three exist.

- Version equals OLD_VERSION: the new files aren't here. ASK THE USER where they put them.
- `config/config.json` or `.env` missing: they were overwritten or deleted while copying. ASK THE USER for the old ones
  (or take them from their last backup). Don't continue without them.

## A3 - Check the volume name

```powershell
docker inspect llm-proxy --format "{{range .Mounts}}{{.Name}} {{end}}"
docker compose config | Select-String -Pattern 'proxy-data|name:'
```

```sh
docker inspect llm-proxy --format '{{range .Mounts}}{{.Name}} {{end}}'
docker compose config | grep -E 'proxy-data|name:'
```

The first line is the volume the running container uses (e.g. `llmproxydocker_proxy-data` or `llmproxy_proxy-data`).
Put exactly that name in `.env`:

```
PROXY_DATA_VOLUME=<the name from the first line>
```

Run the `docker compose config` line again: the volume name it shows must now be the same. **If they still differ,
don't continue.** Show both names to the user.

## A4 - Back up

```powershell
$stamp = Get-Date -Format "yyyyMMdd-HHmm"
New-Item -ItemType Directory -Force backups | Out-Null
docker cp llm-proxy:/data "backups\data-$stamp"
Copy-Item config\config.json "backups\config-$stamp.json"
Copy-Item .env "backups\env-$stamp"
Get-ChildItem "backups\data-$stamp" | Select-Object Name
```

```sh
stamp=$(date +%Y%m%d-%H%M)
mkdir -p backups
docker cp llm-proxy:/data "backups/data-$stamp"
cp config/config.json "backups/config-$stamp.json"
cp .env "backups/env-$stamp"
ls "backups/data-$stamp"
```

Expected: the listing shows `state.json` and `requests.db` (maybe `requests.db-wal`, `requests.db-shm`). On a 4.x
install with cloud features also `vault.salt`, and possibly `vault.db`, `cloud_accounts.json`, `budgets.json`.

Tell the user the backup folder name, and that `backups/env-<stamp>` holds their keys: keep it private. The encrypted
files are only readable with the `PROXY_VAULT_KEY` from that same `.env`.

If the user changed `docker-compose.yml` before (another port mapping, extra volumes, a reverse-proxy network), ASK THE
USER for those changes now: the update package brings a new `docker-compose.yml` and they must be made again.

## A5 - Keep the current image for rollback

```powershell
docker tag localllmproxy:latest localllmproxy:previous
docker images localllmproxy --format "{{.Tag}} {{.ID}}"
```

```sh
docker tag localllmproxy:latest localllmproxy:previous
docker images localllmproxy --format '{{.Tag}} {{.ID}}'
```

Expected: two tags, `latest` and `previous`, with the same ID.

## A6 - New settings in `.env`

Compare `.env` with `.env.example` and add every line `.env` is missing, with the example's comment. Leave existing
values alone. For 4.0:

| Line | What to do |
|---|---|
| `PROXY_ADMIN_KEY=` | If empty or missing: ASK THE USER whether to set one now (strongly recommended; required for cloud models). If yes, make one as in [DOCKER_SETUP.md](DOCKER_SETUP.md) Step 4. Remind the user that apps then show up on the dashboard's *API keys* card and need approving for normal priority. |
| `PROXY_VAULT_KEY=` | Leave empty unless the user wants cloud models now. If yes: [DOCKER_SETUP.md](DOCKER_SETUP.md) Step 5, and tell them to **keep a copy** of the key outside this machine. If it already has a value, never change it. |
| `PROXY_TRUSTED_PROXIES=` | ASK THE USER whether a reverse proxy sits in front. No: leave it empty. Yes: its address or network. See [DOCKER_SETUP.md](DOCKER_SETUP.md) Step 6. |

Check what you added, without printing values:

```powershell
Get-Content .env | Select-String -Pattern '^[A-Z_]+=' | ForEach-Object { ($_.Line -split '=', 2)[0] }
```

```sh
grep -o '^[A-Z_]*=' .env
```

Expected: `PROXY_PORT`, `PROXY_NAME`, `TZ`, `PROXY_ADMIN_KEY`, `PROXY_VAULT_KEY`, `PROXY_TRUSTED_PROXIES`.

## A7 - New settings in `config/config.json` (optional)

Machines, routes, categories, tags, prices and alerts in `config/config.json` only seed the first start; the
dashboard owns them now, so there is nothing to copy for those. New tuning keys work with their defaults when absent.
Add them only if the user wants other values:

| Since | Key | Default |
|---|---|---|
| 4.0 | `health_timeout` / `health_misses` | `10` / `3` |
| 4.0 | `queue_timeout_status` | `503` |
| 4.0 | `trusted_proxies` | this machine only (Docker installs use `PROXY_TRUSTED_PROXIES` instead) |
| 3.4 | `cache_affinity_seconds` / `cache_conversations` / `cache_min_tokens` | `60` / `2` / `8000` |
| 3.2 | `unapproved_weight` / `unapproved_priority` / `strip_tools_models` | `0.5` / (off) / `[]` |

Don't put `admin_key` or `vault_key` in `config/config.json` on a Docker install: they belong in `.env`. If you
edited the file, validate it:

```powershell
Get-Content config\config.json -Raw | ConvertFrom-Json | Out-Null; if ($?) { "config.json is valid" }
```

```sh
python3 -m json.tool config/config.json > /dev/null && echo "config.json is valid"
```

## A8 - Build the new image and run its tests

```powershell
docker compose build
docker run --rm localllmproxy:latest python -m unittest discover -s /app/tests
```

```sh
docker compose build
docker run --rm localllmproxy:latest python -m unittest discover -s /app/tests
```

Expected: the build ends with the image built (the running container isn't touched yet); the tests end with
`Ran NNN tests` and `OK` (about 2 minutes). On `FAILED`, run them once more (a slow machine can time out once). If
they fail again, stop: the old proxy is still running unchanged. Report the failing test names to the user and
don't continue.

## A9 - Replace the running container

Check nothing important is running (a long request would be cut off):

```powershell
(Invoke-RestMethod http://localhost:8333/api/queue).counts
```

```sh
curl -s http://localhost:8333/api/queue | python3 -c "import json,sys;print(json.load(sys.stdin)['counts'])"
```

If `running` or `waiting` is above 0, ASK THE USER whether to wait or go ahead now. Then:

```powershell
docker compose up -d
```

```sh
docker compose up -d
```

Expected: `Container llm-proxy  Recreated` / `Started`.

## A10 - Verify

Wait 20 seconds. With an admin key the full view needs it:

```powershell
$k = ((Get-Content .env) -match '^PROXY_ADMIN_KEY=')[0].Split('=', 2)[1]
docker ps --filter name=llm-proxy --format "{{.Status}}"
$s = Invoke-RestMethod http://localhost:8333/api/state -Headers @{ 'X-Admin-Key' = $k }
$s.version
$s.machines | Select-Object id, name, online, concurrency, error
$s.categories.PSObject.Properties.Name
docker logs --tail 20 llm-proxy
```

```sh
k=$(sed -n 's/^PROXY_ADMIN_KEY=//p' .env)
docker ps --filter name=llm-proxy --format '{{.Status}}'
curl -s -H "X-Admin-Key: $k" http://localhost:8333/api/state | python3 -c "
import json,sys; s=json.load(sys.stdin); print(s['version'])
for m in s['machines']: print(m['id'], m['name'], 'online' if m['online'] else 'OFFLINE', m['concurrency'], m.get('error') or '')
print('categories:', ', '.join(s['categories']))"
docker logs --tail 20 llm-proxy
```

Expected: status `Up ... (healthy)` (or `health: starting` in the first 30 s); the **new** version; the same machines
and categories as before the update, online for the ones that are switched on; no `Traceback` in the log.

**A machine that was online before is now offline with `HTTP 401` or `403`:** it requires a key, which it used to get
from the clients (see [From 3.x to 4.0](#from-3x-to-40)). ASK THE USER for that machine's key and set it. Pass the
machine's current `concurrency` from the list above (0 = automatic), or it is reset to automatic:

```powershell
$mk = Read-Host -AsSecureString "Key for this machine"
$plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($mk))
$body = @{ id = '<machine id>'; concurrency = 0; api_key = $plain } | ConvertTo-Json
Invoke-RestMethod http://localhost:8333/api/machines/settings -Method Post -ContentType 'application/json' -Headers @{ 'X-Admin-Key' = $k } -Body $body
```

```sh
printf 'Key for this machine: '; read -rs mk; echo
curl -s -H "X-Admin-Key: $k" -H 'Content-Type: application/json' http://localhost:8333/api/machines/settings \
  -d "{\"id\":\"<machine id>\",\"concurrency\":0,\"api_key\":\"$mk\"}"
```

Then send one small request through the proxy:

```powershell
$body = '{"model":"default","max_tokens":50,"messages":[{"role":"user","content":"Reply with: ok"}]}'
Invoke-WebRequest http://localhost:8333/v1/chat/completions -Method Post -ContentType 'application/json' `
  -Headers @{ 'X-Client' = 'update-check' } -Body $body | Select-Object StatusCode, @{n='Machine';e={$_.Headers['X-LocalLLM-Machine']}}
```

```sh
curl -s -o /dev/null -w '%{http_code}\n' -D - -H 'Content-Type: application/json' -H 'X-Client: update-check' \
  http://localhost:8333/v1/chat/completions \
  -d '{"model":"default","max_tokens":50,"messages":[{"role":"user","content":"Reply with: ok"}]}' | grep -i '^x-localllm-machine\|^200'
```

Expected: status `200` and a machine name. `503 no_machine_available` means no model machine is reachable: a network
problem (check the machines are on), not an update problem.

## A11 - Tell the user

Report: OLD_VERSION → new version, the backup folder from A4, the machine list, the categories, and the dashboard URL
(`http://localhost:8333/dashboard`). For a 3.x → 4.0 update also mention:

- what changed for them (the table in [From 3.x to 4.0](#from-3x-to-40), in a few lines);
- machines that needed a key and got one in A10;
- cloud models are available but off; [CLOUD.md](CLOUD.md) explains how to turn them on;
- if they set a vault key: keep a copy of it outside this machine.

You may delete the rollback image after a few days of normal use: `docker rmi localllmproxy:previous`.

---

## Rollback

If the new version misbehaves:

```powershell
docker tag localllmproxy:previous localllmproxy:latest
docker compose up -d --no-build --force-recreate
(Invoke-RestMethod http://localhost:8333/api/state).version
```

```sh
docker tag localllmproxy:previous localllmproxy:latest
docker compose up -d --no-build --force-recreate
curl -s http://localhost:8333/api/state | python3 -c "import json,sys;print(json.load(sys.stdin)['version'])"
```

Expected: OLD_VERSION. The older version reads the saved data (it ignores the new database columns and tables).

From 4.0 back to 3.x: 3.x doesn't know the cloud settings in `state.json` and drops them the next time it saves.
The cloud accounts, budgets and vault (their own files) stay untouched. Before moving to 4.0 again, restore the data
backup from A4 so the cloud settings come back.

Restoring the data backup (only if the saved settings are damaged, or as above):

```powershell
docker compose stop
docker cp "backups\data-<stamp>\." llm-proxy:/data
docker compose start
```

```sh
docker compose stop
docker cp "backups/data-<stamp>/." llm-proxy:/data
docker compose start
```

Then put back the previous `app/` folder and `docker-compose.yml` (ASK THE USER where the old copy is, or
`git checkout <old tag>`), so the next `docker compose build` doesn't bring the new version back.

## Troubleshooting

| Symptom | What to do |
|---|---|
| `docker compose build` fails downloading `python:3.12-slim`, at `apt-get` or at `pip install` | No internet, a firewall, or a Docker Hub rate limit. Retry later; the old container keeps running. Behind a corporate proxy, Docker needs its proxy settings (Docker Desktop: Settings, Resources, Proxies). |
| After the update the dashboard is empty (no machines, no keys, no history) | The new container uses a different volume. Don't change anything else. `docker volume ls` lists the old one (e.g. `llmproxydocker_proxy-data`). `docker compose down` (without `-v`), set `PROXY_DATA_VOLUME` in `.env` to the old volume's name (Step A3), `docker compose up -d`. |
| `container name "/llm-proxy" is already in use` | A container from another Compose project has the name. **Don't just remove it and start again**: the new one may get a new, empty volume. Do Step A3 first (set `PROXY_DATA_VOLUME`), then `docker rm -f llm-proxy` and `docker compose up -d`. |
| Container restarts in a loop (`Restarting (1)`) | `docker logs llm-proxy` shows the error. A JSON error in `config/config.json`: fix it, then `docker compose up -d`. Otherwise do Rollback. |
| Machine offline with `HTTP 401` / `403` after the update | It requires a key. Set it as in A10. |
| Requests come from the wrong IP on the dashboard | A reverse proxy in front isn't in `PROXY_TRUSTED_PROXIES`. Add its address and `docker compose up -d`. |
| A script reading `/api/state` lost fields | Signed-out `/api/state` is reduced in 4.0. Send `X-Admin-Key: <admin key>`. |
| Clients give up after a queue timeout and don't retry | Intended (`x-should-retry: false`, `Retry-After: 600`). Raise `queue_max_wait` / `background_max_wait` if requests should wait longer. |
| Cloud features say `cannot decrypt (wrong PROXY_VAULT_KEY ...)` | `.env` has another vault key than the one the data was saved with. Put the original back (from `backups/env-<stamp>`). Without it, the saved cloud keys must be entered again. |
| `Invoke-RestMethod` / `curl` can't connect after A9 | Wait 30 s and retry; check `docker ps`. Compare `PROXY_PORT` in `.env` with the port you use. |
| Dashboard looks old | Hard-refresh the browser (Ctrl+F5, or Cmd+Shift+R). |

---

# Part B - Direct install (macOS / Linux)

The proxy runs as a service from the project folder (`app/proxy.py`). Settings are in `config/config.json`; saved
data is in the data folder (macOS `~/Library/Application Support/LocalLLMProxy`, Linux
`~/.local/share/localllmproxy`), which the update doesn't touch. Run the commands from the project folder (the one
with `install.sh`). The same rules as in Part A apply.

1. **Check the version.**

   ```sh
   PORT=$(python3 -c "import json;print(json.load(open('config/config.json')).get('listen_port',8000))")
   curl -s localhost:$PORT/api/state | python3 -c "import json,sys;print(json.load(sys.stdin)['version'])"
   grep '^VERSION = ' app/proxy.py
   ```

   Expected: the running version (OLD_VERSION) and the new one. If `app/proxy.py` doesn't exist or OLD_VERSION is
   1.x/2.x, see "Before you start".

2. **Back up** the data folder and the config:

   ```sh
   stamp=$(date +%Y%m%d-%H%M)
   cp -R ~/Library/Application\ Support/LocalLLMProxy ~/LocalLLMProxy-data-$stamp     # Linux: ~/.local/share/localllmproxy
   cp config/config.json ~/LocalLLMProxy-config-$stamp.json
   ```

3. **New settings** (optional): as A7. On a direct install the admin key is `admin_key` and the vault key `vault_key`
   in `config/config.json` (or the environment variables `LLM_PROXY_ADMIN_KEY`, `PROXY_VAULT_KEY`). If there is no
   `admin_key`, ASK THE USER whether to set one (`openssl rand -base64 24`). Validate:
   `python3 -m json.tool config/config.json > /dev/null && echo ok`.

4. **Optional packages for 4.0** (`install.sh` says what is missing):
   - cloud models need `cryptography`: `python3 -m pip install --user cryptography` (for the same `python3` the
     service uses; `install.sh` prefers `/usr/bin/python3` when it exists);
   - PDF attachments need poppler: `brew install poppler` (macOS) or `sudo apt install poppler-utils` (Debian/Ubuntu).

5. **Check nothing important is running:**
   `curl -s localhost:$PORT/api/queue | python3 -c "import json,sys;print(json.load(sys.stdin)['counts'])"`.
   If `running` or `waiting` is above 0, ASK THE USER whether to wait or go ahead.

6. **Install:** `./install.sh`. It runs the tests first (about 2 minutes) and doesn't touch the running service if
   they fail. Expected: ends with `LocalLLMProxy is running` and the URLs.

7. **Verify:** the version from step 1 now shows the new one; `curl -s -H "X-Admin-Key: <key>" localhost:$PORT/api/state`
   lists the machines as before. A machine offline with `HTTP 401`/`403`: set its key as in A10. Logs: macOS
   `~/Library/Logs/LocalLLMProxy/proxy.log`, Linux `journalctl --user -u localllmproxy`.

8. **Rollback:** put the previous files back (ASK THE USER where the old copy is, or `git checkout <old tag>`) and run
   `./install.sh` again. From 4.0 back to 3.x, see [Rollback](#rollback) about the cloud settings.
