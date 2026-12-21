# Contributing

Thanks for helping. This page explains how the code is laid out, the rules it follows, and how to test a change
without touching real model machines or paying a cloud provider.

## Layout

```
app/                 the proxy (runs the same installed directly and in Docker)
  proxy.py           HTTP server, machine health checks, routing and failover, settings (state.json), admin API,
                     pages, /metrics
  scheduler.py       priority queue: slots per machine, background work on idle machines, aging, preemption,
                     prompt-cache affinity, place-in-line estimates
  store.py           SQLite request log, events and statistics (requests.db); adds new columns on start
  alerts.py          macOS notifications and webhooks (ntfy, Slack, Discord, JSON)
  reasoning.py       maps a request's reasoning level onto what a model accepts (shared with LocalLLMServer:
                     keep both copies the same)
  pdfparts.py        PDF attachments -> text + page images (poppler command-line tools)
  dashboard.html     the dashboard (/dashboard)
  chat.html          the chat page (/)
  settings.html      the Settings page for cloud models (/settings)
  cloud/privacy (only used when cloud models are switched on):
  cloudroute.py      the cloud request flow and the /api/cloud/... admin API
  cloud.py           HTTPS calls to OpenAI, DeepSeek, OpenRouter, Anthropic; error classification; usage
  anthropic_api.py   OpenAI chat format <-> Anthropic Messages API, both ways, incl. streaming
  claude_code.py     optional add-on: `claude -p` with all tools off
  accounts.py        cloud accounts, encrypted keys, health, which account to try
  budget.py          spending limits: reserve, settle, alerts, periods
  cloud_models.json  cloud models, provider ids and prices
  sanitize.py        privacy checks by code: patterns, key names, anonymising, final check
  gatekeeper.py      privacy checks by a local model: chunks, cache, stricter-only merge, fail closed
  images.py          image metadata stripping and the local vision model's review
  vault.py           placeholder <-> real value per conversation, encrypted, 7-day expiry
  restore.py         puts real values back into replies, also across stream chunks and in tool-call JSON
  secretbox.py       AES-256-GCM with PROXY_VAULT_KEY (the only module that imports `cryptography`)
  selftest.py        the privacy self-test; selftest_samples/ holds its FAKE samples
  tests/             unittest suites, plus fake_machine.py and fake_provider.py
config/              config.example.json (config.json is yours and not in git)
tools/loadtest.py    load test: the real proxy, many fake machines, many clients
docs/                DOCKER_SETUP.md, UPDATING.md, CLOUD.md
```

Each module starts with a docstring that says what it does and why. Read it before changing the module.

## Rules

- **Standard library only.** The proxy must run on a plain Python 3.9+ with nothing to install. The one exception is
  `cryptography`, and only for the cloud features: it is imported in `secretbox.py` alone, and without it the cloud
  stays off while everything else works. poppler is an optional command-line tool (PDF attachments), not a Python
  package. Don't add other dependencies.
- **Python 3.9+.** Direct installs use the system Python (macOS ships 3.9). Don't use `match`, `X | Y` type unions at
  runtime, or other newer syntax. The Docker image uses 3.12.
- **Routing must never break.** Statistics, alerts and the cloud part are wrapped so that their failures can't stop
  local requests. Every client gets an answer, also on errors.
- **Privacy fails closed.** In the cloud path, anything unexpected (a check that can't run, an unknown format, an
  error) keeps the request local. Never send on doubt. Never copy client headers or unknown body fields to a provider.
- **Secrets stay secret.** API keys, machine keys and vault contents never go into `state.json` in the clear,
  `/api/state`, logs, events or error messages. Client keys are stored as hashes only.
- **Compatible data.** `state.json` and `requests.db` from older versions must keep working: add columns and keys,
  don't rename or drop them.
- **Thread-safe.** The server runs one thread per request. Shared state goes behind a lock; prefer modules without
  shared mutable state.

## Running the tests

```bash
cd app && python3 -m unittest discover -s tests -v
```

The end-to-end tests start the real proxy as a subprocess against fake machines (`tests/fake_machine.py`) and fake
cloud providers (`tests/fake_provider.py`), on 127.0.0.1 with temporary data folders. Nothing leaves your machine and
your real settings aren't touched. The whole suite takes about 2 minutes.

The cloud tests need `cryptography`; without it they are skipped (look for `skipped=` in the summary). To run them
without touching your system Python, use a virtual environment:

```bash
python3 -m venv .venv && .venv/bin/pip install cryptography
cd app && ../.venv/bin/python -m unittest discover -s tests -v
```

The PDF tests need poppler (`brew install poppler`, or `apt install poppler-utils`).

One file or one test:

```bash
cd app && python3 -m unittest tests.test_sanitize -v
cd app && python3 -m unittest tests.test_core4.TestSecurity.test_client_keys_are_never_forwarded_and_machines_get_their_own
```

In Docker (everything included):

```bash
docker compose build
docker run --rm localllmproxy:latest python -m unittest discover -s /app/tests
```

`./install.sh` runs the whole suite before it installs, and refuses to install if it fails.

## Load test

```bash
python3 tools/loadtest.py                                   # 30 machines, 300 clients, 20 s
python3 tools/loadtest.py --machines 50 --clients 500 --seconds 30 --work 0.5 --slots 2
```

It starts the real proxy in front of in-process fake machines and reports throughput, latency percentiles, the
proxy's own overhead, errors and its CPU time. Run it before and after a change to the scheduler or the request path,
and put both numbers in the pull request.

On macOS the listen queue is capped at 128 connections, so very many new connections at once are reset by the OS
before the proxy sees them. For big tests: `sudo sysctl kern.ipc.somaxconn=4096`.

## Trying the proxy without real machines

Run a fake machine and a proxy with its own config and data folder (so your installed proxy and its settings stay
untouched):

```bash
mkdir -p /tmp/llmp
cat > /tmp/llmp/config.json <<'EOF'
{
  "admin_key": "dev-admin-key",
  "backends": [{"id": "fake1", "name": "Fake 1", "url": "http://127.0.0.1:9001"}],
  "default_chain": ["org/model-a"]
}
EOF
python3 app/tests/fake_machine.py --port 9001 --name fake1 --models org/model-a,org/model-vl --loaded org/model-a &
LLM_PROXY_CONFIG=/tmp/llmp/config.json LLM_PROXY_DATA_DIR=/tmp/llmp/data LLM_PROXY_LISTEN_PORT=8099 \
  PROXY_VAULT_KEY=dev-vault-key-0123456789 python3 app/proxy.py
```

Then open `http://localhost:8099/dashboard` (sign in with `dev-admin-key`) and `http://localhost:8099/`. The fake
answers `<name>:<model>`; models ending in `-vl` count as able to read images. `POST /_mode` on the fake switches its
behaviour (busy, broken, slow ...; see the top of `fake_machine.py`). Add more fakes on other ports to try failover.

For the cloud path, run the fake provider and add an account whose `base_url` points at it (plain `http` is allowed
only for 127.0.0.1 / localhost):

```bash
python3 app/tests/fake_provider.py --port 9100 &
curl -s -H 'X-Admin-Key: dev-admin-key' -H 'Content-Type: application/json' localhost:8099/api/cloud/accounts \
  -d '{"provider":"openai","label":"fake","api_key":"sk-fake-0000000000000000","base_url":"http://127.0.0.1:9100/v1"}'
```

Keywords in the last user message make the fake fail on purpose (`FAIL_429`, `FAIL_QUOTA`, `MIDSTREAM_ERROR` ...;
see the top of `fake_provider.py`). The Settings page's **Preview** and **Self-test** never send anything.

## Code style

- Follow the code around you: plain functions and small classes, no frameworks, lines up to about 120 characters.
- Docstrings and comments say **why**, in plain sentences: the decision, the trap it avoids, the case it handles.
  Not what the next line obviously does.
- Names say what things are (`fit_candidates`, `conversation_of`), not how they are built.
- User-facing messages (errors, notes, dashboard text) are short, plain sentences that say what to do.
- Every behaviour change gets a test, preferably an end-to-end one with the fakes. Bugs get a test that fails first.
- Update the README (and `docs/` when relevant) in the same change, and add a line to `CHANGELOG.md`.
- Never commit `config/config.json`, `.env`, data folders, or real keys, IP addresses or names (also not in tests or
  samples: use documentation ranges like `192.0.2.x` and made-up names).

## Pull requests

- One topic per pull request, with a short description of the problem and the change.
- Say how you tested it: the test suite (and the Docker run for changes to the Dockerfile), the load test for
  scheduler changes, and the self-test numbers for changes to the privacy checks.
- By contributing you agree that your contribution is licensed under the [GPL-3.0](LICENSE), like the rest of the
  project.
