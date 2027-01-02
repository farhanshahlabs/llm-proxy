# Docker setup (runbook for a local AI agent)

You are an AI agent helping a user run **LocalLLMProxy** in Docker on their own machine (the **Docker host**). Follow
the steps **in order**. Run every command from the project folder (the one with `docker-compose.yml`).

Each step shows two variants:

- **PowerShell**: Windows with Docker Desktop.
- **sh**: macOS (Docker Desktop, OrbStack, Colima) or Linux (Docker Engine), in bash or zsh.

Rules for you, the agent:

1. One step at a time. After each command, compare the output with **Expected**. If it differs, go to
   [Troubleshooting](#troubleshooting) before you continue.
2. Don't edit anything inside `app/`. Create or edit only `.env` and `config/config.json`.
3. Stop and ask when a step says **ASK THE USER**. Never invent IP addresses, URLs or keys.
4. Never print a secret (admin key, vault key, machine key, API key) in your answers. Say where it is stored instead.
5. Never run `docker volume rm`, `docker compose down -v` or `docker system prune --volumes` unless the user asks for
   exactly that. They delete the proxy's saved settings, keys and request history.

---

## What this is

LocalLLMProxy is one OpenAI-compatible endpoint (`http://<docker-host>:8333/v1`) in front of the machines that run
local models: LocalLLMServer, Ollama, LM Studio, vLLM, llama.cpp and other OpenAI-compatible servers. If a machine is
offline or busy, the proxy sends the request to the next machine that has the model. It also serves a chat page
(`/`), a dashboard (`/dashboard`) and a settings page for the optional cloud models (`/settings`).

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: Python 3.12, plus `cryptography` (cloud features), poppler (PDF attachments), tzdata |
| `docker-compose.yml` | Runs the container `llm-proxy` on host port 8333 (container port 8000); restarts it automatically |
| `.env.example` | Template for `.env`: port, name, time zone, admin key, vault key, trusted proxies |
| `config/config.example.json` | Template for `config/config.json`: model machines, routes, categories |
| `app/` | The proxy's code. Don't change it. |
| `install.sh`, `uninstall.sh`, `package.sh` | For a direct install on macOS/Linux, or for building update packages. Not used here. |

Inside the container:

- `config/config.json` is mounted read-only at `/config/config.json`. It seeds machines and routing on the **first
  start only**; after that the dashboard owns them.
- Everything the proxy saves lives in the Docker volume `llmproxydocker_proxy-data` (called `proxy-data` in
  `docker-compose.yml`), mounted at `/data`: dashboard settings, approved API keys, request history, and, if cloud
  models are used, the encrypted cloud keys, budgets and privacy vault.
- The Compose project is named `llmproxydocker` (`name:` at the top of `docker-compose.yml`). That name is part of
  the volume name. **Don't change it**, or the next start uses a new, empty volume.

---

## Step 1 - Check that Docker works

```powershell
docker version
docker compose version
```

```sh
docker version
docker compose version
```

Expected: both print versions, and `docker version` has a **Server** section.

- `error during connect`, `Cannot connect to the Docker daemon` or `docker_engine ... cannot find the file`: Docker
  isn't running. Ask the user to start Docker Desktop (or `sudo systemctl start docker` on Linux), wait until it is
  ready, and repeat this step.
- `docker compose` unknown: Compose v2 is missing. Ask the user to update Docker (Docker Desktop includes it; on
  Linux install the `docker-compose-plugin` package).

## Step 2 - Check the project folder

```powershell
Get-ChildItem -Force | Select-Object Name
```

```sh
ls -A
```

Expected: the list contains `Dockerfile`, `docker-compose.yml`, `.env.example`, `config` and `app`. If not, ASK THE
USER where the project folder is and `cd` there.

Then check that no proxy is installed here yet:

```powershell
docker ps -a --filter name=llm-proxy --format "{{.Names}} {{.Status}}"
docker volume ls --filter name=proxy-data --format "{{.Name}}"
```

```sh
docker ps -a --filter name=llm-proxy --format '{{.Names}} {{.Status}}'
docker volume ls --filter name=proxy-data --format '{{.Name}}'
```

Expected: both print nothing. If a container `llm-proxy` or a volume `llmproxydocker_proxy-data` exists, this is an
existing install: stop and use [UPDATING.md](UPDATING.md) instead.

## Step 3 - Create `.env`

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
Get-Content .env | Select-String -Pattern '^[A-Z_]+=' | ForEach-Object { ($_.Line -split '=', 2)[0] }
```

```sh
[ -f .env ] || cp .env.example .env
grep -o '^[A-Z_]*=' .env
```

Expected: `PROXY_PORT=`, `PROXY_BIND=`, `PROXY_NAME=`, `TZ=`, `PROXY_ADMIN_KEY=`, `PROXY_VAULT_KEY=`, `PROXY_TRUSTED_PROXIES=`,
`PROXY_MEMORY=`, `PROXY_CPUS=`, `PROXY_DATA_VOLUME=` (only the names are printed, not the values).

ASK THE USER (all optional, defaults are fine):

| Setting | Default | Ask |
|---|---|---|
| `PROXY_PORT` | `8333` | Another port on the Docker host? |
| `PROXY_BIND` | `127.0.0.1` | Should other computers or phones in the network use it? Then `0.0.0.0` |
| `PROXY_NAME` | `LLM Proxy` | A name for the dashboard? |
| `TZ` | `UTC` | Their time zone, e.g. `Europe/Berlin` (used for timestamps and cloud budget periods) |
| `PROXY_CPUS` | `2` | Don't ask: if Docker has only one processor (`docker info --format '{{.NCPU}}'`), set it to `1`, or the container doesn't start |

Edit `.env` with their answers.

## Step 4 - Set the admin key (strongly recommended)

A new install makes its own admin key on the first start (`docker exec llm-proxy cat /data/admin_key`). Setting one in `.env`
keeps it together with your other settings, and the later steps of this guide read it from there. With a key, the dashboard stays readable, changes need the key, and apps need an API key the user approved for normal
priority.

```powershell
$b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
$k = [Convert]::ToBase64String($b)
(Get-Content .env) -replace '^PROXY_ADMIN_KEY=.*', "PROXY_ADMIN_KEY=$k" | Set-Content .env
(Select-String -Path .env -Pattern '^PROXY_ADMIN_KEY=.+').Count
```

```sh
k=$(openssl rand -base64 24)
sed -i.bak "s|^PROXY_ADMIN_KEY=.*|PROXY_ADMIN_KEY=$k|" .env && rm -f .env.bak
grep -c '^PROXY_ADMIN_KEY=.\+' .env
```

Expected: `1`. If `.env` has no `PROXY_ADMIN_KEY` line at all, add one and repeat. Tell the user: the admin key is
in `.env` (line `PROXY_ADMIN_KEY`); they sign in with it at the top of the dashboard. Don't print it.

## Step 5 - Vault key (only for cloud models)

ASK THE USER: "Do you want to use paid cloud models (Claude, GPT, DeepSeek, OpenRouter) through the proxy?" They can
also do this later. Explain that cloud models stay off until they are switched on in Settings, and that every cloud
request first goes through a local privacy check ([CLOUD.md](CLOUD.md)).

- **No:** leave `PROXY_VAULT_KEY` empty and skip to Step 6.
- **Yes:** create a vault key. It encrypts the saved cloud API keys and the privacy vault.

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
$v = [Convert]::ToBase64String($b)
(Get-Content .env) -replace '^PROXY_VAULT_KEY=.*', "PROXY_VAULT_KEY=$v" | Set-Content .env
(Select-String -Path .env -Pattern '^PROXY_VAULT_KEY=.{16,}').Count
```

```sh
v=$(openssl rand -base64 32)
sed -i.bak "s|^PROXY_VAULT_KEY=.*|PROXY_VAULT_KEY=$v|" .env && rm -f .env.bak
grep -c '^PROXY_VAULT_KEY=.\{16,\}' .env
```

Expected: `1`. Tell the user, clearly:

- The vault key is in `.env` (line `PROXY_VAULT_KEY`), **not** in the Docker volume.
- **Keep a copy somewhere safe** (a password manager). Without this exact key the saved cloud keys and the vault
  can't be read; a backup of the volume alone is not enough.
- Never change it on a running install: the saved cloud keys would stop working and have to be entered again.

## Step 6 - Trusted proxies

The proxy names callers without an API key by their IP address. It believes an `X-Forwarded-For` header only from
addresses listed in `PROXY_TRUSTED_PROXIES`. The default (empty) trusts only the container itself, so nobody can
claim another IP. (With Docker Desktop every connection arrives from Docker's gateway address; that is why the
gateway is deliberately not trusted.)

ASK THE USER: "Is there a reverse proxy (nginx, Caddy, Traefik) in front of the proxy?"

- **No** (the usual case): leave `PROXY_TRUSTED_PROXIES=` empty.
- **Yes:** set it to that reverse proxy's address as the container sees it, e.g. `PROXY_TRUSTED_PROXIES=172.18.0.5/32`
  or a network such as `172.18.0.0/16` (comma-separated for several).

Note: behind Docker Desktop the real client IP is never visible, with or without this setting. Apps are told apart
by their API keys or tags (Step 12).

## Step 7 - Collect the model machines

ASK THE USER for every machine that serves models. For each one you need:

| Field | Example | Notes |
|---|---|---|
| `id` | `studio` | short, lowercase, no spaces |
| `name` | `Mac Studio` | shown on the dashboard |
| `url` | `http://192.168.1.20:8080` | LocalLLMServer `8080`, Ollama `11434`, LM Studio `1234`, vLLM `8000` |
| key (only if needed) | | only if that server requires an API key (e.g. LocalLLMServer with `api_keys`) |

Rules for the URL:

- **Prefer IP addresses to `.local` names.** mDNS names like `http://studio.local:8080` often don't resolve inside a
  container (especially Docker Desktop on Windows). Find a Mac's IP with `ipconfig getifaddr en0`, a Linux machine's
  with `hostname -I`, a Windows PC's with `ipconfig`. Suggest a fixed IP (DHCP reservation in the router).
- A model server **on the Docker host itself** is `http://host.docker.internal:<port>`, never `localhost` (inside the
  container, `localhost` is the container). `docker-compose.yml` already maps `host.docker.internal` on Linux too.
- The model server must listen on all interfaces, not only on `127.0.0.1`: LocalLLMServer `"listen_host": "0.0.0.0"`;
  Ollama environment variable `OLLAMA_HOST=0.0.0.0`; LM Studio "Serve on Local Network".

Also ASK THE USER (optional): which models should be the defaults (in order), and short aliases. If they don't know,
leave `routes`, `default_chain`, `aliases` and `categories` out: the proxy finds the models by itself, and everything
can be set on the dashboard later.

## Step 8 - Create `config/config.json`

```powershell
if (-not (Test-Path config\config.json)) { Copy-Item config\config.example.json config\config.json }
```

```sh
[ -f config/config.json ] || cp config/config.example.json config/config.json
```

The file lists two machines with `.local` URLs and model names as an example. **Replace them** with the
user's answers from Step 7. A minimal file:

```json
{
  "backends": [
    {"id": "studio", "name": "Mac Studio", "url": "http://192.168.1.20:8080"},
    {"id": "gpu-box", "name": "GPU box", "url": "http://192.168.1.30:11434"},
    {"id": "host", "name": "This computer", "url": "http://host.docker.internal:1234"}
  ],
  "default_chain": [],
  "routes": {},
  "aliases": {}
}
```

| Key | Meaning |
|---|---|
| `backends` | The model machines: `id`, `name`, `url`, and `api_key` only for a server that requires one |
| `routes` | Per model name: machine ids in order (primary first). Every id must exist in `backends` |
| `default_chain` | Models used when a request has no `"model"` (or `"model": "default"`), first one first |
| `aliases` | Short names for models |
| `categories` | Named model lists with a priority (`chat`, `fast`, `best`, `background` ...); see [ROUTING.md](ROUTING.md) |

Model names in `routes`, `default_chain` and `categories` must match exactly what the machines report (e.g.
`mlx-community/Qwen3.8-27B-4bit`, `llama3.1:8b`). If unsure, leave them out now. Remove the example's `routes`,
`categories` and `pricing` entries that name models the user doesn't have, or the categories will point at nothing.

Don't put `listen_host`, `listen_port`, `data_dir` or `admin_key` in this file: Docker and `.env` set them.

Check that the file is valid JSON:

```powershell
Get-Content config\config.json -Raw | ConvertFrom-Json | Out-Null; if ($?) { "config.json is valid" }
```

```sh
python3 -m json.tool config/config.json > /dev/null && echo "config.json is valid"
```

(No Python on the host? `docker run --rm -v "$PWD/config:/c:ro" python:3.12-slim python -m json.tool /c/config.json`.)

Expected: `config.json is valid`. Otherwise fix the JSON (missing or extra comma, missing quote) and repeat.

## Step 9 - Build and run the tests

```powershell
docker compose build
docker run --rm localllmproxy:4.11.1 python -m unittest discover -s /app/tests
```

```sh
docker compose build
docker run --rm localllmproxy:4.11.1 python -m unittest discover -s /app/tests
```

(Use `docker run`, not `docker compose run`: the tests must not get the keys from `.env`.)

Expected: the build ends with the image `localllmproxy:4.11.1` built; the tests end with `Ran NNN tests` and `OK`
(10 to 20 minutes). On `FAILED`, run the tests once more (a slow machine can time out once). If they fail again, stop
and show the failing test names to the user.

## Step 10 - Start the container

```powershell
docker compose up -d
```

```sh
docker compose up -d
```

Expected: ends with `Container llm-proxy  Started`.

## Step 11 - Verify

```powershell
docker compose ps
docker compose logs --tail 20 llm-proxy
```

```sh
docker compose ps
docker compose logs --tail 20 llm-proxy
```

Expected: `llm-proxy` is `Up` (after about 30 s `(healthy)`); the log contains
`LocalLLMProxy listening on http://0.0.0.0:8000  (data: /data)` and no `Traceback`.

Wait 20 seconds, then list the machines (replace 8333 if `PROXY_PORT` was changed). With an admin key the full view
needs it:

```powershell
$k = ((Get-Content .env) -match '^PROXY_ADMIN_KEY=')[0].Split('=', 2)[1]
$s = Invoke-RestMethod http://localhost:8333/api/state -Headers @{ 'X-Admin-Key' = $k }
$s.version; $s.machines | Select-Object name, url, online, error
```

```sh
k=$(sed -n 's/^PROXY_ADMIN_KEY=//p' .env)
curl -s -H "X-Admin-Key: $k" http://localhost:8333/api/state | python3 -c "
import json,sys; s=json.load(sys.stdin); print(s['version'])
for m in s['machines']: print(m['name'], m['url'], 'online' if m['online'] else 'OFFLINE', m.get('error') or '')"
```

Expected: version `4.0.0` or later; the machines, with `online` true for the ones that are switched on. A machine that
stays offline: see Troubleshooting. (`/health` answers 503 while **no** machine is online; that's normal and doesn't
mean the proxy is broken.)

**Machines that require a key.** If a server requires an API key (it shows offline with `HTTP 401` or `403` in
`error`), set its key. Clients' own keys are never passed on to machines. Use the machine's `id` from the list above;
`concurrency` 0 means automatic:

```powershell
$mk = Read-Host -AsSecureString "Key for this machine"   # the user types it; it isn't shown
$plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($mk))
$body = @{ id = 'studio'; concurrency = 0; api_key = $plain } | ConvertTo-Json
Invoke-RestMethod http://localhost:8333/api/machines/settings -Method Post -ContentType 'application/json' -Headers @{ 'X-Admin-Key' = $k } -Body $body
```

```sh
printf 'Key for this machine: '; read -rs mk; echo
curl -s -H "X-Admin-Key: $k" -H 'Content-Type: application/json' http://localhost:8333/api/machines/settings \
  -d "{\"id\":\"studio\",\"concurrency\":0,\"api_key\":\"$mk\"}"
```

Expected: `{"ok": true}`, and the machine shows online after the next check (10 s).

Finally, one chat request:

```powershell
$body = '{"messages":[{"role":"user","content":"Say hi in five words"}],"max_tokens":50}'
$r = Invoke-WebRequest http://localhost:8333/v1/chat/completions -Method Post -ContentType 'application/json' -Body $body -Headers @{ 'X-Client' = 'setup-check' }
$r.Headers['X-LocalLLM-Machine']; ($r.Content | ConvertFrom-Json).choices[0].message.content
```

```sh
curl -s -D - -o /tmp/reply.json -H 'Content-Type: application/json' -H 'X-Client: setup-check' \
  http://localhost:8333/v1/chat/completions \
  -d '{"messages":[{"role":"user","content":"Say hi in five words"}],"max_tokens":50}' | grep -i '^x-localllm-machine'
python3 -c "import json;print(json.load(open('/tmp/reply.json'))['choices'][0]['message']['content'])"
```

Expected: the name of the machine that answered, then a short reply. `503 no_machine_available` or `404
model_not_found` means no online machine has a default model: see Troubleshooting.

## Step 12 - Hand over to the user

Tell the user (with their port and the Docker host's address):

| What | Where |
|---|---|
| Dashboard | `http://localhost:8333/dashboard` (sign in at the top with the admin key from `.env`) |
| Chat page | `http://localhost:8333/` |
| API for apps on this computer | `http://localhost:8333/v1` |
| API for other devices | `http://<docker-host-ip>:8333/v1`, only with `PROXY_BIND=0.0.0.0` in `.env` (find the IP: Windows `ipconfig`, macOS `ipconfig getifaddr en0`, Linux `hostname -I`) |
| Settings (cloud models, budgets, privacy) | `http://localhost:8333/settings` (admin only) |

And:

- **Give each app its own API key.** On the dashboard, *API keys* card, **Create key** (shown once), then put it in the
  app's API key field. Apps without an approved key are still served, but at low priority. Keys an app already sends
  show up under "Waiting for approval".
- **Cloud models** (if Step 5 was done): follow [CLOUD.md](CLOUD.md). They stay off until switched on in Settings.
- **Alerts** from a container need a webhook (dashboard, *Alerts*: an ntfy topic URL, Slack or Discord webhook).
  macOS notifications don't work from a container.
- **Start after reboot:** the container restarts with Docker (`restart: unless-stopped`). Docker Desktop must be set
  to start when the user signs in (Settings, General). On Linux: `sudo systemctl enable docker`.
- **Security:** there is no TLS. Keep the port on a trusted network or a VPN (e.g. Tailscale or WireGuard), or put a
  reverse proxy with TLS in front. Never forward the port to the internet.

---

## Everyday commands

| Task | Command |
|---|---|
| Status | `docker compose ps` |
| Live logs | `docker compose logs -f llm-proxy` (Ctrl+C to stop watching) |
| Stop / start / restart | `docker compose stop` / `docker compose start` / `docker compose restart` |
| Apply changes to `.env` | `docker compose up -d` |
| Update to a new version | [UPDATING.md](UPDATING.md) |
| Remove the container (keeps settings, keys and history) | `docker compose down` |
| Back up all settings and keys into one encrypted file | Settings, *Export and import* ([CONFIGURATION.md](CONFIGURATION.md#backup-and-restore)). Keep `PROXY_VAULT_KEY` in another place |
| Back up everything the proxy saved | `docker cp llm-proxy:/data ./backups/data-<date>` (plus a copy of `.env`) |
| Delete everything, settings and history included (ONLY if the user asks) | `docker compose down -v` |

## Changing settings later

- **Dashboard** (`/dashboard`): add, remove or pause machines; machine order per model (◀ ▶); default chain;
  aliases; categories; API keys; client tags; alerts. Changes apply at once and survive restarts.
- **Settings** (`/settings`): cloud accounts, models, budgets, privacy gatekeeper. See [CLOUD.md](CLOUD.md).
- **API** (JSON POST with `X-Admin-Key`), e.g. add a machine:

  ```sh
  curl -s -H "X-Admin-Key: $k" -H 'Content-Type: application/json' http://localhost:8333/api/machines \
    -d '{"name":"GPU box","url":"http://192.168.1.30:11434"}'
  ```

- **`.env`** (port, name, time zone, keys): edit it, then `docker compose up -d`.
- **`config/config.json`** is read again on every start, but machines and routing in it only seed the first start.
  Starting over from it means deleting the volume (`docker compose down -v`), which also deletes history, approved
  keys and cloud settings: ONLY if the user agrees, after a backup.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `docker` not found | Docker isn't installed or not on PATH. Ask the user to install Docker Desktop (Windows, macOS) or Docker Engine (Linux), then open a new terminal. |
| `error during connect` / `Cannot connect to the Docker daemon` | Docker isn't running. Start Docker Desktop (or `sudo systemctl start docker`) and wait until it's ready. |
| `permission denied ... docker.sock` (Linux) | The user isn't in the `docker` group. Ask them to run `sudo usermod -aG docker $USER` and log in again, or use `sudo`. |
| `Bind for 0.0.0.0:8333 failed: port is already allocated` | Another program uses the port. Set another `PROXY_PORT` in `.env` (e.g. 8334), run `docker compose up -d`, and use that port everywhere. |
| `container name "/llm-proxy" is already in use` | An `llm-proxy` container already exists, perhaps from an earlier install. **Don't remove it yet**: it may hold the settings. Check its volume: `docker inspect llm-proxy --format "{{range .Mounts}}{{.Name}} {{end}}"`. If it is `llmproxydocker_proxy-data`, this is an existing install: use [UPDATING.md](UPDATING.md). Remove the old container (`docker rm -f llm-proxy`) only after the user confirms it has nothing worth keeping. |
| Machine stays offline, URL uses `.local` | Replace the name with the IP: on the dashboard remove the machine and add it again with the IP address. |
| Machine stays offline, URL uses an IP | Test from inside the container: `docker compose exec llm-proxy python -c "import urllib.request;print(urllib.request.urlopen('http://IP:PORT/v1/models',timeout=5).read()[:200])"`. Timeout: the server listens only on 127.0.0.1, the machine is asleep, or its firewall blocks the port (macOS: System Settings, Network, Firewall). Also check both are on the same network. |
| Machine offline with `HTTP 401` / `403` | The server requires a key: set it as in Step 11 ("Machines that require a key"). |
| Machine offline with `slow health check` | It answers, but slowly (busy reading a long prompt). It stays online for `health_misses` (3) slow answers in a row. If this is constant, raise `health_timeout` in `config/config.json` and restart. |
| A model server on the Docker host is offline | Its URL must be `http://host.docker.internal:<port>`, and it must listen on all interfaces (Ollama: `OLLAMA_HOST=0.0.0.0`, then restart Ollama). |
| Other devices can't reach the port | `PROXY_BIND=0.0.0.0` missing in `.env` (then `docker compose up -d`), or the host firewall. Windows (Administrator PowerShell, LAN and Tailscale only; adjust the first range to the user's LAN): `New-NetFirewallRule -DisplayName "LLM Proxy 8333" -Direction Inbound -Protocol TCP -LocalPort 8333 -Action Allow -Profile Any -RemoteAddress 192.168.1.0/24,100.64.0.0/10`. Linux with ufw: `sudo ufw allow from 192.168.1.0/24 to any port 8333 proto tcp`. macOS: allow incoming connections for Docker when asked. |
| Nothing answers on 8333 but the container is Up | Another program may own the port (8333 is also Bitcoin's default). Windows: `Get-NetTCPConnection -LocalPort 8333 -State Listen`; macOS/Linux: `lsof -iTCP:8333 -sTCP:LISTEN`. Change `PROXY_PORT` if needed. |
| `503 no_machine_available` / `404 model_not_found` | No online machine has the requested or default model. Check the dashboard: are the machines online, and do the names in `default_chain` / `routes` / `categories` match exactly what they report? |
| Changes in `config/config.json` have no effect | Expected: machines and routing in it only seed the first start. Use the dashboard. |
| `range of CPUs is from 0.01 to 1.00` | Docker has one processor here. Set `PROXY_CPUS=1` in `.env`, then `docker compose up -d`. |
| Container keeps restarting | `docker compose logs --tail 50 llm-proxy` and show the output to the user. `WARNING: could not read /config/config.json` means invalid JSON: redo the check in Step 8. |
| Cloud features say "PROXY_VAULT_KEY is not set" or "too short" | Set a vault key of 16+ characters in `.env` (Step 5), then `docker compose up -d`. |
| Dashboard shows "no admin key" | An install from before 4.1 without a key. Do Step 4, then `docker compose up -d`. |
| Signing in fails, or the admin key is lost | The key in `.env` counts. If `PROXY_ADMIN_KEY` is empty there: `docker exec llm-proxy cat /data/admin_key`. |

## Security note

- Keep the admin key private. Whoever has it can change routing, approve keys and see who uses the proxy.
- There is no TLS. Use a trusted network, a VPN, or a reverse proxy with TLS. Never expose the port to the internet.
- `.env` holds the admin key and the vault key. Keep it private, and keep a copy of the vault key outside the Docker
  host.
