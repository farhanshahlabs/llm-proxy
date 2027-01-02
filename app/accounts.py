"""Cloud provider accounts for LocalLLMProxy: API keys kept encrypted, account health, and which account to try.

Stored in data_dir/cloud_accounts.json. API keys are sealed with secretbox (AES-256-GCM, the account id as associated
data, so a sealed key can't be moved to another account) and are never written in plain text. Everything the
dashboard or /api/state sees comes from `list()` / `get()`, which hold only a hint of the key ("…abcd").

Account status (what `mark()` does with the outcome of a request):
  ok          -> healthy: clears cooldowns, the failure count and an "empty" mark. With conv_id, the conversation
                 sticks to this account from now on (see choose()).
  rate_limit  -> cooldown for Retry-After seconds (30 s when the provider gives none, at most 1 hour), then healthy.
  quota       -> "empty" (prepaid balance or spending cap used up). Decision: the account is skipped for 6 hours, then
                 it may be tried again, but only after every healthy account (one cheap probe: a 402 costs nothing);
                 another quota error starts the next 6 hours. reset() (the Settings page, after a top-up) makes it
                 healthy at once. Kept across restarts.
  auth        -> "disabled" (key wrong or revoked). Never retried by itself: reset() or set_key() on the Settings
                 page. Kept across restarts.
  server / network -> circuit breaker: 3 failures in a row open it for 60 s ("broken"); afterwards the account may be
                 tried again ("half_open", after the healthy ones); one more failure opens it for another 60 s, a
                 success closes it. Several requests running at once may all probe a half-open account.
  bad_request -> nothing (the request itself is wrong and would fail on every account).
Cooldowns and breaker counts are kept in memory only; "empty" and "disabled" are saved.
"""

import os
import json
import re
import secrets
import threading
import time
from collections import OrderedDict

import keep
from budget import model_entry, price_for, price_known

COOLDOWN_DEFAULT = 30
COOLDOWN_MAX = 3600
BREAKER_FAILURES = 3
BREAKER_OPEN_SECONDS = 60
EMPTY_RECHECK_SECONDS = 6 * 3600
STICKY_MAX = 5000
KINDS = ("ok", "rate_limit", "quota", "auth", "server", "network", "bad_request")
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TOKENISH = re.compile(r"\b(?:sk|pk|rk|ak|key)[-_][A-Za-z0-9_\-*.]{6,}", re.IGNORECASE)


def _key_hint(key):
    return "…" + key[-4:] if len(key) >= 16 else "…"


class Accounts:
    """Cloud accounts. Thread-safe.

    box:          a secretbox.Box (None: accounts can be listed, but none can be added or used).
    budget_left:  optional callback(canonical_model, public_account_view) -> bool; False skips the account.
    spend_of:     optional callback(account_id) -> dict shown as "spend_period" in the public view.
    alert:        optional callback(key, title, text), called when an account becomes empty or disabled.
    changed:      optional callback(), called when something the Settings page shows is different.
    """

    def __init__(self, data_dir, box, budget_left=None, spend_of=None, alert=None, clock=time.time,
                 sticky_max=STICKY_MAX, changed=lambda: None):
        self.data_dir = data_dir
        self.changed = changed
        self.box = box
        self.budget_left = budget_left
        self.spend_of = spend_of
        self.alert = alert
        self.clock = clock
        self.sticky_max = sticky_max
        self.path = os.path.join(data_dir, "cloud_accounts.json")
        self._lock = threading.RLock()
        self._rt = {}                   # id -> {"cooldown_until", "fails", "open_until"} (memory only)
        self._sticky = OrderedDict()    # conv_id -> account id (bounded LRU)
        os.makedirs(data_dir, exist_ok=True)
        self._data = self._load()

    # ---- storage
    def _load(self):
        data, self.problem = keep.read(self.path)
        data = data or {}
        data.setdefault("version", 1)
        data.setdefault("accounts", [])
        data.setdefault("order", {})
        return data

    def _save(self):
        keep.write(self.path, self._data)
        self.changed()

    def _find(self, account_id):
        for a in self._data["accounts"]:
            if a["id"] == account_id:
                return a
        return None

    def _runtime(self, account_id):
        return self._rt.setdefault(account_id, {"cooldown_until": 0.0, "fails": 0, "open_until": 0.0})

    # ---- add / remove / edit
    def add(self, provider, label, api_key, base_url=None):
        """Add an account; returns its id. The key is sealed before it touches the disk."""
        if self.box is None:
            raise RuntimeError("encryption is not available, so API keys can't be stored (set PROXY_VAULT_KEY and "
                               "install the 'cryptography' package)")
        provider = str(provider or "").strip().lower()
        if not _PROVIDER_RE.match(provider):
            raise ValueError("unknown provider name")
        key = self._clean_key(api_key)
        label = str(label or provider).strip()[:80] or provider
        base_url = self._clean_url(base_url)
        with self._lock:
            account_id = "acc_" + secrets.token_hex(4)
            while self._find(account_id):
                account_id = "acc_" + secrets.token_hex(4)
            self._data["accounts"].append({
                "id": account_id, "provider": provider, "label": label, "base_url": base_url,
                "key": self.box.seal_text(key, aad=account_id.encode()), "key_hint": _key_hint(key),
                "enabled": True, "created": int(self.clock()), "status": "healthy", "status_reason": "",
                "status_since": int(self.clock()), "recheck_at": 0})
            self._save()
        return account_id

    @staticmethod
    def _clean_key(api_key):
        key = str(api_key or "").strip()
        if not key:
            raise ValueError("the API key is empty")
        if len(key) > 1000 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
            raise ValueError("the API key contains spaces or control characters")
        return key

    @staticmethod
    def _clean_url(base_url):
        url = str(base_url or "").strip()
        if not url:
            return None
        local = url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
        if not (url.startswith("https://") or local) or any(ch.isspace() for ch in url):
            raise ValueError("base_url must start with https:// (http:// only for 127.0.0.1)")
        return url.rstrip("/")

    def set_key(self, account_id, api_key):
        """Replace an account's key; a disabled account becomes healthy again."""
        key = self._clean_key(api_key)
        if self.box is None:
            raise RuntimeError("encryption is not available")
        with self._lock:
            a = self._need(account_id)
            a["key"] = self.box.seal_text(key, aad=account_id.encode())
            a["key_hint"] = _key_hint(key)
            self._set_status(a, "healthy", "")
            self._rt.pop(account_id, None)
            self._save()

    def remove(self, account_id):
        with self._lock:
            before = len(self._data["accounts"])
            self._data["accounts"] = [a for a in self._data["accounts"] if a["id"] != account_id]
            if len(self._data["accounts"]) == before:
                return False
            for model, ids in list(self._data["order"].items()):
                self._data["order"][model] = [i for i in ids if i != account_id]
            for conv in [c for c, i in self._sticky.items() if i == account_id]:
                del self._sticky[conv]
            self._rt.pop(account_id, None)
            self._save()
            return True

    def set_enabled(self, account_id, enabled):
        with self._lock:
            self._need(account_id)["enabled"] = bool(enabled)
            self._save()

    def set_trust(self, account_id, level):
        """"untrusted" (as every account starts), or "limited": the provider has promised to keep nothing. Never "trusted"."""
        if level not in ("untrusted", "limited"):
            raise ValueError("a cloud account can be untrusted or limited")
        with self._lock:
            self._need(account_id)["trust"] = level
            self._save()

    def set_label(self, account_id, label):
        with self._lock:
            a = self._need(account_id)
            a["label"] = str(label or a["provider"]).strip()[:80] or a["provider"]
            self._save()

    def set_order(self, model, ids):
        """Your order of accounts for one canonical model ("*" = the default for every model). Accounts not listed
        come after the listed ones, oldest first."""
        model = str(model or "*")
        with self._lock:
            known = {a["id"] for a in self._data["accounts"]}
            seen, clean = set(), []
            for i in ids or []:
                if i in known and i not in seen:
                    seen.add(i)
                    clean.append(i)
            self._data["order"][model] = clean
            self._save()

    def orders(self):
        with self._lock:
            return {m: list(ids) for m, ids in self._data["order"].items()}

    def reset(self, account_id):
        """Make an account healthy again (after a top-up or a fixed key): clears empty/disabled and cooldowns."""
        with self._lock:
            a = self._need(account_id)
            self._set_status(a, "healthy", "")
            self._rt.pop(account_id, None)
            self._save()

    def _need(self, account_id):
        a = self._find(account_id)
        if a is None:
            raise KeyError(f"no such account: {account_id}")
        return a

    # ---- keys
    def key_of(self, account_id):
        """The plain API key, only for the code that sends the request. Raises KeyError / ValueError / RuntimeError."""
        with self._lock:
            a = self._need(account_id)
            sealed = a["key"]
        if self.box is None:
            raise RuntimeError("encryption is not available, so stored API keys can't be read")
        try:
            return self.box.open_text(sealed, aad=account_id.encode())
        except ValueError as e:
            raise ValueError("cannot read the API key of this account (PROXY_VAULT_KEY changed?); enter the key again "
                             "on the Settings page") from e

    # ---- all of them, for a backup
    def raw(self):
        with self._lock:
            return json.loads(json.dumps(self._data))

    def with_keys(self):
        """(everything, with the keys as plain text, labels of the accounts whose key can't be read). Only for backup.py, which encrypts it."""
        data, unread = self.raw(), []
        for a in data["accounts"]:
            try:
                a["key"] = self.box.open_text(a["key"], aad=a["id"].encode())
            except ValueError:
                a["key"] = ""
                unread.append(a.get("label") or a["provider"])
        return data, unread

    def replace(self, data, sealed=False):
        """All accounts at once, as with_keys() gave them (sealed: as raw() did). Raises ValueError and changes nothing if one isn't sound."""
        new = {"version": 1, "accounts": [], "order": {str(m): [str(i) for i in ids] for m, ids in (data.get("order") or {}).items()}}
        for a in data.get("accounts") or []:
            a = dict(a)
            if not (isinstance(a.get("id"), str) and isinstance(a.get("key"), str) and _PROVIDER_RE.match(str(a.get("provider")))):
                raise ValueError("a cloud account in it is not complete")
            if not sealed:
                a["base_url"] = self._clean_url(a.get("base_url"))
                if not a["key"]:
                    a.update(enabled=False, status="disabled", status_reason="its key was not in the backup: enter it again")
                a["key"] = self.box.seal_text(a["key"], aad=a["id"].encode())
            new["accounts"].append(a)
        with self._lock:
            self._data = new
            self._rt.clear()
            self._sticky.clear()
            self._save()

    # ---- status
    def _set_status(self, a, status, reason, recheck_at=0):
        if a.get("status") != status:
            a["status_since"] = int(self.clock())
        a["status"] = status
        a["status_reason"] = reason
        a["recheck_at"] = recheck_at

    def _scrub(self, a, message):
        """An error message safe to show: never the key, nothing that looks like a key, at most 300 characters."""
        text = str(message or "")
        try:
            key = self.key_of(a["id"]) if self.box is not None else ""
        except Exception:  # noqa: BLE001
            key = ""
        if key:
            text = text.replace(key, "[key]")
        return _TOKENISH.sub("[redacted]", text)[:300]

    def mark(self, account_id, kind, retry_after=None, message=None, conv_id=None):
        """Record the outcome of a request on this account (kinds: ok, rate_limit, quota, auth, server, network,
        bad_request; see the module docstring). Returns False for an unknown (e.g. just removed) account."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind: {kind}")
        now = self.clock()
        notify = None
        with self._lock:
            a = self._find(account_id)
            if a is None:
                return False
            rt = self._runtime(account_id)
            reason = self._scrub(a, message) if message else ""
            changed = False
            if kind == "ok":
                rt.update(cooldown_until=0.0, fails=0, open_until=0.0)
                if a["status"] != "healthy":
                    self._set_status(a, "healthy", "")
                    changed = True
                if conv_id:
                    self.remember(conv_id, account_id)
            elif kind == "rate_limit":
                try:
                    wait = float(retry_after) if retry_after is not None else COOLDOWN_DEFAULT
                except (TypeError, ValueError):
                    wait = COOLDOWN_DEFAULT
                rt["cooldown_until"] = now + min(max(wait, 1.0), COOLDOWN_MAX)
                self.changed()
            elif kind == "quota":
                if a["status"] != "empty":
                    notify = ("empty", "Cloud account is empty",
                              f"{a['label']} ({a['provider']}): balance or spending cap used up. "
                              f"{reason or ''} It is skipped for now; top it up and press Reset.")
                self._set_status(a, "empty", reason or "balance or quota used up",
                                 recheck_at=int(now + EMPTY_RECHECK_SECONDS))
                changed = True
            elif kind == "auth":
                if a["status"] != "disabled":
                    notify = ("disabled", "Cloud account disabled",
                              f"{a['label']} ({a['provider']}): the provider rejected the API key. {reason or ''} "
                              f"Enter a new key on the Settings page.")
                self._set_status(a, "disabled", reason or "the API key was rejected")
                changed = True
            elif kind in ("server", "network"):
                rt["fails"] += 1
                if rt["fails"] >= BREAKER_FAILURES:
                    rt["open_until"] = now + BREAKER_OPEN_SECONDS
                    self.changed()
                    rt["reason"] = reason or f"{kind} errors"
            if changed:
                self._save()
        if notify and self.alert:
            try:
                self.alert(f"cloud_account:{account_id}:{notify[0]}", notify[1], " ".join(notify[2].split()))
            except Exception:  # noqa: BLE001 - alerts must never break a request
                pass
        return True

    def remember(self, conv_id, account_id):
        """Stick a conversation to an account (normally done by mark(id, "ok", conv_id=...))."""
        with self._lock:
            self._sticky[conv_id] = account_id
            self._sticky.move_to_end(conv_id)
            while len(self._sticky) > self.sticky_max:
                self._sticky.popitem(last=False)

    def _state(self, a, now):
        """(status, reason, until, rank): rank 0 = healthy, 1 = may be probed after the healthy ones, None = skip."""
        rt = self._rt.get(a["id"]) or {"cooldown_until": 0.0, "fails": 0, "open_until": 0.0}
        if a["status"] == "disabled":
            return "disabled", a.get("status_reason", ""), None, None
        if a["status"] == "empty":
            if now < a.get("recheck_at", 0):
                return "empty", a.get("status_reason", ""), a.get("recheck_at"), None
            return "empty_recheck", a.get("status_reason", ""), None, 1
        if rt["cooldown_until"] > now:
            return "cooldown", "rate limited", rt["cooldown_until"], None
        if rt["fails"] >= BREAKER_FAILURES:
            if rt["open_until"] > now:
                return "broken", rt.get("reason", ""), rt["open_until"], None
            return "half_open", rt.get("reason", ""), None, 1
        return "healthy", "", None, 0

    # ---- views
    def _public(self, a, now):
        status, reason, until, _ = self._state(a, now)
        default = self._data["order"].get("*") or []
        view = {"id": a["id"], "provider": a["provider"], "label": a["label"], "key_hint": a.get("key_hint", "…"),
                "base_url": a.get("base_url"), "status": status, "status_reason": reason,
                "status_since": a.get("status_since"), "cooldown_until": int(until) if until else None,
                "enabled": bool(a.get("enabled", True)), "trust": "limited" if a.get("trust") == "limited" else "untrusted", "order": default.index(a["id"]) if a["id"] in default else None,
                "created": a.get("created"), "spend_period": None}
        return view

    def _with_spend(self, view):
        if self.spend_of:
            try:
                view["spend_period"] = self.spend_of(view["id"])
            except Exception:  # noqa: BLE001 - spend is informational
                view["spend_period"] = None
        return view

    def list(self):
        """Public views of all accounts (never the key), in your default order, then oldest first."""
        now = self.clock()
        with self._lock:
            default = self._data["order"].get("*") or []
            accounts = sorted(enumerate(self._data["accounts"]),
                              key=lambda p: (default.index(p[1]["id"]) if p[1]["id"] in default else len(default),
                                             p[0]))
            views = [self._public(a, now) for _, a in accounts]
        return [self._with_spend(v) for v in views]

    def get(self, account_id):
        with self._lock:
            a = self._find(account_id)
            view = self._public(a, self.clock()) if a else None
        return self._with_spend(view) if view else None

    # ---- choosing
    def choose(self, canonical_model, models_catalog, conv_id=None, exclude=()):
        """Account ids to try for this model, best first. Only enabled accounts whose provider offers this canonical
        model (never a different model), with budget left (callback), not cooling down / empty / disabled / broken.
        Order: healthy before probe-able ones, then the cheapest price at that provider, then your order for this
        model (set_order), then your default order, then oldest first. A conversation's account (the last one that
        answered it) goes first while it is healthy, so the provider's prompt cache keeps working."""
        entry = model_entry(models_catalog, canonical_model)
        if not entry:
            return []
        providers = entry.get("providers") or {}
        now = self.clock()
        exclude = set(exclude or ())
        with self._lock:
            model_order = self._data["order"].get(canonical_model) or []
            default = self._data["order"].get("*") or []
            cands = []
            for idx, a in enumerate(self._data["accounts"]):
                if not a.get("enabled", True) or a["id"] in exclude or a["provider"] not in providers:
                    continue
                _, _, _, rank = self._state(a, now)
                if rank is None:
                    continue
                price = price_for(models_catalog, canonical_model, a["provider"])
                cost = float(price["in"]) + float(price["out"]) if price_known(price) else float("inf")
                cands.append((rank, cost,
                              model_order.index(a["id"]) if a["id"] in model_order else len(model_order),
                              default.index(a["id"]) if a["id"] in default else len(default),
                              idx, a["id"], self._public(a, now)))
            sticky = self._sticky.get(conv_id) if conv_id else None
            if sticky is not None:
                self._sticky.move_to_end(conv_id)
        if self.budget_left:
            kept = []
            for c in cands:
                try:
                    ok = self.budget_left(canonical_model, c[6])
                except Exception:  # noqa: BLE001 - fail closed: no budget answer, no cloud spend
                    ok = False
                if ok:
                    kept.append(c)
            cands = kept
        cands.sort(key=lambda c: c[:5])
        ids = [c[5] for c in cands]
        if sticky is not None and any(c[5] == sticky and c[0] == 0 for c in cands):
            ids.remove(sticky)
            ids.insert(0, sticky)
        return ids
