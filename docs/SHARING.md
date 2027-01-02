# Sharing the figures, and keeping the history

Home Assistant, Grafana, Prometheus and your own programs can show how much the proxy is used and how fast it is. And the
whole history can be saved to a file and brought back.

- [What is shared, and what never](#what-is-shared-and-what-never)
- [Home Assistant](#home-assistant), by MQTT (the sensors appear by themselves) or by asking the proxy
- [Prometheus and Grafana](#prometheus-and-grafana)
- [Your own programs](#your-own-programs): one address, or a live stream
- [Export and import](#export-and-import)

In the examples the proxy is `http://192.168.1.20:8333` and the key `llmstats_YOUR_KEY`. If other computers can't reach the
proxy, see `PROXY_BIND` in [DOCKER_SETUP.md](DOCKER_SETUP.md).

## Monthly report for one program

As an admin, open a client on the dashboard, expand **Monthly report**, pick a month and press **Show report**.
The report covers the UTC calendar month using retained records only (normally 90 days of history).
Older months may be incomplete. Requests exclude internal checks. Token counts cover successful replies.
Recorded cloud costs include interrupted replies. Hidden counts group replacements by type, including
pictures replaced by descriptions. Kept local counts requests the gatekeeper stopped from going to the cloud.

The same totals are available to admins at `GET /api/client/monthly?name=example&month=2026-01`.
Use the URL-encoded client name, or add `&by=ip` to group by address. The response omits request text,
individual records and client identifiers.

## What is shared, and what never

Nothing, until you switch it on: Settings, tab *Sharing*. The same tab shows exactly what each receiver gets, before and after.

**Shared:** the number of requests and errors, tokens read, written and taken from the cache, waiting time, time to the first word,
reading and writing speed, and the cost of cloud models. As sums for today, 7 and 30 days, by hour and by day, for each model and each
machine, and how many requests wait and run right now.

**Never shared:** requests and answers, who asked, addresses, error messages, events, API keys.

**Names.** A machine is called *Machine 1*, *Machine 2* ... until you choose a name for sharing. That name, and the name of
each model, passes the same patterns as a request to a cloud model. A model whose name holds something private, such as a folder with your
user name, is shared as *Model 1*. The patterns can't know every name of a person: look at the preview.

**Keys.** Each program gets a key of its own on the same tab. It reads the figures and opens nothing else: no models, no settings. A second sort of
key (`llmmodels_...`) reads only what is known about the models: price, speed, trust and your notes, see [MODELS.md](MODELS.md). It
is shown once and stored only as a fingerprint. The connection isn't encrypted (the proxy has no TLS), so use it in your own
network or behind a proxy with TLS.

## Home Assistant

### By MQTT: the sensors appear by themselves

You need an MQTT broker, such as Home Assistant's add-on *Mosquitto broker*, and the MQTT integration in Home Assistant.

1. In Home Assistant, make a user for the proxy (Settings, People, Users), or a login in the broker's own settings.
2. In the proxy: Settings, *Sharing*. Switch sharing on, enter the broker's address (a number like `192.168.1.10`), user and password, and press
   *Connect*. The password is stored encrypted, which needs `PROXY_VAULT_KEY` in `.env` (16 characters or more, for example from
   `openssl rand -base64 32`).
3. In Home Assistant there is a new device *LLM Proxy* under Settings, Devices, MQTT.

It has sensors for tokens, requests, errors and cost of today, what waits and runs now, waiting time and speed, and for each machine
if it is online, its tokens and its speed; for each model its tokens and speed. They have the right units and classes, so Home Assistant
keeps their long-term statistics. "Today" ends at midnight in the proxy's time zone (`TZ` in `.env`).

When the proxy stops, the sensors become *unavailable*. *Switch off and remove the sensors* removes them from Home Assistant; if the broker isn't
there at that moment, as soon as it answers again. The proxy only sends to the broker and never listens to it.

### Without a broker: Home Assistant asks

Make a key for Home Assistant, put it into `secrets.yaml` as `llmproxy_stats: "Bearer llmstats_YOUR_KEY"`, and add to `configuration.yaml`:

```yaml
rest:
  - resource: http://192.168.1.20:8333/v1/stats
    headers:
      Authorization: !secret llmproxy_stats
    scan_interval: 60
    sensor:
      - name: "LLM tokens written today"
        unique_id: llmproxy_tokens_written_today
        value_template: "{{ value_json.totals.today.tokens_out }}"
        unit_of_measurement: tokens
        state_class: total_increasing
      - name: "LLM requests waiting"
        unique_id: llmproxy_waiting
        value_template: "{{ value_json.now.waiting }}"
        unit_of_measurement: requests
        state_class: measurement
      - name: "LLM waiting time today"
        unique_id: llmproxy_waiting_time_today
        value_template: "{{ value_json.totals.today.wait_s }}"
        unit_of_measurement: s
        device_class: duration
        state_class: measurement
```

## Prometheus and Grafana

Until you switch it on, `/metrics` tells everybody in the network how busy the machines are, as *Machine 1*, *Machine 2* ..., and shows their real
names, budgets and cloud accounts only with the admin key.

Switch *Figures for Prometheus* on (tab *Sharing*) and make a key. From then on `/metrics` needs that key, holds the counters below besides
what it always had, and calls machines by their name for sharing: change dashboards that used the old names.

```yaml
scrape_configs:
  - job_name: llmproxy
    metrics_path: /metrics
    authorization:
      credentials: llmstats_YOUR_KEY
    static_configs:
      - targets: ["192.168.1.20:8333"]
```

| Metric | Labels | What |
|---|---|---|
| `llmproxy_requests_total` | `model`, `machine`, `result` (`ok`, `error`, `other`) | Requests. *other*: the client went away or asked for something wrong |
| `llmproxy_tokens_total` | `model`, `machine`, `direction` (`in`, `cached`, `out`) | Tokens. *cached* is a part of *in* |
| `llmproxy_cost_usd_total` | `model`, `machine` | What cloud models cost |
| `llmproxy_wait_seconds`, `llmproxy_first_word_seconds` | `model`, `machine` | Distributions of the waiting time and the time to the first word |
| `llmproxy_read_tokens_per_second`, `llmproxy_write_tokens_per_second` | `model`, `machine` | Distributions of the speeds |

They count from the start of the proxy, as usual for Prometheus; an import doesn't change them.

**Grafana:** import [grafana-dashboard.json](grafana-dashboard.json) (Dashboards, New, Import) and choose your Prometheus as the data source.

## Your own programs

### One address

```bash
curl -s http://192.168.1.20:8333/v1/stats -H "Authorization: Bearer llmstats_YOUR_KEY"
```

| Part | What |
|---|---|
| `format`, `generated`, `proxy_version` | `format` goes up when a field changes its meaning or goes; new fields may come at any time |
| `now` | `waiting`, `running`, `oldest_wait_s`, `machines`, `machines_online` |
| `totals` | `today`, `7d`, `30d` (whole days, with today) |
| `course` | `hours`: the last 24; `days`: the last 30. Each with `t`, when it begins (seconds since 1970) |
| `models`, `machines` | For each: `name`, `today`, `7d`; machines also `online` (`null` for a cloud provider or a machine that was removed) |
| `models_on_machines` | For each model on each machine, 7 days: which machine is fast with which model |

Everywhere the same fields. `null` means that there was nothing to measure:

| Field | What |
|---|---|
| `requests`, `ok`, `errors` | Requests, those answered, and those that failed |
| `tokens_in`, `tokens_out`, `cached_tokens` | Read, written, and how much of the read ones came from the cache |
| `cost_usd` | What cloud models cost, in US dollars |
| `wait_s`, `first_word_s` | Waiting time in line, and time from there to the first word: the middle one of all requests |
| `read_tps`, `write_tps` | Tokens per second: the middle one |
| `..._slow` | One request in ten is this slow or slower |

### A live stream

Server-sent events: the same object at the start, within 5 seconds after something changes, and at least once a minute. At most 20 readers
at once.

```python
import json
import urllib.request

request = urllib.request.Request("http://192.168.1.20:8333/v1/stats/stream", headers={"Authorization": "Bearer llmstats_YOUR_KEY"})
with urllib.request.urlopen(request, timeout=90) as stream:
    for line in stream:
        if line.startswith(b"data: "):
            figures = json.loads(line[6:])
            print(figures["now"]["waiting"], "waiting,", figures["totals"]["today"]["tokens_out"], "tokens written today", flush=True)
```

## Export and import

Settings, tab *Export and import*. For safety before a big update, or to move to another computer.

- **In the file:** every request record (time, model, machine, tokens, waiting time, speed, cost, result), the events, what cloud
  models cost, and which budget warnings were sent.
- **Private in it:** who asked (names of keys and clients, addresses), the events, and error messages, in which a model server may quote a
  piece of a request. Keep the file like a password, or tick *Leave out who asked, events and error messages*.
- **Never in it:** requests and answers, API keys, settings, and the encrypted store of hidden values. For keys and settings there is
  [a backup of its own](CONFIGURATION.md#backup-and-restore) in the same tab.

**Import** first shows what is in the file and what would be added. Then it adds what is missing, all of it or nothing, after a copy of the
database (`before-import-....db` in the data folder, the last two are kept). What is here already is never changed, so importing the same file
twice adds nothing. Records keep their time: they count in the statistics and budgets of their own day. The proxy keeps requests for 90
days and events for a year, so older ones are not added. A file from a newer version is refused: update first.

Both need the admin key, also on an install whose settings are open to everyone. From a shell:

```bash
curl -s -H "X-Admin-Key: YOUR_ADMIN_KEY" -o llmproxy-history.jsonl.gz http://192.168.1.20:8333/api/export
curl -s -H "X-Admin-Key: YOUR_ADMIN_KEY" --data-binary @llmproxy-history.jsonl.gz http://192.168.1.20:8333/api/import
```

The first answer of the import holds an `id`; `POST /api/import/apply` with `{"id": "..."}` then adds the records. The file is JSON lines, packed with gzip:
`gunzip -c llmproxy-history.jsonl.gz | head -1` says what is in it.
