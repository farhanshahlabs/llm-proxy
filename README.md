# LocalLLMProxy

One OpenAI-compatible address in front of all your local model servers, with optional paid cloud models behind a
privacy filter that runs on your own machines.

Point every app at one URL. The proxy picks a machine that has the model and is free, keeps chat fast while agents and
batch jobs run, and moves on to the next machine when one is asleep or busy.

![Dashboard with example machines and clients](docs/images/dashboard.png)

```
apps & agents ──► LocalLLMProxy ──┬──► your machines: Ollama, LM Studio, vLLM, llama.cpp, MLX ...
                                  └──► optional: OpenAI, Anthropic, DeepSeek, OpenRouter
                                       (only after the privacy gatekeeper)
```

- **Failover and routing.** Ask for a model or a category (`chat`, `fast`, `best`, `background`). Images go only to
  models that can see, long prompts only to machines whose context fits, and agents return to the machine that still has
  their conversation cached.
- **Priorities.** Chat goes first, background jobs wait for an idle machine, and everyone can see their place in line.
- **Made for sharing at home or in a team.** API keys you approve, limits per client, usage statistics, alerts,
  Prometheus metrics.
- **Cloud models with a privacy gatekeeper (off by default).** Secrets and personal data are replaced by placeholders
  before a request leaves your network and put back in the reply. If anything is in doubt, a local model answers instead.
- **Trust levels.** Your own machines are trusted, cloud services are not, and one that keeps nothing is in between. An API key or a
  category can ask for a lowest level, and its requests never go below it.
- **The right model for a task.** Note what each model is good for; other programs read it at one address, with price, waiting time and speed.
- **Figures for other programs.** Home Assistant, Grafana and your own programs show use, speed and cost, without anything private.
  The history can be exported to a file and imported again.
- **Small.** Python standard library, plus one package (`cryptography`) for the cloud features. No telemetry.

## Quick start: how to run it

**Docker** (Windows, macOS, Linux):

```bash
git clone https://github.com/farhanshahlabs/llm-proxy LocalLLMProxy
cd LocalLLMProxy
docker compose up -d --build
docker exec llm-proxy cat /data/admin_key
```

Only programs on this computer can reach it at first. For the other computers and phones in your network, copy
`.env.example` to `.env`, set `PROXY_BIND=0.0.0.0` there and run `docker compose up -d` again.

The last command shows the admin key the proxy made for you. Open <http://localhost:8333/dashboard>, sign in with it and
add your machines:

| Model server | Address to add |
|---|---|
| Ollama | `http://<machine>:11434` |
| LM Studio | `http://<machine>:1234` |
| vLLM | `http://<machine>:8000` |
| llama.cpp server | `http://<machine>:8080` |

`<machine>` is its IP address, or `host.docker.internal` for a server on the Docker host itself. The server must accept
connections from the network, not only from its own machine (Ollama: `OLLAMA_HOST=0.0.0.0`).

**Without Docker** (macOS or Linux, Python 3.9+): run `./install.sh`. It runs the tests, installs a background service
on port 8000 and tells you where the admin key is.

**Use it.** Create an API key per app on the dashboard, then:

```bash
curl http://localhost:8333/v1/chat/completions -H "Authorization: Bearer <api key>" \
  -H "Content-Type: application/json" \
  -d '{"model": "chat", "messages": [{"role": "user", "content": "Hello"}]}'
```

Any OpenAI client works: base URL `http://<proxy>:8333/v1`, and as the model a category, a model id or an alias.

| Page | What it is for |
|---|---|
| `/` | Chat |
| `/dashboard` | What runs right now, machines, routing, clients, API keys, statistics. Press a client to see everything about it |
| `/settings` | Cloud accounts, budgets, trust levels, notes about models, privacy, sharing |
| `/metrics`, `/v1/stats`, `/v1/models/info` | For Prometheus and other programs: figures, and facts about the models |

## How to test it

```bash
python3 -m pip install "cryptography==51.0.1"                 # the cloud tests need it; poppler for the PDF tests
cd app && python3 -W ignore -m unittest discover -s tests     # everything, about 12 minutes
```

The tests start the real proxy on free ports against stand-in machines and cloud providers. They need no model, account
or internet, and don't touch an installed proxy. The pages are measured in Chrome or Chromium if it is there, without a window and with an empty
profile; `LLMPROXY_TEST_BROWSER` names another program, and `none` leaves these tests out.

## Documentation

| | |
|---|---|
| [Routing, priorities and clients](docs/ROUTING.md) | How a machine is chosen, categories, API keys, limits, alerts, scaling |
| [Configuration and admin API](docs/CONFIGURATION.md) | Every setting and endpoint |
| [The privacy check for your own programs](app/privacykit/README.md) | Using it without the proxy |
| [Cloud models and privacy](docs/CLOUD.md) | Setting up cloud models, and what the gatekeeper can and can't protect |
| [Which model for which task](docs/MODELS.md) | Trust levels, notes about models, and the address where other programs read them |
| [Sharing figures, export and import](docs/SHARING.md) | Home Assistant, Grafana, your own programs; saving and bringing back the history |
| [Docker setup, step by step](docs/DOCKER_SETUP.md) | Written so that an AI agent can do it for you |
| [Updating](docs/UPDATING.md) | From an earlier version, with backup and rollback. By hand with Docker from before 4.2: step A5b, or other computers lose the connection |
| [Changelog](CHANGELOG.md) | What changed |

## Privacy gatekeeper

![Privacy settings with example words](docs/images/privacy.png)

Before a request goes to a cloud model, fixed patterns look for passwords, keys, addresses and numbers, and a local model
looks for names and other personal details. You can paste your own text on the *Test privacy* tab to see exactly what
would be sent.

**No filter like this is perfect.** A local model can miss an unusual name, and a distinctive story can identify you
without any name in it. Add your own names and street to "Always hide these words", and keep things that must never
leave your network on local models. [What it protects, and what it doesn't](docs/CLOUD.md#what-it-protects-and-what-it-doesnt)
lists the limits.

## Security

- **Changing settings needs the admin key.** Signed-out visitors see which models are up and how busy the proxy is, and no names of clients or computers.
- **Unapproved callers are still served**, at low priority. Don't put the port on the internet.
- **There is no TLS.** Use a trusted network or a VPN, or a reverse proxy with TLS in front.
- **Other web sites can't change settings** through your browser. By default they can use `/v1`, so that browser-based
  chat apps work; limit that with [`cors_origins`](docs/CONFIGURATION.md).
- **In Docker it has limits:** 2 GB of memory and 2 processors. It needs under 200 MB nearly always; a request of 100 MB takes about 700 MB for a
  moment, and large requests together may fill 400 MB. Change it with `PROXY_MEMORY` and `PROXY_CPUS` in `.env`.
- **Clients' API keys are never passed on** to machines or providers. Cloud keys are stored encrypted.

Please report security problems privately: see [SECURITY.md](SECURITY.md).

## Status

| Part | How far it has been tested |
|---|---|
| Local routing | In daily use with MLX model servers on Macs, with the proxy in Docker |
| Ollama, LM Studio, vLLM, llama.cpp | Through the standard `/v1` API, against a stand-in server. Reports are welcome |
| Cloud models | Only against stand-in providers so far, not yet a real one. Set a budget before you try it |

The proxy learns more (what is loaded, how busy a machine is, its context size) from servers that offer `/admin/info`, like
[LocalLLMServer](https://github.com/farhanshahlabs/mac-llm-server), a model server for Macs with Apple chips that the guides often mention. You don't need it. With others it uses `/v1/models` and what it learns from their answers.

## Contributing

Bug reports, test results with other model servers and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[GPL-3.0](LICENSE): use it, change it, share it. Changed versions you distribute stay open source under the same license.

## Screenshots

![dashboard](screenshots/01-dashboard.png)

![settings privacy](screenshots/03-settings-privacy.png)

![dashboard phone](screenshots/06-dashboard-phone.png)
