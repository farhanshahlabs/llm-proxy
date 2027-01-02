# Which model for which task

How far each place is trusted, what each model is good for, and one address where other programs read all this to choose a
model.

- [Trust levels](#trust-levels)
- [What each model is good for](#what-each-model-is-good-for)
- [For other programs](#for-other-programs): one address, one key
- [Example: a program that chooses](#example-a-program-that-chooses)
- [Example: which models cost money](#example-which-models-cost-money)

Everything is set on the tab *Models and trust* in Settings. In the examples the proxy is `http://192.168.1.20:8333` and the key
`llmmodels_YOUR_KEY`.

## Trust levels

| Level | Meant for | Starts with it |
|---|---|---|
| `trusted` | Your own machines: nothing leaves the house | Every machine |
| `limited` | A service that promises to keep nothing (zero data retention). Nobody can check that from here | Nobody. You can set it for a cloud account whose provider promised it to you, or for a machine that isn't quite yours |
| `untrusted` | A service that may keep what it gets and learn from it, such as ChatGPT or Claude | Every cloud account |

- **A cloud account can't be trusted more than `limited`.**
- **A model can be set lower than the place it runs on**, never higher. Some model servers on your own computer hand certain models on
  to a cloud: set those to not trusted.
- **A key or a category can ask for a lowest level.** A request never goes below it. It waits for a machine that reaches the level. If
  no cloud service reaches it, a trusted machine answers instead (*kept local*). If nobody does, the answer is `403 trust_too_low`.
  If both ask, the higher level counts.
  Revoking a key also removes its lowest level: whoever still uses it counts as unknown and may be answered by any machine, but by no cloud service.
- **What must stay in the house needs a trusted machine**: requests that are kept local, and the check for private data itself.
- **A level only makes things stricter.** Whatever goes to a cloud service is checked for private data at every level
  ([CLOUD.md](CLOUD.md)). Requests to *machines* are not checked: if you add somebody else's server as a machine, set a lower level by hand, because it starts as
  trusted like all others.

## What each model is good for

For each model: what it is good for, a note, and for your own ones a price if you want to count one, for example for electricity. The price
of a cloud model is the one under *Cloud models*, which the budgets use.

Below it stands what the proxy measured in the last 7 days on each machine: requests, waiting time, time to the first word, and how fast
it reads and writes.

## For other programs

```bash
curl -s http://192.168.1.20:8333/v1/models/info -H "Authorization: Bearer llmmodels_YOUR_KEY"
```

1. Settings, tab *Sharing*: switch sharing on.
2. Under *Keys for other programs* choose *facts about the models* and create a key. It opens this address and nothing else: no models, no
   settings, not even the other figures. To ask a model, a program needs an ordinary API key too.
3. *What others get* on the same tab shows exactly what the program receives.

**Never in it:** requests and answers, who asked, addresses, keys, names of cloud accounts. Machines are called by their name for
sharing (*Machine 1* until you choose one). If the privacy check finds something in one of your texts, such as an e-mail address
or a word you always hide, that text is left out for others (`null`), and the page tells you so. It can't know every name: look at the
preview.

| Part | What |
|---|---|
| `format`, `generated`, `proxy_version` | `format` goes up when a field changes its meaning or goes; new fields may come at any time |
| `measured_days` | How many days the measured figures cover (7) |
| `trust_levels` | What the three levels mean, in words |
| `now` | `waiting`, `running`, `oldest_wait_s`: how busy the proxy is |
| `categories` | The names to ask for rather than a certain model: `id`, `kind` (`local` or `cloud`), `description`, `lowest_trust`, `models` in the order they are tried |
| `models` | Every model that can be asked for, see below |

Each model:

| Field | What |
|---|---|
| `id`, `id_is_real` | What to ask for. A name that holds something private is shown as *Model 1*; then `id_is_real` is `false` |
| `kind` | `local`: on one of the owner's machines. `cloud`: at a provider |
| `costs_money` | Always `true` for a cloud model; for a local one only if the owner set a price |
| `available` | Whether a place that has it can be reached now |
| `trust` | The lowest level of its places: what a request can count on without asking for more |
| `good_for`, `note` | The owner's words, or `null` |
| `price` | US dollars for a million tokens: `in`, `out`, for cloud models also `cached_in`, `cache_write` and `above` (another price for very long prompts). `null`: not known |
| `context_length`, `images`, `thinking_levels`, `tools` | What it can do. `null`: the server doesn't say |
| `places` | Each machine or provider that has it: `name`, `trust`, `online`; for machines also `loaded` (no waiting for it to load), `running` and `at_once`; and `measured` |

`measured` holds the last 7 days there: `requests`, `errors`, `wait_s` (waiting time in line), `first_word_s`, `read_tps` and `write_tps` (tokens per second).
Each is the middle one of all requests, `..._slow` the slowest tenth. `null` means that there was nothing to measure.

## Example: a program that chooses

For a program that writes code or texts: private material stays on trusted machines, pictures need a model that sees, and among those that fit, the one
that would finish first wins.

```python
import json
import urllib.request

request = urllib.request.Request("http://192.168.1.20:8333/v1/models/info", headers={"Authorization": "Bearer llmmodels_YOUR_KEY"})
info = json.load(urllib.request.urlopen(request, timeout=10))
RANK = {"untrusted": 0, "limited": 1, "trusted": 2}


def choose(trust="trusted", images=False, may_cost=False, words=1000):
    """The id of the model that would answer first, or None."""
    best = None
    for model in info["models"]:
        if not model["available"] or not model["id_is_real"] or model["costs_money"] and not may_cost or images and not model["images"]:
            continue
        if RANK[model["trust"]] < RANK[trust]:
            continue
        for place in model["places"]:
            m = place["measured"]
            if place["online"]:
                seconds = (m["wait_s"] or 0) + (m["first_word_s"] or 5) + words * 1.4 / (m["write_tps"] or 10)
                if best is None or seconds < best[0]:
                    best = (seconds, model["id"])
    return best and best[1]


print(choose())
```

Speed isn't everything: `good_for` and `note` are written for a program that lets a model decide, too. The key that asks the model
can have a lowest trust level of its own, so that a mistake in such a program can't send anything further than you allow.

## Example: which models cost money

For a program that prefers what costs nothing:

```python
import json
import urllib.request

request = urllib.request.Request("http://192.168.1.20:8333/v1/models/info", headers={"Authorization": "Bearer llmmodels_YOUR_KEY"})
for model in json.load(urllib.request.urlopen(request, timeout=10))["models"]:
    price = model["price"] or {}
    print(model["id"], "costs money" if model["costs_money"] else "free", price.get("in"), price.get("out"), model["good_for"] or "")
```
