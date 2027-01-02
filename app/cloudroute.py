"""Cloud models behind the privacy gatekeeper: the request flow and the admin API (LocalLLMProxy 4.0).

A request for a cloud model (a name from the price list, e.g. "claude-sonnet-5-5") or a cloud category goes here
instead of to the machines. In order:

0. Trial mode (trial.py): while the cloud is off, the same requests are answered by a local model and checked afterwards, so
   that the admin sees what would have been sent. may_send() is asked once more right before a request leaves.
1. Is the cloud on at all? It stays off - in code, not just by default - unless ALL of these hold: an admin key is
   set, PROXY_VAULT_KEY is set and the `cryptography` package is installed (keys and the vault are encrypted), the
   cloud is switched on in Settings, and the privacy modules load. `problems()` lists what is missing.
2. Who is asking: only an approved API key with "cloud allowed" ticked (names and IP addresses can be faked).
3. Privacy (the package privacykit: sanitize.py, then the local gatekeeper model, gatekeeper.py; images via images.py): every part of the
   request is checked; secrets and personal data are replaced by placeholders that are the same for the whole
   conversation (vault.py); one more scan of the outgoing request; anything doubtful -> the request is answered by a
   LOCAL model instead ("kept local"), never sent.
   Before that, how far the service is trusted (trust.py): a key or a category can ask for a lowest level; if no account
   that offers the model reaches it, the request is kept local too. Every level is checked for private data all the same.
4. Budget (budget.py): the most the request could cost is reserved first; refused when a limit would be passed.
5. Account (accounts.py): the best account that offers the same model; on rate limits, empty balance, bad keys or
   provider trouble the next one (only before anything reached the client).
6. Send (cloud.py / claude_code.py) with fresh headers: nothing that identifies the client goes out.
7. Reply: placeholders turned back into the real values (restore.py, also inside streamed tool-call arguments),
   cost settled, the anonymised request kept 7 days for the admin to inspect (cloud_log).
"""
import collections
import hashlib
import json
import re
import sqlite3
import threading
import time
import zlib

import accounts as accounts_mod
import asking as asking_mod
import budget as budget_mod
import anthropic_api
import cloud
import formats
import firsts as firsts_mod
import trial as trial_mod
from privacykit import checker, guard, outgoing, secretbox
from privacykit import links as links_mod
import trust as trust_mod
from privacykit.checker import Kept

try:  # the privacy modules; without them the cloud stays off
    from privacykit import restore
    from privacykit import sanitize
    from privacykit import vault as vault_mod
    _PRIVACY_ERROR = None
except Exception as e:  # noqa: BLE001
    restore = sanitize = vault_mod = None
    _PRIVACY_ERROR = f"privacy modules failed to load: {e!r}"
try:
    from privacykit import gatekeeper as gatekeeper_mod
except Exception:  # noqa: BLE001
    gatekeeper_mod = None
try:
    from privacykit import images as images_mod
except Exception:  # noqa: BLE001
    images_mod = None
try:
    import claude_code
except Exception:  # noqa: BLE001
    claude_code = None

LOG_DAYS = 7
SIGN_OF_LIFE = 4.0  # seconds a stream may be silent while its request is checked
PICTURES = 2000     # readings of pictures that are remembered
SEES_HOURS = 6      # how long a vision model's test counts (images.can_see)
DEFAULT_SETTINGS = {
    "enabled": False,
    "categories": {},              # name -> {"models": [canonical, ...], "description": ""}
    "models": {},                  # canonical -> {"enabled": bool, "price": {...} override}
    "keep_local_category": "best", # what answers a request that must not leave
    "gatekeeper": {
        "model": "fast",           # local model/category that reviews text code can't judge ("" = code only)
        "fallback": "best",
        "model_required": True,    # True: no gatekeeper answer -> keep local (fail closed)
        "timeout": 90,
        "images": True,            # images: read by a local vision model first (else they never leave)
        "vision_model": "best",
        "second_model": "",        # another local model that looks at the same again ("" = off); see _second_look()
        "second_vision_model": "", # ... and reads pictures again ("" = it judges what the first one read)
    },
    "privacy": {},                 # sanitize settings: kinds on/off, extra_words, extra_secret_keys
    "claude_code": {"enabled": False},
    "trial": {"on": False, "local": False},   # local: also what clients with "cloud allowed" ask of local models
    "ask_first": {"new": False, "minutes": asking_mod.MINUTES},    # new: a key that is newly allowed the cloud asks first (asking.py)
}
PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "deepseek": "DeepSeek", "openrouter": "OpenRouter",
                  "claude_code": "Claude Code subscription (chat only, personal use)"}


def _merge(defaults, saved):
    out = json.loads(json.dumps(defaults))
    for k, v in (saved or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def settings_error(body):
    """Why gatekeeper/privacy settings can't be saved, or None. A mistyped name or a wrong type would otherwise be
    stored and quietly protect nothing."""
    gk, p = body.get("gatekeeper"), body.get("privacy")
    for name, value in (("gatekeeper", gk), ("privacy", p)):
        if value is not None and not isinstance(value, dict):
            return f"{name} must be an object"
    for k, v in (gk or {}).items():
        want = DEFAULT_SETTINGS["gatekeeper"].get(k)
        if want is None:
            return f"unknown gatekeeper setting '{k}'"
        if isinstance(want, bool) != isinstance(v, bool) or (isinstance(want, str) and not isinstance(v, str)):
            return f"gatekeeper.{k} has the wrong type"
        if k == "timeout" and not (isinstance(v, (int, float)) and 1 <= v <= 600):
            return "gatekeeper.timeout must be 1 to 600 seconds"
    if not p or sanitize is None:
        return None
    known = dict(sanitize.DEFAULT_SETTINGS, allow_words=[])
    for k, v in p.items():
        if k not in known:
            return f"unknown privacy setting '{k}'"
        want = known[k]
        if k == "kinds":
            if not isinstance(v, dict) or any(x not in sanitize.KINDS or not isinstance(on, bool) for x, on in v.items()):
                return "privacy.kinds must be {kind: true/false} with known kinds: " + ", ".join(sanitize.KINDS)
        elif isinstance(want, bool):
            if not isinstance(v, bool):
                return f"privacy.{k} must be true or false"
        elif isinstance(want, list):
            if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
                return f"privacy.{k} must be a list of texts"
            if k == "extra_words" and any(0 < len(x.strip()) < 2 for x in v):
                return "an always-hide word needs at least 2 characters"
        elif not (isinstance(v, int) and not isinstance(v, bool) and 12 <= v <= 40):
            return "privacy.entropy_min_length must be 12 to 40"
    return None


def _has_files(body):
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in ("file", "input_file") for p in c):
            return True
    return False


def _has_images(body):
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in c):
            return True
    return False


def _local_reason(reason):
    """Only fixed explanations enter Activity. Errors may quote input or local model output."""
    for prefix, explanation in (
        ("nobody answered", "Nobody approved this request in time."),
        ("you answered it locally", "You had this request answered by a local model."),
        ("this program may not", "This program was not allowed the cloud any more."),
        ("too many requests wait", "Too many requests were waiting for your approval."),
        ("no cloud service", "No provider meets the required trust level."),
        ("the request has images and image checks are off", "Image checks are off."),
        ("the request has images", "No local model can check the images."),
        ("an image shows", "The image contains private information."),
        ("an image", "An image could not be checked safely."),
        ("the local model for pictures", "The local model could not read the test picture."),
        ("private key", "The request contains a private key."),
        ("Home Assistant", "The request contains private Home Assistant data."),
        ("a secret split", "A secret spans several message parts."),
        ("the privacy check took too long", "The privacy check timed out."),
        ("the gatekeeper model didn't answer", "The checking model did not respond."),
        ("the checking model found", "The model could not locate private text to hide it."),
        ("the gatekeeper model judged", "The model flagged sensitive content."),
        ("the second local model didn't answer", "The second checking model did not respond."),
        ("the second local model judged", "The second checking model flagged sensitive content."),
        ("two local models disagree", "Two checking models did not agree on what is private."),
        ("the final check", "Private information remained after replacement."),
        ("a secret could not", "A secret could not be fully hidden."),
    ):
        if reason.startswith(prefix):
            return explanation
    return "The privacy check could not confirm this request was safe to send."


class CloudLog:
    """Sent requests or local decisions, kept LOG_DAYS days for the admin only."""

    def __init__(self, db_path, clock=time.time):
        self.path, self.clock = db_path, clock
        self.lock = threading.Lock()
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                c.execute("""CREATE TABLE IF NOT EXISTS cloud_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             ts INTEGER, client TEXT, model TEXT, provider TEXT, account TEXT, verdict TEXT,
                             counts TEXT, cost_usd REAL, request BLOB)""")
                c.execute("CREATE INDEX IF NOT EXISTS idx_cloud_log_ts ON cloud_log(ts)")
                c.commit()
            finally:
                c.close()

    def add(self, **row):
        # Reuse the compressed payload slot. A local decision never stores a request.
        payload = _local_reason(row["reason"]) if row.get("verdict") == "kept_local" else row["request"]
        blob = zlib.compress(json.dumps(payload, ensure_ascii=False).encode(), 6)
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                number = c.execute("INSERT INTO cloud_log (ts, client, model, provider, account, verdict, counts, cost_usd, request)"
                          " VALUES (?,?,?,?,?,?,?,?,?)",
                          (int(self.clock()), row.get("client"), row.get("model"), row.get("provider"), row.get("account"),
                           row.get("verdict"), json.dumps(row.get("counts") or {}), row.get("cost_usd"), blob)).lastrowid
                c.commit()
                return number
            finally:
                c.close()

    def prune(self):
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                c.execute("PRAGMA secure_delete=ON")           # overwritten, not only forgotten
                c.execute("DELETE FROM cloud_log WHERE ts < ?", (int(self.clock()) - LOG_DAYS * 86400,))
                c.commit()
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                c.close()

    def list(self, limit=50, with_request=False, entry_id=None):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            if entry_id:
                rows = c.execute("SELECT * FROM cloud_log WHERE id = ?", (int(entry_id),)).fetchall()
            else:
                rows = c.execute("SELECT * FROM cloud_log ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        finally:
            c.close()
        out = []
        for r in rows:
            e = {k: r[k] for k in ("id", "ts", "client", "model", "provider", "account", "verdict", "cost_usd")}
            e["counts"] = json.loads(r["counts"] or "{}")
            if e["verdict"] == "kept_local":
                e["reason"] = json.loads(zlib.decompress(r["request"]).decode())
            elif with_request:
                e["request"] = json.loads(zlib.decompress(r["request"]).decode())
            out.append(e)
        return out


class CloudGateway:
    trial = _trial_vault = firsts = None     # only with a vault key

    def __init__(self, data_dir, db_path, state, admin_key_set, ask_local, ask_vision, notify=None, log_event=None, trust=None):
        """state: the proxy's State (settings under "cloud"); ask_local(model, messages, max_tokens, timeout) and
        ask_vision(...) send a request to a LOCAL model through the proxy's own scheduler; ask_local answers with the
        text, ask_vision with {"text", "finish", "by"}."""
        self.data_dir, self.db_path, self.state = data_dir, db_path, state
        self.admin_key_set = admin_key_set
        self.trust = trust or trust_mod.Trust(state)
        self.ask_local, self.ask_vision = ask_local, ask_vision
        self.notify = notify or (lambda key, title, text, force=False: None)
        self.log_event = log_event or (lambda kind, text: None)
        self.catalog_base = budget_mod.load_models()
        self.box = None
        self.box_problem = secretbox.why_unavailable()
        if not self.box_problem:
            try:
                self.box = secretbox.Box(data_dir)
            except Exception as e:  # noqa: BLE001
                self.box_problem = f"could not open the vault: {e}"
        self.budgets = budget_mod.Budgets(db_path, data_dir, alert=self._alert, changed=lambda: self._touch("budgets"))
        self.accounts = None
        self.vault = None
        if self.box is not None:
            self.accounts = accounts_mod.Accounts(data_dir, self.box, budget_left=self._budget_left,
                                                  spend_of=self._spend_of, alert=self._alert, changed=lambda: self._touch("cloud_accounts"))
            if vault_mod is not None:
                self.vault = vault_mod.Vault(data_dir, self.box, ttl_days=7)
        self.checker = checker.Checker()
        self.log = CloudLog(db_path)
        if self.box is not None and vault_mod is not None:
            self._trial_vault = vault_mod.Vault(data_dir, None, ttl_days=LOG_DAYS)       # in the memory only
            self.trial = trial_mod.Trial(trial_mod.Records(db_path, self.box), self._trial_check, self.trial_on, lambda: self._touch("trial"), Kept,
                                         lambda request, client, asked, number: self.firsts.look(request, client, asked, number, trial=True))
        if self.box is not None and sanitize is not None:
            self.firsts = firsts_mod.Firsts(db_path, self.box, lambda body: sanitize._texts(body, with_light=True), lambda: self._touch("firsts"))
        self.asking = asking_mod.Asking(lambda: self._touch("asking"))
        self._gks = {}                 # second look or not -> (settings it was made for, gatekeeper.Gatekeeper)
        self._sees = {}                # "<model> on <machine>" -> when it last read the test picture
        self._read = collections.OrderedDict()       # (conversation, picture, model) -> [what was read in it, when]: only in memory
        self._read_lock = threading.Lock()

    def clean_up(self):
        """Every hour: nothing of a request stays longer than the 7 days that are promised, on the disk or in the memory."""
        self.log.prune()
        if self.trial is not None:
            self.trial.records.prune()
            self._trial_vault.prune()
        if self.firsts is not None:
            self.firsts.prune()
        if self.vault is not None:
            self.vault.prune()
        for _, gk in list(self._gks.values()):
            gk.forget(LOG_DAYS * 86400)
        with self._read_lock:
            for k in [k for k, v in self._read.items() if v[1] < time.time() - LOG_DAYS * 86400]:
                del self._read[k]

    # ------------------------------------------------------------------ settings and readiness
    def settings(self):
        return _merge(DEFAULT_SETTINGS, self.state.view("cloud") or {})

    def _touch(self, part):
        """Open Settings pages show it without a reload."""
        if hasattr(self.state, "touch"):
            self.state.touch(part)

    def save_settings(self, fn):
        def upd(d):
            cur = _merge(DEFAULT_SETTINGS, d.get("cloud") or {})
            fn(cur)
            d["cloud"] = cur
        self.state.update(upd)

    def catalog(self):
        """The price list with the admin's overrides (prices, disabled models, extra models)."""
        cat = json.loads(json.dumps(self.catalog_base))
        for name, ov in (self.settings().get("models") or {}).items():
            entry = cat["models"].setdefault(name, {"providers": ov.get("providers") or {}, "price": None})
            if ov.get("price"):
                entry["price"] = dict(entry.get("price") or {}, **ov["price"])
            if ov.get("providers"):
                entry["providers"] = dict(entry.get("providers") or {}, **ov["providers"])
            if "enabled" in ov:
                entry["enabled"] = bool(ov["enabled"])
        if self.settings().get("claude_code", {}).get("enabled"):
            for name, entry in cat["models"].items():
                if name.startswith("claude-") and entry.get("providers", {}).get("anthropic"):
                    entry["providers"].setdefault("claude_code", entry["providers"]["anthropic"])
        return cat

    def problems(self):
        """Why cloud requests can't be served right now ([] = ready)."""
        p = []
        if not self.admin_key_set:
            p.append("no admin key is set (LLM_PROXY_ADMIN_KEY): cloud features need one")
        if self.box_problem:
            p.append(self.box_problem)
        if _PRIVACY_ERROR:
            p.append(_PRIVACY_ERROR)
        s = self.settings()
        if not s.get("enabled"):
            p.append("cloud models are switched off (Settings, Overview)")
        gk = s.get("gatekeeper") or {}
        if gk.get("model") and gatekeeper_mod is None:
            p.append("the gatekeeper module failed to load")
        if self.accounts is not None and not any(a.get("enabled") for a in self.accounts.list()):
            p.append("no cloud account is set up yet")
        return p

    def ready(self):
        return not self.problems()

    # ------------------------------------------------------------------ trial mode
    def trial_on(self):
        s = self.settings()
        return bool((s.get("trial") or {}).get("on")) and not s.get("enabled")

    def may_send(self):
        """Asked right before a request leaves, and not only at its start: the check takes its time, and the switch may have been moved."""
        s = self.settings()
        return bool(s.get("enabled")) and not (s.get("trial") or {}).get("on")

    def trial_problems(self):
        """What keeps trial mode from working. It needs no account and no switched-on cloud."""
        if self.admin_key_set and self.trial is not None and not _PRIVACY_ERROR:
            gk = self.settings().get("gatekeeper") or {}
            return ["the gatekeeper module failed to load"] if gk.get("model") and gatekeeper_mod is None else []
        return [p for p in self.problems() if "switched off" not in p and "account" not in p] or ["the privacy check is not available"]

    def _trial_check(self, body, conv, source, need):
        if source == "cloud" and need and any(a.get("enabled") for a in self.accounts.list()):
            targets = self.targets(body.get("model")) or []
            if not self._trusted_enough(targets, need):
                raise Kept("no cloud service with this model is trusted enough")
        out, report, _ = self.check(body, conv, self._trial_vault)
        return out, report

    # ------------------------------------------------------------------ ask first
    def _rules(self):
        s = self.settings()
        return json.dumps([s.get("privacy"), s.get("gatekeeper")], sort_keys=True)

    def _ask_left(self, key):
        return int(((self.state.view("approved") or {}).get(key) or {}).get("ask_left") or 0)

    def set_asking(self, key, left):
        """How many requests of this key are still asked about. 0 also lets go on what waits."""
        def put(d):
            rec = (d.get("approved") or {}).get(key)
            if rec is not None:
                rec.pop("ask_left", None)
                if left > 0:
                    rec["ask_left"] = left
        self.state.update(put)
        if left <= 0:
            self.asking.free(key)

    def _may_go(self, request, report, models, caller, rules, gone):
        """Waits for the owner if this program is new. True: send it. False: the privacy settings were changed, check it again. Else Kept."""
        key, client = caller.get("id"), caller.get("tag")
        left = self._ask_left(key)
        if not left:
            return True
        if self.asking.quiet(key, client):
            raise Kept("nobody answered the last question about this program")
        minutes = (self.settings().get("ask_first") or {}).get("minutes") or asking_mod.MINUTES
        new = self.firsts.new_names(request) if self.firsts is not None else []
        if self.asking.tell(key):                            # it says how often; the pause between equal alerts is for other things
            self.notify("ask:" + str(key), "A program asks to use the cloud", f"{client} wants to send a request to {models[0]}. Look at it under Settings, Activity and clients, within {minutes} minute{'s' if minutes > 1 else ''}.", force=True)
        answer = self.asking.wait(key, client, models, request, report, new, minutes, left, lambda: self._rules() != rules, gone)
        rec = (self.state.view("approved") or {}).get(key)
        if answer in ("send", "always") and not (rec and rec.get("cloud")):
            raise Kept("this program may not use the cloud any more")
        if answer == "send":
            def one_less(d):
                r = (d.get("approved") or {}).get(key) or {}
                if r.get("ask_left", 0) > 1:
                    r["ask_left"] -= 1
                else:
                    r.pop("ask_left", None)
            self.state.update(one_less)
        if answer in ("send", "always", "gone"):             # gone: handle() sees it too, and sends nothing
            return True
        if answer == "stale":
            return False
        raise Kept({"local": "you answered it locally", "full": "too many requests wait for an answer"}.get(answer, f"nobody answered within {minutes} minute{'s' if minutes > 1 else ''}"))

    def _note_words(self, body, caller, model, record=None):
        if self.firsts is not None:
            self.firsts.look(body, caller.get("tag"), model, record)

    def look_at_local(self, body, caller, conv_id):
        """A request that a local model answers, also looked at in trial mode if the admin wants that."""
        if self.trial is None or not ((self.settings().get("trial") or {}).get("local") and self.trial_on()):
            return
        if caller.get("approved_key") and caller.get("cloud_allowed"):
            self.trial.look(body, conv_id, caller.get("tag"), body.get("model"), "local")

    # ------------------------------------------------------------------ names
    def targets(self, requested):
        """[canonical model names] if `requested` names a cloud model or cloud category, else None."""
        name = (requested or "").strip()
        if not name:
            return None
        s = self.settings()
        cat = (s.get("categories") or {}).get(name.lower())
        if cat:
            return [m for m in cat.get("models") or [] if m]
        models = self.catalog()["models"]
        if name in models:
            return [name]
        low = {k.lower(): k for k in models}
        if name.lower() in low:
            return [low[name.lower()]]
        return None

    def models_list(self):
        """Entries for /v1/models (only when the cloud is ready)."""
        if not self.ready():
            return []
        cat = self.catalog()["models"]
        out = []
        for name, e in sorted(cat.items()):
            if e.get("enabled") is False:
                continue
            item = {"id": name, "object": "model", "owned_by": "cloud"}
            if e.get("context"):
                item.update(context_length=e["context"], max_context_length=e["context"], max_model_len=e["context"])
            if "vision" in e:
                item["vision"] = bool(e["vision"])
            out.append(item)
        for name, c in sorted((self.settings().get("categories") or {}).items()):
            out.append({"id": name, "object": "model", "owned_by": "cloud-category",
                        "description": c.get("description") or ""})
        return out

    # ------------------------------------------------------------------ callbacks for accounts / budgets
    def _alert(self, key, title, text):
        self.log_event("cloud", f"{title}: {text}")
        self.notify("cloud:" + key, title, text)

    def _budget_left(self, model, view=None):
        return self.budgets.can_spend(model)

    def _spend_of(self, account_id):
        try:
            return self.budgets.spend("month", account=account_id)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ privacy
    def _gatekeeper(self, second=False):
        """The one that judges, or the one for the second look: it has no fallback, because that could be the first one again."""
        s = self.settings()
        gk = s.get("gatekeeper") or {}
        model = gk.get("second_model" if second else "model")
        if not model or gatekeeper_mod is None:
            return None
        key = json.dumps([gk, s.get("privacy")], sort_keys=True)
        made = self._gks.get(second)
        if made is None or made[0] != key:
            models = [model] if second else [m for m in (model, gk.get("fallback")) if m]
            timeout = float(gk.get("timeout") or 90)

            def ask(messages, max_tokens, timeout_s=None):
                last = None
                for m in models:  # the gatekeeper model, then its fallback
                    try:
                        return self.ask_local(m, messages, max_tokens, timeout_s or timeout)
                    except Exception as e:  # noqa: BLE001
                        last = e
                raise last or RuntimeError("no gatekeeper model")
            made = self._gks[second] = (key, gatekeeper_mod.Gatekeeper(ask, {"model": model, "call_timeout": timeout, "deadline": timeout * 2,
                                                                             "allow_words": (s.get("privacy") or {}).get("allow_words") or []}))
        return made[1]

    def _second_look(self, second, scan, findings, pictures, new_body, checks, kinds):
        """Another local model reads a request that may hold names, or came with pictures. Raises Kept if the two disagree: if it finds
        something private that could still be read in what is about to leave. What only the first one found is hidden, so it does no harm."""
        texts = scan.get("texts") or []
        if not texts or not (pictures or any(f.get("kind") in ("person", "address", "custom") for f in findings) or any(sanitize.may_name_somebody(t) for _, t in texts)):
            return
        r = second.review(texts)
        if r.get("errors"):
            raise Kept("the second local model didn't answer (" + str(r["errors"][0])[:120] + ")")
        if r.get("verdict") not in ("send", "anonymise"):
            raise Kept("the second local model judged it too sensitive")
        others = [f for f in r.get("findings") or [] if kinds.get(f.get("kind"), True)]
        if others and checks.unhidden(new_body, findings, others):
            raise Kept("two local models disagree about what is private in it")

    def _can_see(self, who, ask, timeout):
        """Has the model on this machine read a number from a picture we drew, in the last hours? Asked only when it is
        new; a category can be answered by several machines, so by a few tries until it is this one's turn."""
        for _ in range(3):
            if time.time() - self._sees.get(who, 0) < SEES_HOURS * 3600:
                return True
            seen_by = images_mod.can_see(ask, timeout)
            if seen_by is None:
                break
            self._sees[seen_by] = time.time()
        return time.time() - self._sees.get(who, 0) < SEES_HOURS * 3600

    def _reading(self, ask, url, timeout, model, session):
        """What a local model reads in this picture. Programs send the whole conversation again with each turn: a picture
        is read once in it, also because another wording would make the provider read everything again. It is judged each time."""
        key = (session.conv_id, hashlib.sha256(url.encode("utf-8", "surrogatepass")).digest(), model)
        with self._read_lock:
            hit = self._read.get(key)
            if hit:
                self._read.move_to_end(key)
                return hit[0]
        desc, who = images_mod.describe_image(ask, url, timeout)
        if not self._can_see(who, ask, timeout):             # nothing of a model that may be blind is remembered
            raise Kept(f"the local model for pictures ({model}) couldn't read a test picture")
        with self._read_lock:
            self._read[key] = [desc, time.time()]
            while len(self._read) > PICTURES:
                self._read.popitem(last=False)
        return desc

    def _images(self, body, s, session, checks):
        """Each image: read by a local vision model; nothing sensitive -> the original (metadata stripped) goes;
        else only the anonymised description. Without image checks, images never leave."""
        gk = s.get("gatekeeper") or {}
        if not _has_images(body):
            return body, 0
        described = 0
        if not gk.get("images") or images_mod is None:
            raise Kept("the request has images and image checks are off")
        vision_model = gk.get("vision_model") or "best"
        gk_obj = self._gatekeeper()
        if gk_obj is None:                                     # patterns alone don't know a name on a doorbell
            raise Kept("the request has images and no local model is set to check what they show")
        msgs = []
        for m in body.get("messages") or []:
            c = m.get("content") if isinstance(m, dict) else None
            if not isinstance(c, list):
                msgs.append(m)
                continue
            parts = []
            for p in c:
                if not (isinstance(p, dict) and p.get("type") in ("image_url", "input_image")):
                    parts.append(p)
                    continue
                url = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) else p.get("image_url")
                if not isinstance(url, str) or not url.startswith("data:"):
                    raise Kept("an image given as a web link can't be checked")
                try:
                    timeout = float(gk.get("timeout") or 90)

                    def ask(messages, max_tokens, seconds):
                        return self.ask_vision(vision_model, messages, max_tokens, seconds)
                    desc = self._reading(ask, url, timeout, vision_model, session)
                    decision, text = images_mod.image_verdict(desc, checks, gk_obj, settings=s.get("privacy") or None,
                                                              session=session)
                except Kept:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise Kept(f"an image could not be checked ({e})")
                if decision == "send_original":
                    self._second_reading(url, desc, gk, gk_obj, checks, s, session)
                    try:
                        clean = images_mod.strip_image_metadata(url)
                        parts.append({"type": "image_url", "image_url": {"url": clean}})
                        continue
                    except ValueError:  # metadata cannot be stripped, use the description
                        decision = "send_description"
                if decision == "send_description":
                    described += 1
                    parts.append({"type": "text", "text": "[Image, described by a local model: " + text + "]"})
                else:
                    raise Kept("an image shows something that must stay private")
            msgs.append(dict(m, content=parts))
        return dict(body, messages=msgs), described

    def _second_reading(self, url, desc, gk, first, checks, s, session):
        """A picture that would leave as it is: read again, or at least judged again, by another local model. Raises Kept if it sees more in it."""
        second, reader = self._gatekeeper(second=True), gk.get("second_vision_model")
        if second is None and not reader:
            return
        try:
            if reader:
                timeout = float(gk.get("timeout") or 90)
                desc = self._reading(lambda messages, max_tokens, seconds: self.ask_vision(reader, messages, max_tokens, seconds), url, timeout, reader, session)
            decision, _ = images_mod.image_verdict(desc, checks, second or first, settings=s.get("privacy") or None)
        except Kept:
            raise
        except Exception as e:  # noqa: BLE001
            raise Kept(f"an image could not be checked a second time ({e})")
        if decision != "send_original":
            raise Kept("two local models disagree about an image")

    def check(self, body, conv_id, vault=None):
        """The privacy pipeline. Returns (body to send, report); raises Kept when it must stay local."""
        s = self.settings()
        psettings = s.get("privacy") or {}
        session = (vault or self.vault).session(conv_id)
        # Only known fields leave (outgoing.py). Claude's signed thinking blocks must go back byte for byte: they are
        # held here and put back after the checks, if this proxy received them itself.
        body, held = guard.known_fields(body, session)
        checks, pictures = self.checker.at(conv_id.split("|")[0], conv_id), _has_images(body)      # in a process of its own, with a time limit
        body, described = self._images(body, s, session, checks)
        new_body, report, findings, scan = guard.hide(body, session, checks, self._gatekeeper(), (s.get("gatekeeper") or {}).get("model_required", True), psettings)
        second = self._gatekeeper(second=True)
        if second is not None:
            self._second_look(second, scan, findings, pictures, new_body, checks, psettings.get("kinds") or {})
        new_body = outgoing.put_back(new_body, held)
        if described:
            report["counts"]["image_description"] = described
            report["replaced"] += described
        report["verdict"] = "anonymised" if report.get("replaced") else "sent"
        report["found"] = findings                         # for the Preview only; never logged
        return new_body, report, session

    def preview(self, body, use_model=True):
        """What would be sent (admin Preview): never sends anything."""
        conv = "preview-" + hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
        s, scan, checks = self.settings(), {}, self.checker.at("preview", conv)
        try:
            scan = checks.scan_request(body, s.get("privacy") or {})
            if use_model:
                new_body, report, _ = self.check(body, conv)
            else:
                session = vault_mod.Vault(self.data_dir, None).session(conv)  # memory only
                body, _ = guard.known_fields(body, session)
                scan = checks.scan_request(body, s.get("privacy") or {})
                new_body, report, left, still = checks.replaced(body, session, scan["findings"], s.get("privacy") or {})
                if scan["verdict"] == "keep_local":
                    raise Kept("; ".join(scan.get("reasons") or []))
                left = left or still
                if left:
                    raise Kept("the final check still found " + ", ".join(sorted({f["kind"] for f in left})))
            verdict = {"anonymise": "anonymised", "send": "sent"}.get(report["verdict"], report["verdict"])
            return {"verdict": verdict, "counts": report.get("counts"), "findings": report.get("found") or scan["findings"],
                    "body": new_body}
        except Kept as k:
            return {"verdict": "kept_local", "reason": k.reason, "findings": scan.get("findings", [])}

    # ------------------------------------------------------------------ trust
    def lowest(self, requested, need=0):
        """The lowest trust level (as a rank) for a request by this name: the caller's, or the cloud category's if that is higher."""
        cat = (self.settings().get("categories") or {}).get((requested or "").strip().lower()) or {}
        return max(need, trust_mod.rank(cat.get("min_trust")))

    def reaches(self, model, account, need):
        return trust_mod.RANK[self.trust.cloud(model, account)] >= need

    def _trusted_enough(self, targets, need):
        """Is there an account, busy or not, that offers one of the models and is trusted enough?"""
        models, accounts = self.catalog()["models"], [a for a in self.accounts.list() if a.get("enabled")]
        return any(a["provider"] in ((models.get(m) or {}).get("providers") or {}) and self.reaches(m, a, need) for m in targets for a in accounts)

    # ------------------------------------------------------------------ the request
    def handle(self, h, body, requested, targets, caller, conv_id, est_tokens, rec, reply_for=None):
        """Serve a cloud request on handler `h`. Returns None when answered, or (category, reason) when it must
        be answered locally instead. caller: {"tag", "cloud_allowed", "approved_key", "need": lowest trust level}.
        body: in the chat format, whatever the client speaks; reply_for(model) puts the answer into its format (formats.py)."""
        trying = self.trial_on()
        problems = self.trial_problems() if trying else self.problems()
        if problems:
            rec["status"] = "client_error"
            h._error(503, "Cloud models are not available on this proxy" + (": " + problems[0] if h._is_admin() else
                                                                             ". Ask the proxy's admin.") + ".",
                     code="cloud_unavailable", etype="server_error")
            return None
        if not (caller.get("approved_key") and caller.get("cloud_allowed")):
            rec["status"] = "client_error"
            h._error(403, "This API key may not use cloud models. The proxy's admin can allow it (Clients, cloud "
                          "allowed).", code="cloud_not_allowed", etype="permission_error")
            return None
        s = self.settings()
        need = self.lowest(requested, caller.get("need") or 0)
        if trying:                            # answered at once; the check comes after it and nobody waits for it
            self.trial.look(body, conv_id, caller.get("tag"), requested, "cloud", need)
            return s.get("keep_local_category") or "best", "trial mode: a local model answered, nothing was sent to the cloud"
        stream = bool(body.get("stream"))
        sign = None
        if stream and self._can_probably_answer(targets, need, body, est_tokens):      # else the refusal gets its own status code
            sign = threading.Timer(SIGN_OF_LIFE, h.keep_waiting, ("checking what may leave",))
            sign.daemon = True
            sign.start()
        try:
            if need and not self._trusted_enough(targets, need):
                raise Kept("no cloud service with this model is trusted enough")
            while True:
                rules = self._rules()
                out_body, report, session = self.check(body, conv_id)
                if self._may_go(out_body, report, targets, caller, rules, h._watch.look):
                    break
        except Kept as k:
            rec["verdict"] = "kept_local"
            try:
                self.log.add(client=caller.get("tag"), model=requested, verdict="kept_local", reason=k.reason)
            except (sqlite3.Error, OSError):
                pass  # A log write failure must not prevent local fallback.
            self.log_event("cloud", f"kept local ({caller.get('tag')}): {k.reason}")
            self._sign_off(sign)
            h._stop_keepalive()              # waiting for a machine has its own signs
            return s.get("keep_local_category") or "best", f"kept local ({k.reason})"
        finally:
            self._sign_off(sign)
        rec["verdict"] = report["verdict"]
        rec["findings"] = json.dumps(report.get("counts") or {})
        if h._watch.look():                  # it left during the check: nothing was sent, nothing is charged
            rec["status"] = "client_gone"
            return None
        asked = max(est_tokens, int(budget_mod.tokens_about(out_body)))      # with tools and all other fields
        tier = out_body.get("service_tier")
        catalog = self.catalog()
        last_error = None
        for model in targets:
            entry = catalog["models"].get(model)
            if not entry or entry.get("enabled") is False:
                last_error = f"{model} is not offered"
                continue
            max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 0
            # No max_tokens from the client: hold what the provider may really write (Claude gets a larger default
            # from anthropic_api; others 8192 as in budget.py).
            reserve_tokens = max_tokens or (anthropic_api.default_max_tokens(stream) if model.startswith("claude")
                                            else 8192)
            most = reserve_tokens * (body.get("n") or 1)
            rid, refusal = self.budgets.reserve(model, budget_mod.scaled(budget_mod.max_price_for(catalog, model), budget_mod.tier_factor(tier)), asked, most)
            if refusal:
                rec["status"], rec["error"] = "client_error", refusal.get("message")
                h._error(429, refusal.get("message") or "Budget reached.", code=refusal.get("code") or "budget_exceeded",
                         etype="rate_limit_error",
                         headers={"Retry-After": str(max(60, int((refusal.get("resets_at_ts") or time.time()) - time.time())))})
                return None
            settled = False
            try:
                for acc_id in self.accounts.choose(model, catalog, conv_id=conv_id):
                    acc = self.accounts.get(acc_id) or {}
                    if not self.reaches(model, acc, need):
                        last_error = last_error or f"{model}: the accounts that are free are not trusted enough"
                        continue
                    provider = acc.get("provider")
                    pid = (entry.get("providers") or {}).get(provider)
                    if not pid:
                        continue
                    if provider == "claude_code" and (body.get("tools") or _has_images(out_body)
                                                      or _has_files(out_body)):
                        continue  # chat only: tools, images and files need an API account
                    if not self.may_send():               # switched off, or to trial mode, while this request was checked
                        rec["verdict"] = "kept_local"
                        h._stop_keepalive()
                        return s.get("keep_local_category") or "best", "kept local (cloud models were switched off meanwhile)"
                    begun = time.time()

                    def price(used):
                        return budget_mod.scaled(budget_mod.price_for(catalog, model, provider), budget_mod.tier_factor(used))
                    try:
                        key = self.accounts.key_of(acc_id)
                        send = dict(out_body, model=pid)
                        if provider == "claude_code":
                            if claude_code is None:
                                raise cloud.CloudError("server", None, "claude_code module missing")
                            resp = claude_code.run(send, key, model=pid, model_name=model, opened=h._watch.hold if stream else None)
                        else:
                            resp = cloud.call(provider, key, pid, send, stream, base_url=acc.get("base_url"),
                                              model_name=model, opened=h._watch.hold if stream else None)
                    except cloud.CloudError as e:
                        h._watch.hold(None)
                        if e.sent:
                            self._note_words(out_body, caller, model)
                        # It had the request and may charge for it, although no answer came: too long, or cut because the client left.
                        lost = budget_mod.at_least(None, asked, most, hidden_s=time.time() - begun) if e.sent else None
                        if h._watch.left.is_set():
                            rec.update(status="client_gone", provider=provider, account=acc.get("label") or acc_id, model=model, backend="cloud:" + provider)
                            if lost:
                                rec["cost_usd"] = self.budgets.settle(rid, acc_id, provider, lost, model=model, price=price(tier))
                                settled = True
                            return None
                        if lost:
                            self.budgets.settle(None, acc_id, provider, lost, model=model, price=price(tier))
                        self.accounts.mark(acc_id, e.kind, e.retry_after, str(e))
                        last_error = f"{acc.get('label') or provider}: {e}"
                        if e.kind == "bad_request":
                            self.budgets.release(rid)
                            settled = True
                            rec["status"], rec["error"] = "client_error", str(e)[:300]
                            h._error(400, f"The cloud provider refused the request: {e}", code="cloud_bad_request")
                            return None
                        continue
                    self.accounts.mark(acc_id, "ok", conv_id=conv_id)
                    rec.update(provider=provider, account=acc.get("label") or acc_id, model=model,
                               backend="cloud:" + provider)
                    seen = {"tokens": 0, "thought": 0, "first": None, "refused": False}
                    try:
                        self._relay(h, resp, stream, session, self._used(session, out_body, body), model, provider, report, rec, seen,
                                    reply_for(model) if reply_for else formats.reply_for(formats.CHAT, body, model))
                    finally:                 # whatever went wrong on the way to the client: the provider has worked
                        h._watch.hold(None)
                        usage = resp.usage or {}
                        if not (resp.complete and usage.get("completion_tokens")):
                            # Never came to its end: what was seen of it, and what it may have thought before that.
                            usage = budget_mod.at_least(usage, asked, most, seen["tokens"], seen["thought"], (seen["first"] or time.time()) - begun) if not seen["refused"] else {}
                        cost = self.budgets.settle(rid, acc_id, provider, usage, model=model, price=price(resp.tier or tier))
                        settled = True
                    rec["cost_usd"] = cost
                    number = None
                    try:
                        number = self.log.add(client=caller.get("tag"), model=model, provider=provider,
                                              account=acc.get("label") or acc_id, verdict=report["verdict"],
                                              counts=report.get("counts"), cost_usd=cost, request=out_body)
                    except Exception:  # noqa: BLE001
                        pass
                    self._note_words(out_body, caller, model, number)
                    return None
            finally:
                if not settled:
                    self.budgets.release(rid)
        rec["status"], rec["error"] = "error", last_error
        h._error(503, f"No cloud account could serve this request ({last_error or 'no account offers this model'}).",
                 code="no_cloud_account", etype="server_error")
        return None

    @staticmethod
    def _sign_off(sign):
        """No sign of life starts after this. One that is being sent right now is waited for: it decides how errors are told."""
        if sign is not None:
            sign.cancel()
            sign.join(30)

    def _can_probably_answer(self, targets, need, body, est_tokens):
        """Is there an account and money for this at the moment? Asked before a stream begins with 200 on trust."""
        catalog = self.catalog()
        for model in targets:
            if (catalog["models"].get(model) or {}).get("enabled") is False:
                continue
            if any(self.reaches(model, self.accounts.get(a) or {}, need) for a in self.accounts.choose(model, catalog)):
                rid, refusal = self.budgets.reserve(model, budget_mod.scaled(budget_mod.max_price_for(catalog, model), budget_mod.tier_factor(body.get("service_tier"))),
                                                    est_tokens, (body.get("max_tokens") or body.get("max_completion_tokens") or 8192) * (body.get("n") or 1))
                if rid:
                    self.budgets.release(rid)
                return not refusal           # handle() gives up at the first budget that is used up, too
        return False

    def _used(self, session, out_body, body):
        """The table {placeholder: real value} for the placeholders in this very request. No other one is put back: the model can't
        know it, so it was guessed or asked for."""
        text = json.dumps(out_body, ensure_ascii=False)
        used = {p: real for p, real in session.mappings().items() if p in text}
        guard = None
        if (self.settings().get("privacy") or {}).get("protect_links", True):
            guard = links_mod.Links(body, used, lambda t: restore.restore_text(t, used))
        return restore._Table(used, guard)

    def _relay(self, h, resp, stream, session, mappings, model, provider, report, rec, seen, reply):
        """Send the provider's reply to the client with the real values put back. seen: gets how much of it came, and when it began.
        reply: puts it into the client's format, after everything else was done with it."""
        privacy = f"{report['verdict']}" + (
            " (" + ", ".join(f"{k} {v}" for k, v in sorted((report.get("counts") or {}).items())) + ")"
            if report.get("counts") else "")
        try:
            if not stream:
                try:
                    obj = resp.json()
                except cloud.CloudError as e:
                    rec["status"], rec["error"] = "error", str(e)[:300]
                    seen["refused"] = e.kind != "network"        # an error in place of an answer isn't charged
                    h._error(502, f"The cloud provider's answer did not arrive: {e}", code="cloud_reply_lost", etype="server_error")
                    return
                seen["tokens"] = budget_mod.tokens_about([c.get("message") for c in obj.get("choices") or [] if isinstance(c, dict)])
                session.note_blocks(map(outgoing.fingerprint, outgoing.blocks_in(obj)))
                unknown = set()
                obj = restore.restore_obj(obj, mappings, unknown)
                stopped = mappings.links is not None and bool(mappings.links.stopped)
                if stopped:
                    obj["localllm_note"] = links_mod.NOTE
                data = json.dumps(reply.whole(obj, resp.usage)).encode()
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(data)))
                self._headers(h, model, provider, privacy, unknown, links_mod.NOTE if stopped else None)
                h.end_headers()
                rec["status"] = "ok" if h._write(data, False) else "client_gone"
                if stopped:
                    self._link_event(model, mappings)
                u = resp.usage or {}
                rec["prompt_tokens"], rec["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
                rec["cached_tokens"] = u.get("cached_tokens")
                return
            with h._head_lock:
                h._stop_keepalive()
                early, h._head_sent = h._early, True
            if early:                        # its head went out during the check: the same as a comment
                h._write(f": {model} at {provider}, privacy: {privacy}\n\n".encode(), True)
            else:
                h.send_response(200)
                h.send_header("Content-Type", "text/event-stream")
                h.send_header("Cache-Control", "no-cache")
                h.send_header("Transfer-Encoding", "chunked")
                self._headers(h, model, provider, privacy, set())
                h.end_headers()
            r = restore.SSERestorer(mappings)
            try:
                for ev in resp.events():
                    for c in ev.get("choices") or []:
                        for k, v in (c.get("delta") or {}).items():
                            if k != "role" and v:
                                thinks = k.startswith(("reasoning", "thinking"))
                                seen["thought" if thinks else "tokens"] += budget_mod.tokens_about(v)
                                seen["first"] = seen["first"] or (None if thinks else time.time())
                    blocks = outgoing.blocks_in(ev)
                    if blocks:
                        session.note_blocks(map(outgoing.fingerprint, blocks))
                    for out in r.event(ev):
                        if mappings.links is not None and mappings.links.stopped and any(c.get("finish_reason") for c in out.get("choices") or []):
                            out["localllm_note"] = links_mod.NOTE
                        if not h._write(reply.chunk(out), True):
                            rec["status"] = "client_gone"
                            return
                if h._watch.left.is_set() and not resp.complete:
                    rec["status"] = "client_gone"
                    return
                for out in r.finish():
                    h._write(reply.chunk(out), True)
                h._write(reply.end(resp.usage), True)
                h._write(b"", True, final=True)
                rec["status"] = "ok"
            except cloud.CloudError as e:  # after the first chunk: can't switch accounts any more
                if h._watch.left.is_set():
                    rec["status"] = "client_gone"
                    return
                h._write(reply.failed(f"The cloud provider stopped mid-reply: {e}"), True)
                h._write(b"", True, final=True)
                rec["status"], rec["error"] = "error", str(e)[:300]
            if mappings.links is not None and mappings.links.stopped:
                self._link_event(model, mappings)
            if r.unknown_placeholders:
                self.log_event("cloud", f"{model} invented placeholders: {', '.join(sorted(r.unknown_placeholders))[:200]}")
            u = resp.usage or {}
            rec["prompt_tokens"], rec["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
            rec["cached_tokens"] = u.get("cached_tokens")
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _link_event(self, model, table):
        self.log_event("cloud", f"{model}: {links_mod.NOTE}: {', '.join(sorted(table.links.stopped))[:200]}")

    @staticmethod
    def _headers(h, model, provider, privacy, unknown, note=None):
        h.send_header("X-LocalLLM-Model", model)
        h.send_header("X-LocalLLM-Machine", "cloud:" + provider)
        h.send_header("X-LocalLLM-Privacy", privacy)
        notes = [note] if note else []
        if unknown:
            notes.append("the model wrote placeholders it was never given: " + ", ".join(sorted(unknown))[:200])
        if notes:
            h.send_header("X-LocalLLM-Note", "; ".join(notes))
        h._cors()

    # ------------------------------------------------------------------ admin API (/api/cloud/...)
    def admin(self, action, method, body, query):
        """-> (status, obj). Every call needs the admin key (checked by the proxy before)."""
        s = self.settings()
        if action == "status" and method == "GET":
            cc = claude_code.available() if claude_code else (False, "module missing")
            return 200, {"ready": self.ready(), "problems": self.problems(), "enabled": bool(s.get("enabled")),
                         "encryption": not self.box_problem, "encryption_problem": self.box_problem,
                         "admin_key_set": self.admin_key_set, "key_id": getattr(self.box, "key_id", None),
                         "claude_code": {"enabled": bool((s.get("claude_code") or {}).get("enabled")),
                                         "installed": bool(cc[0]), "detail": cc[1] if not cc[0] else None},
                         "providers": PROVIDER_NAMES, "keep_local_category": s.get("keep_local_category"),
                         "trial": dict(s.get("trial") or {}, on=self.trial_on())}
        if action == "trial":
            return self._admin_trial(method, body, query)
        if action == "ask":
            return self._admin_ask(method, body, query)
        if action == "firsts":
            return self._admin_firsts(method, body, query)
        if action == "enable" and method == "POST":
            on = bool(body.get("enabled"))
            if on and (not self.admin_key_set or self.box_problem or _PRIVACY_ERROR):
                return 409, {"ok": False, "error": "Can't switch the cloud on: " + "; ".join(
                    p for p in self.problems() if "switched off" not in p and "account" not in p)}

            def switch(d):
                d["enabled"] = on
                if on:                                             # never both
                    d["trial"] = dict(d.get("trial") or {}, on=False)
            self.save_settings(switch)
            self.log_event("config", f"cloud models {'on' if on else 'off'}")
            return 200, {"ok": True}
        if action.startswith("accounts"):
            if self.accounts is None:
                return 409, {"ok": False, "error": "Accounts need encryption: " + (self.box_problem or "")}
            if action == "accounts" and method == "GET":
                return 200, {"accounts": self.accounts.list(), "providers": PROVIDER_NAMES}
            if action == "accounts" and method == "POST":
                provider = str(body.get("provider") or "")
                if provider not in PROVIDER_NAMES:
                    return 400, {"ok": False, "error": "unknown provider"}
                if provider == "claude_code":
                    ok, why = claude_code.available() if claude_code else (False, "module missing")
                    if not ok:
                        return 409, {"ok": False, "error": f"Claude Code is not installed in this proxy ({why})."}
                aid = self.accounts.add(provider, str(body.get("label") or PROVIDER_NAMES[provider]),
                                        str(body.get("api_key") or ""), base_url=body.get("base_url") or None)
                self.log_event("config", f"cloud account added: {provider}")
                return 200, {"ok": True, "id": aid}
            if action == "accounts/update" and method == "POST":
                aid = str(body.get("id") or "")
                if body.get("label"):
                    self.accounts.set_label(aid, str(body["label"]))
                if "enabled" in body:
                    self.accounts.set_enabled(aid, bool(body["enabled"]))
                if "trust" in body:
                    self.accounts.set_trust(aid, str(body["trust"]))
                    self.log_event("config", f"cloud account {(self.accounts.get(aid) or {}).get('label')}: trust level {body['trust']}")
                if body.get("api_key"):
                    self.accounts.set_key(aid, str(body["api_key"]))
                if body.get("reset"):
                    self.accounts.reset(aid)
                return 200, {"ok": True}
            if action == "accounts" and method == "DELETE":
                self.accounts.remove(str(body.get("id") or (query.get("id") or [""])[0]))
                return 200, {"ok": True}
            if action == "accounts/test" and method == "POST":
                return 200, self._test_account(str(body.get("id") or ""))
        if action == "models" and method == "GET":
            cat = self.catalog()
            return 200, {"models": [dict(e, name=n) for n, e in sorted(cat["models"].items())],
                         "source": cat.get("_source"), "updated": cat.get("_updated"),
                         "orders": self.accounts.orders() if self.accounts else {},
                         "categories": s.get("categories") or {}}
        if action == "models/order" and method == "POST":
            self.accounts.set_order(str(body.get("model")), [str(x) for x in body.get("ids") or []])
            return 200, {"ok": True}
        if action in ("models/enable", "models/price") and method == "POST":
            name = str(body.get("model") or "")

            def put(d):
                m = d.setdefault("models", {}).setdefault(name, {})
                if action == "models/enable":
                    m["enabled"] = bool(body.get("enabled"))
                else:
                    price = {k: float(v) for k, v in (body.get("price") or {}).items()
                             if k in ("in", "out", "cached_in", "cache_write") and v not in (None, "")}
                    m["price"] = price
                    if body.get("providers"):
                        m["providers"] = {str(k): str(v) for k, v in body["providers"].items() if v}
            self.save_settings(put)
            return 200, {"ok": True}
        if action == "categories" and method == "POST":
            name = re.sub(r"[^a-z0-9._-]+", "-", str(body.get("name") or "").lower()).strip("-")
            if not name:
                return 400, {"ok": False, "error": "name is required"}
            models = [str(m) for m in body.get("models") or [] if m]
            unknown = [m for m in models if m not in self.catalog()["models"]]
            if unknown:
                return 400, {"ok": False, "error": "not cloud models: " + ", ".join(unknown)}
            old = (s.get("categories") or {}).get(name) or {}
            lowest = trust_mod.lowest_level(body["min_trust"], trust_mod.LIMITED) if "min_trust" in body else old.get("min_trust")
            new = {"models": models, "description": str(body.get("description") or ""), **({"min_trust": lowest} if lowest else {})}
            self.save_settings(lambda d: d.setdefault("categories", {}).__setitem__(name, new))
            return 200, {"ok": True}
        if action == "categories/trust" and method == "POST":
            name, lowest = str(body.get("name") or ""), trust_mod.lowest_level(body.get("min_trust"), trust_mod.LIMITED)
            if name not in (s.get("categories") or {}):
                return 400, {"ok": False, "error": "unknown category"}
            self.save_settings(lambda d: d["categories"][name].__setitem__("min_trust", lowest or ""))
            self.log_event("config", f"cloud category {name}: lowest trust level {lowest or 'none'}")
            return 200, {"ok": True}
        if action == "categories" and method == "DELETE":
            name = str(body.get("name") or "")
            self.save_settings(lambda d: (d.get("categories") or {}).pop(name, None))
            return 200, {"ok": True}
        if action == "budgets" and method == "GET":
            return 200, {"limits": self.budgets.list_limits(),
                         "spend": {p: self.budgets.spend(p) for p in ("day", "week", "month")}}
        if action == "budgets" and method == "POST":
            try:
                lid = self.budgets.add_limit(scope=str(body.get("scope") or "all"), unit=str(body.get("unit") or "usd"),
                                             period=str(body.get("period") or "month"), limit=body.get("limit"))
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, {"ok": True, "id": lid.get("id") if isinstance(lid, dict) else lid}
        if action == "budgets" and method == "DELETE":
            self.budgets.remove_limit(str(body.get("id") or ""))
            return 200, {"ok": True}
        if action == "gatekeeper" and method == "GET":
            return 200, {"gatekeeper": s.get("gatekeeper"), "privacy": _merge(
                sanitize.DEFAULT_SETTINGS if sanitize else {}, s.get("privacy") or {}),
                         "keep_local_category": s.get("keep_local_category"),
                         "kinds": list(sanitize.KINDS) if sanitize else []}
        if action == "gatekeeper" and method == "POST":
            wrong = settings_error(body)
            new = _merge(s.get("gatekeeper") or {}, body["gatekeeper"]) if not wrong and isinstance(body.get("gatekeeper"), dict) else {}
            for a, b in (("model", "second_model"), ("vision_model", "second_vision_model")):
                if new.get(b) and str(new.get(a)).strip().lower() == new[b].strip().lower():
                    wrong = "Choose another model for the second look: the same one would only say the same again."
            if wrong:
                return 400, {"ok": False, "error": wrong}
            def put_gk(d):
                if isinstance(body.get("gatekeeper"), dict):
                    d["gatekeeper"] = _merge(d.get("gatekeeper") or {}, body["gatekeeper"])
                if isinstance(body.get("privacy"), dict):
                    d["privacy"] = _merge(d.get("privacy") or {}, body["privacy"])
                if body.get("keep_local_category"):
                    d["keep_local_category"] = str(body["keep_local_category"])
                if isinstance(body.get("claude_code"), dict):
                    d["claude_code"] = {"enabled": bool(body["claude_code"].get("enabled"))}
            self.save_settings(put_gk)
            self._sees.clear()         # another model or machine may read the pictures now
            return 200, {"ok": True}
        if action == "preview" and method == "POST":
            if sanitize is None:
                return 409, {"ok": False, "error": _PRIVACY_ERROR}
            req = body.get("body") if isinstance(body.get("body"), dict) else {
                "messages": [{"role": "user", "content": str(body.get("text") or "")}]}
            return 200, self.preview(req, use_model=bool(body.get("use_model", True)) and self.vault is not None)
        if action == "selftest" and method == "POST":
            try:
                from privacykit import selftest
            except Exception as e:  # noqa: BLE001
                return 503, {"ok": False, "error": f"the self-test module failed to load: {e}"}
            gk = self._gatekeeper() if body.get("use_model") else None
            return 200, selftest.run_selftest(sanitize, s.get("privacy") or None, gatekeeper=gk)
        if action == "log" and method == "GET":
            eid = (query.get("id") or [None])[0]
            return 200, {"entries": self.log.list(limit=int((query.get("limit") or [50])[0]),
                                                  with_request=bool(eid), entry_id=eid)}
        return 404, {"ok": False, "error": f"unknown cloud action {method} {action}"}

    def _always_hide(self, text, field=False):
        where = "extra_secret_keys" if field else "extra_words"

        def put(d):
            old = (d.get("privacy") or {}).get(where) or []
            if text.casefold() not in (x.strip().casefold() for x in old):
                d["privacy"] = dict(d.get("privacy") or {}, **{where: old + [text]})
        self.save_settings(put)
        self.log_event("config", "privacy: " + ("values of one more field name are" if field else "one more word is") + " always hidden")

    def _admin_ask(self, method, body, query):
        """Requests that wait for a yes: what would be sent, the answer, and the settings of this."""
        if method == "GET":
            one = (query.get("id") or [None])[0]
            if one is not None:
                e = self.asking.get(int(one)) if one.isascii() and one.isdigit() and len(one) < 12 else None
                return (200, {"id": e["id"], "request": e["request"]}) if e else (404, {"ok": False, "error": "This request doesn't wait any more."})
            return 200, dict(self.asking.view(), now=int(time.time()), times=asking_mod.TIMES, **self.settings()["ask_first"])
        if method != "POST":
            return 404, {"ok": False, "error": "unknown"}
        no, key = body.get("id"), body.get("key")
        if isinstance(no, int) and not isinstance(no, bool):
            e = self.asking.get(no)
            if e is None:
                return 404, {"ok": False, "error": "This request doesn't wait any more: its time was over, or it was answered on another device."}
            if "hide" in body:
                if body["hide"] not in e["words"]:
                    return 400, {"ok": False, "error": "This word is not one of the new ones in the request."}
                self._always_hide(body["hide"])
                return 200, {"ok": True}
            if body.get("answer") not in ("send", "always", "local"):
                return 400, {"ok": False, "error": "answer must be send, always or local"}
            if not self.asking.answer(no, body["answer"]):
                return 404, {"ok": False, "error": "This request was answered already."}
            if body["answer"] == "always":
                self.set_asking(e["key"], 0)
            self.log_event("config", f"{e['client']}: " + {"send": "a request to the cloud was approved", "always": "a request to the cloud was approved, and it isn't asked about any more",
                                                           "local": "a request was answered locally instead of in the cloud"}[body["answer"]])
            return 200, {"ok": True}
        if isinstance(key, str) and body.get("again") is True:
            return (200, {"ok": True}) if self.asking.again(key) else (404, {"ok": False, "error": "This program is asked about already."})
        if isinstance(key, str) and isinstance(body.get("ask"), bool):
            rec = (self.state.view("approved") or {}).get(key)
            if not rec or not rec.get("cloud"):
                return 404, {"ok": False, "error": "Only an API key that is allowed the cloud can be asked about."}
            self.set_asking(key, asking_mod.TIMES if body["ask"] else 0)
            self.log_event("config", f"{rec.get('name')}: " + (f"the next {asking_mod.TIMES} requests to the cloud wait for an approval" if body["ask"] else "requests to the cloud aren't asked about"))
            return 200, {"ok": True}
        new = {k: body[k] for k in ("new", "minutes") if k in body}
        if not new or not isinstance(new.get("new", True), bool) or isinstance(new.get("minutes", 1), bool) or not isinstance(new.get("minutes", 1), int) or not 1 <= new.get("minutes", 1) <= asking_mod.LONGEST:
            return 400, {"ok": False, "error": f"new must be true or false, and minutes a whole number from 1 to {asking_mod.LONGEST}"}
        self.save_settings(lambda d: d.update(ask_first=dict(d.get("ask_first") or {}, **new)))
        return 200, {"ok": True}

    def _admin_firsts(self, method, body, query):
        """Words that left for the first time: the list, "I have looked at these", and always hiding one."""
        if self.firsts is None:
            return 409, {"ok": False, "error": _PRIVACY_ERROR or "PROXY_VAULT_KEY is not set"}
        if method == "GET":
            one = lambda k, d: (query.get(k) or [d])[0]  # noqa: E731
            show, limit = one("show", "names"), one("limit", "100")
            if show not in ("names", "words", "fields") or not limit.isdigit() or not 1 <= int(limit) <= 1000:
                return 400, {"ok": False, "error": "show must be names, words or fields, and limit 1 to 1000"}
            return 200, self.firsts.list(show, one("all", "0") == "1", one("find", "")[:100], int(limit))
        number = lambda k: body.get(k) if isinstance(body.get(k), int) and not isinstance(body.get(k), bool) else None  # noqa: E731
        if method == "POST" and number("seen") is not None:
            self.firsts.seen(number("seen"))
            return 200, {"ok": True}
        if method == "POST" and number("hide") is not None:
            e = self.firsts.get(body["hide"])
            if e is None:
                return 404, {"ok": False, "error": "This one is not in the list any more."}
            self._always_hide(e["text"], e["kind"] == "field")
            self.firsts.drop(e["no"])
            return 200, {"ok": True, "text": e["text"], "kind": e["kind"]}
        return 400, {"ok": False, "error": "give the number of an entry: hide or seen"}

    def _admin_trial(self, method, body, query):
        wrong = self.trial_problems()
        if self.trial is None:
            return (200, {"on": False, "local": False, "problems": wrong, "entries": []}) if method == "GET" else (409, {"ok": False, "error": "Trial mode needs: " + "; ".join(wrong)})
        if method == "GET":
            eid = (query.get("id") or [None])[0]
            if eid is not None:
                return 200, {"entries": self.trial.records.list(entry_id=eid) if str(eid).isdigit() else []}
            t = self.settings().get("trial") or {}
            return 200, {"on": self.trial_on(), "local": bool(t.get("local")), "problems": wrong, "waiting": self.trial.in_line(), "missed": self.trial.missed,
                         "days": trial_mod.DAYS, "summary": self.trial.records.summary(), "entries": self.trial.records.list(limit=50)}
        if method == "DELETE":
            self.trial.records.clear()
            if self.firsts is not None:
                self.firsts.forget_trial()
            self._touch("trial")
            self.log_event("config", "trial mode: records deleted")
            return 200, {"ok": True}
        if any(not isinstance(body[k], bool) for k in ("on", "local") if k in body) or not {"on", "local"} & set(body):
            return 400, {"ok": False, "error": "on and local must be true or false"}
        if body.get("on") and wrong:
            return 409, {"ok": False, "error": "Can't start trial mode: " + "; ".join(wrong)}

        def put(d):
            d["trial"] = dict(d.get("trial") or {}, **{k: body[k] for k in ("on", "local") if k in body})
            if body.get("on"):
                d["enabled"] = False                               # never both
        self.save_settings(put)
        if "on" in body:
            self.log_event("config", f"trial mode {'on: requests for cloud models are checked, nothing is sent' if body['on'] else 'off'}")
        return 200, {"ok": True}

    def _test_account(self, aid):
        acc = self.accounts.get(aid)
        if not acc:
            return {"ok": False, "error": "unknown account"}
        try:
            key = self.accounts.key_of(aid)
            if acc["provider"] == "claude_code":
                ok, why = claude_code.available()
                return {"ok": ok, "message": "claude is installed" if ok else why}
            bal = cloud.check_balance(acc["provider"], key, base_url=acc.get("base_url"))
            if bal is not None:
                self.accounts.mark(aid, "ok")
                return {"ok": True, "balance": bal}
            # no balance endpoint: a 1-token request to the cheapest model this provider offers
            cat = self.catalog()["models"]
            cands = sorted(((e.get("price") or {}).get("out") or 1e9, e["providers"][acc["provider"]])
                           for e in cat.values() if (e.get("providers") or {}).get(acc["provider"]))
            if not cands:
                return {"ok": False, "error": "no model in the price list is offered by this provider"}
            r = cloud.call(acc["provider"], key, cands[0][1], {"messages": [{"role": "user", "content": "Say ok"}],
                                                              "max_tokens": 5}, False, base_url=acc.get("base_url"))
            r.json()
            r.close()
            self.accounts.mark(aid, "ok")
            return {"ok": True, "message": f"answered with {cands[0][1]}"}
        except cloud.CloudError as e:
            self.accounts.mark(aid, e.kind, e.retry_after, str(e))
            return {"ok": False, "error": str(e), "kind": e.kind}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def metrics(self):
        rows = []
        try:
            rows.append(("cloud_ready", "1 when cloud requests can be served", [({}, 1 if self.ready() else 0)]))
            lim = self.budgets.list_limits()
            rows.append(("budget_used_ratio", "share of each budget limit used", [
                ({"limit": l.get("id"), "scope": l.get("scope"), "period": l.get("period")}, round((l.get("pct") or 0) / 100, 4))
                for l in lim]))
            if self.accounts:
                rows.append(("cloud_account_healthy", "1 when the account can take requests", [
                    ({"account": a.get("id"), "provider": a.get("provider")}, 1 if a.get("status") == "healthy" else 0)
                    for a in self.accounts.list()]))
        except Exception:  # noqa: BLE001
            pass
        return rows
