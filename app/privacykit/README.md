# privacykit

Hides what is private in a request to an AI model, and puts the real values back into the answer. LLMProxy uses it for every request to a cloud
model; another program can use it without LLMProxy. Python 3.9 or newer, nothing else. Only a vault on the disk needs `cryptography`.

**What it finds by itself,** with patterns: passwords, keys and tokens, e-mail and network addresses, phone, card and account numbers, positions,
serial numbers, whatever stands behind a telling word like `password:`, and names in Home Assistant's entity ids.

**What it doesn't find by itself:** a name or an address in an ordinary sentence. For that it asks a model **on your own machine**, if you give it one.
No check finds everything. Whoever must be sure doesn't send the request.

## How to use it

```python
from privacykit import guard, restore, vault

request = {"model": "some-cloud-model", "messages": [
    {"role": "user", "content": "Why does the login at 192.168.7.20 fail? password: Blue-Harbour-88"}]}

session = vault.Vault(None).session("conversation-1")     # one per conversation, so that placeholders stay the same
try:
    safe, report = guard.check(request, session)          # raises Kept when it must stay at home
except guard.Kept as why:
    print("not sent:", why)
else:
    print(safe["messages"][0]["content"])                 # Why does the login at 192.0.2.1 fail? password: __SECRET_1__
    answer = "Try 192.0.2.1 with __SECRET_1__ again."   # what the cloud model says
    print(restore.restore_text(answer, session.mappings()))
```

**With a model on your machine,** which also finds names and addresses in sentences:

```python
def ask(messages, max_tokens, timeout):
    """Sends the messages to your local model and returns the text of its answer."""

from privacykit import gatekeeper
safe, report = guard.check(request, session, gatekeeper.Gatekeeper(ask))
```

Doesn't the model answer, then `Kept` is raised: what could not be checked is not sent.

- **Streams:** `restore.StreamRestorer(session.mappings())`, `feed(piece)` for every piece, then `flush()`. A placeholder may be cut into two pieces.
- **A vault on the disk:** `vault.Vault(folder, secretbox.Box(...))`. Without it the values are only in memory.
- **Long requests from strangers:** `checker.Checker()` runs the patterns in a process of its own with a time limit: `checks=checker.Checker().at("who")`.
- **Pictures:** `guard.check` refuses them. `images.py` removes what a camera writes into a picture, and has a local model describe it.
- **Settings:** `settings={"kinds": {"person": False}, "extra_words": ["Rosewood"]}` leaves a kind alone, or always hides a word.

## How well it works

`python -m privacykit.selftest` runs made-up samples and the lasting test set (`privacy_cases.json`), and says what was missed.

## In here

| File | What |
| --- | --- |
| `guard.py` | The whole check in the right order. Start here |
| `sanitize.py` | The patterns, the replacing and the last look. `names`, `personal`, `smarthome`, `spelled` and `telling` belong to it |
| `gatekeeper.py` | Asks a local model and checks its answer word for word |
| `vault.py`, `secretbox.py` | Which placeholder stands for what; how it is encrypted on the disk |
| `restore.py`, `links.py` | Puts the values back, also in streams, but not into a web address they have nothing to do with |
| `outgoing.py` | Which fields of a request may leave at all |
| `checker.py` | The patterns in a process of their own |
| `images.py` | Pictures |
| `selftest.py` | The test |

License: GPL-3.0, like LLMProxy.
