#!/usr/bin/env python3
"""LocalLLMProxy: one OpenAI-compatible endpoint in front of several machines that serve local models.

Run it on a small always-on machine; run LocalLLMServer (or any OpenAI-compatible server) on the machines
with the models. The proxy:

- checks every machine every few seconds (GET /admin/info on LocalLLMServer, else /v1/models) and learns
  which models each one has, which is loaded, which small models are always resident, whether it can only
  run one request at a time, and how busy it is; it remembers what an offline machine had;
- maps *categories* (chat, fast, quick, best, background, ...) to an ordered list of models, each with a
  priority; plain model names and aliases still work;
- schedules requests by priority (scheduler.py): chat first, background work only while a machine is idle,
  urgent requests go to the next machine instead of waiting, and background work steps aside only when an
  urgent request has nowhere else to go;
- identifies callers by a tag (X-Client header, the API key, or the OpenAI "user" field) and by their real IP
  (X-Forwarded-For when behind Docker/a reverse proxy), with optional limits per tag;
- skips a machine for a while after repeated failures (circuit breaker), sends alerts (alerts.py);
- logs every request and serves a dashboard (/dashboard) and a chat page (/).

Standard library only (Python 3.9+). Settings: config/config.json in the project folder (or the file named by
LLM_PROXY_CONFIG) and LLM_PROXY_* environment variables; changes made on the dashboard are saved in state.json.
The same code runs installed directly (install.sh) and in Docker (Dockerfile).
"""

import collections
import hashlib
import hmac
import http.client
import ipaddress
import json
import secrets
import os
import re
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import store as store_mod  # noqa: E402
import scheduler as sched_mod  # noqa: E402
import alerts as alerts_mod  # noqa: E402
import reasoning  # noqa: E402  (reasoning levels mapped onto what a model accepts; shared with LocalLLMServer)
import pdfparts  # noqa: E402  (PDF content parts -> page images for vision models)
import cloudroute  # noqa: E402  (cloud models behind the privacy gatekeeper)

VERSION = "4.0.1"
STARTED = time.time()


def _config_path():
    """LLM_PROXY_CONFIG, else <project>/config/config.json; config.json files of the old layouts still work."""
    if os.environ.get("LLM_PROXY_CONFIG"):
        return os.environ["LLM_PROXY_CONFIG"]
    root = os.path.dirname(HERE)
    for p in (os.path.join(root, "config", "config.json"), os.path.join(root, "config.json"),
              os.path.join(HERE, "config.json")):
        if os.path.exists(p):
            return p
    return os.path.join(root, "config", "config.json")


def _load_config():
    path = _config_path()
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        sys.stderr.write(f"WARNING: could not read {path}: {e}; using defaults\n")
        return {}


CONFIG = _load_config()
# The vault key may also live in config.json ("vault_key") for direct installs without an environment file.
if CONFIG.get("vault_key") and not (os.environ.get("PROXY_VAULT_KEY") or os.environ.get("LLM_PROXY_VAULT_KEY")):
    os.environ["PROXY_VAULT_KEY"] = str(CONFIG["vault_key"])


def _env(name, default, cast=str):
    v = os.environ.get("LLM_PROXY_" + name)
    if v in (None, ""):
        v = CONFIG.get(name.lower())
    return cast(v) if v not in (None, "") else default


def _default_data_dir():
    if sys.platform == "darwin":
        return "~/Library/Application Support/LocalLLMProxy"
    return os.path.join(os.environ.get("XDG_DATA_HOME", "~/.local/share"), "localllmproxy")


LISTEN_HOST = _env("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = _env("LISTEN_PORT", 8000, int)
DATA_DIR = os.path.expanduser(_env("DATA_DIR", _default_data_dir()))
HEALTH_INTERVAL = _env("HEALTH_INTERVAL", 10, float)     # seconds between machine checks
CONNECT_TIMEOUT = _env("CONNECT_TIMEOUT", 3, float)      # an offline machine is detected this fast
# A machine that connects but answers its health check slowly is usually just busy (a single-stream Mac reading a long
# prompt), not offline: allow HEALTH_TIMEOUT seconds for the answer and HEALTH_MISSES slow answers in a row before
# calling it offline. A refused connection (server not running) counts at once.
HEALTH_TIMEOUT = _env("HEALTH_TIMEOUT", 10, float)
HEALTH_MISSES = _env("HEALTH_MISSES", 3, int)
READ_TIMEOUT = _env("READ_TIMEOUT", 2700, float)         # a reply may take long (big prompts on slow machines)
# 1 (default): among online machines, one that already has the requested model loaded goes before one that would
# have to switch models (switching evicts its current model and is refused while it's busy). 0: strict machine order.
PREFER_LOADED = _env("PREFER_LOADED", 1, int)
NAME = _env("NAME", socket.gethostname().split(".")[0])
# Scheduling
BACKGROUND_IDLE_SECONDS = _env("BACKGROUND_IDLE_SECONDS", 60, float)   # longest idle time background waits for...
BACKGROUND_ACTIVITY_WINDOW = _env("BACKGROUND_ACTIVITY_WINDOW", 300, float)  # ...scaled by requests in this window
BACKGROUND_BUSY_REQUESTS = _env("BACKGROUND_BUSY_REQUESTS", 4, int)   # this many there => full wait (0 = always full)
BACKGROUND_MAX_WAIT = _env("BACKGROUND_MAX_WAIT", 6 * 3600, float)     # background request gives up after this
BACKGROUND_AGING_START = _env("BACKGROUND_AGING_START", 300, float)    # background waited this long => priority rises
BACKGROUND_AGING_FULL = _env("BACKGROUND_AGING_FULL", 600, float)      # ...until it ranks as "normal" (0 = no aging)
QUEUE_MAX_WAIT = _env("QUEUE_MAX_WAIT", 1800, float)                  # other requests give up after this in line
QUEUE_TIMEOUT_STATUS = _env("QUEUE_TIMEOUT_STATUS", 503, int)         # HTTP status then (e.g. 422 for clients that
                                                                      # retry every 5xx and ignore x-should-retry)
BUSY_RETRY_SECONDS = _env("BUSY_RETRY_SECONDS", 2, float)             # machine said "busy": try it again after
KEEPALIVE_SECONDS = _env("KEEPALIVE_SECONDS", 15, float)              # SSE comment while a streamed request waits
RESIDENT_CONCURRENCY = _env("RESIDENT_CONCURRENCY", 4, int)           # parallel requests to an always-loaded small model
# Admin key: when set, changing settings needs it (the dashboard stays readable), and only API keys the admin
# approved get normal access. Everyone else - unapproved keys, untagged callers (named by their IP) - is low
# priority: their waiting time counts UNAPPROVED_WEIGHT (half), and optionally they are never more urgent than
# UNAPPROVED_PRIORITY ("background" = lowest; empty = off). Without an admin key only untagged callers are low.
ADMIN_KEY = _env("ADMIN_KEY", "")
LOW_WEIGHT = _env("UNAPPROVED_WEIGHT", _env("UNTAGGED_WEIGHT", 0.5, float), float)
LOW_PRIORITY = _env("UNAPPROVED_PRIORITY", "") or _env("UNTAGGED_PRIORITY", "")
_SESSION = hmac.new(ADMIN_KEY.encode(), b"llmproxy-admin-session-v1", hashlib.sha256).hexdigest() if ADMIN_KEY else ""
# Prompt-cache affinity (see scheduler.py): long requests whose conversation a machine served recently count as
# having waited this much longer; how many conversations per machine count as "warm"; what counts as long.
CACHE_AFFINITY_SECONDS = _env("CACHE_AFFINITY_SECONDS", 60, float)
CACHE_CONVERSATIONS = _env("CACHE_CONVERSATIONS", 2, int)
CACHE_MIN_TOKENS = _env("CACHE_MIN_TOKENS", 8000, int)
# Models too small to use tools: requests to them are sent without "tools" (they'd echo the definitions as JSON).
STRIP_TOOLS_MODELS = set(CONFIG.get("strip_tools_models") or
                         [m for m in os.environ.get("LLM_PROXY_STRIP_TOOLS_MODELS", "").split(",") if m])
CIRCUIT_FAILURES = _env("CIRCUIT_FAILURES", 3, int)                   # consecutive failures => skip the machine...
CIRCUIT_COOLDOWN = _env("CIRCUIT_COOLDOWN", 60, float)                # ...for this long
# Reverse proxies whose X-Forwarded-For is believed (comma-separated addresses or networks). Default: this machine
# only. Don't list Docker Desktop's gateway: every client reaches a container through it, so all could fake an IP.
TRUSTED_PROXIES = []
for _n in (_env("TRUSTED_PROXIES", "127.0.0.1/32,::1/128") if not isinstance(
        CONFIG.get("trusted_proxies"), list) else ",".join(CONFIG["trusted_proxies"])).split(","):
    try:
        TRUSTED_PROXIES.append(ipaddress.ip_network(_n.strip(), strict=False))
    except ValueError:
        pass
os.makedirs(DATA_DIR, exist_ok=True)
STATE_PATH = os.path.join(DATA_DIR, "state.json")
store = store_mod.Store(os.path.join(DATA_DIR, "requests.db"))

# Upstream answers that mean "not here, try the next machine" (nothing has been sent to the client yet).
RETRY_STATUSES = {408, 409, 429, 500, 502, 503, 504}
BUSY_STATUSES = {409, 429}            # transient: same machine may work in a moment
RETRY_CODES = {"model_not_downloaded", "model_disabled", "images_not_supported", "model_not_found"}
_TOKEN_RE = re.compile(rb'"(?:content|reasoning|reasoning_content)"\s*:\s*"[^"]')
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:+-]{0,47}$")
_WEIGHT_RE = re.compile(r"^(.+?)-(\d{1,2}(?:\.\d{1,2})?)x$", re.I)   # "MacM5Pro-2x" -> ("MacM5Pro", 2.0)
# Request fields that ask for thinking/reasoning. A model that rejects them gets the request again without them.
_THINKING_FIELDS = ("reasoning_effort", "reasoning", "enable_thinking", "thinking", "think", "thinking_budget",
                    "include_reasoning", "reasoning_format")
# API keys clients send when "any key works": not a tag.
_PLACEHOLDER_KEYS = {"none", "null", "empty", "dummy", "x", "xx", "xxx", "key", "apikey", "api-key", "token",
                     "sk-no-key", "sk-no-key-required", "no-key", "not-needed", "notneeded", "lm-studio", "ollama",
                     "local", "sk-local", "sk-1234", "sk-xxx", "changeme", "test", "openai", "anything", "secret"}

# Category defaults for a fresh install ("default" = the default model chain). config.json "categories" replaces them.
DEFAULT_CATEGORIES = {
    "chat": {"models": ["default"], "priority": 0, "description": "Chat apps: answered first; goes to the next machine instead of waiting"},
    "fast": {"models": ["default"], "priority": 1, "description": "Quick answers from a fast model"},
    "quick": {"models": ["default"], "priority": 1, "description": "Tiny decisions (yes/no, classify, extract) on an always-loaded small model"},
    "best": {"models": ["default"], "priority": 2, "description": "Best quality; may wait its turn"},
    "background": {"models": ["default"], "priority": 3, "description": "Scheduled work: runs only while the machine is idle; waits as long as needed"},
}
# Example cloud prices in USD per 1M tokens (input, output), editable on the dashboard. List prices as published in
# 2025; check the providers' current pricing pages and adjust.
DEFAULT_PRICE_LIST = {
    "GPT-4.1": {"in": 2.00, "out": 8.00},
    "GPT-4.1 mini": {"in": 0.40, "out": 1.60},
    "GPT-4o mini": {"in": 0.15, "out": 0.60},
    "Gemini 2.5 Pro": {"in": 1.25, "out": 10.00},
    "Gemini 2.5 Flash": {"in": 0.30, "out": 2.50},
    "DeepSeek V3 (API)": {"in": 0.27, "out": 1.10},
}


def _allow_switch(v):
    """A category may make machines switch models: False, True (any machine) or a list of machine ids."""
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if x] or False
    return bool(v)


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "machine"


# ============================================================================ state
class State:
    """Routing settings, persisted in state.json (edited from the dashboard)."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self._views = {}
        self._dirty = False
        self.version = 0
        self.data = {"backends": {}, "routes": {}, "default_chain": [], "aliases": {}, "disabled_models": [],
                     "known_models": {}, "_seeded_disabled": [], "_seeded_categories": [], "categories": None, "tags": {}, "pricing": {},
                     "price_list": None, "compare": None, "alerts": {}, "approved": {}, "pending": {}, "overrides": {}, "cloud": {}}
        try:
            with open(path) as f:
                loaded = json.load(f)
            for k in self.data:
                if k in loaded:
                    self.data[k] = loaded[k]
        except (OSError, ValueError):
            pass
        # Machines / routing listed in config.json are added on first start (the dashboard owns them after that).
        changed = False
        for b in CONFIG.get("backends") or []:
            bid = b.get("id") or _slug(b.get("name") or b.get("url"))
            if bid not in self.data["backends"] and b.get("url"):
                self.data["backends"][bid] = {"name": b.get("name") or bid, "url": b["url"].rstrip("/"),
                                              "enabled": b.get("enabled", True),
                                              "concurrency": int(b.get("concurrency") or 0)}
                if b.get("api_key"):
                    self.data["backends"][bid]["api_key"] = b["api_key"]
                changed = True
        for key in ("routes", "aliases", "tags", "pricing"):
            for k, v in (CONFIG.get(key) or {}).items():
                if k not in self.data[key]:
                    self.data[key][k] = v
                    changed = True
        for mid in CONFIG.get("disabled_models") or []:
            if mid not in self.data["disabled_models"] and mid not in self.data.get("_seeded_disabled", []):
                self.data["disabled_models"].append(mid)
                self.data.setdefault("_seeded_disabled", []).append(mid)  # re-enabling on the dashboard sticks
                changed = True
        if not self.data["default_chain"] and CONFIG.get("default_chain"):
            self.data["default_chain"] = list(CONFIG["default_chain"])
            changed = True
        if self.data["categories"] is None:
            cats = json.loads(json.dumps(CONFIG.get("categories") or DEFAULT_CATEGORIES))
            self.data["categories"] = {k.lower(): self._norm_cat(v) for k, v in cats.items()}
            self.data["_seeded_categories"] = sorted(self.data["categories"])
            # An alias with a category's name is replaced by the category (first start of version 2).
            for name in list(self.data["aliases"]):
                if name.lower() in self.data["categories"]:
                    self.data["aliases"].pop(name)
            changed = True
        else:
            # A category that is new in config.json (e.g. "translate" added later) is added once; one deleted on the
            # dashboard stays deleted, and the dashboard's edits to existing ones are kept.
            seeded = set(self.data.get("_seeded_categories") or self.data["categories"])
            for k, v in (CONFIG.get("categories") or {}).items():
                k = k.lower()
                if k not in self.data["categories"] and k not in seeded:
                    self.data["categories"][k] = self._norm_cat(v)
                    self.data["aliases"].pop(k, None)
                    changed = True
                seeded.add(k)
            if sorted(seeded) != self.data.get("_seeded_categories"):
                self.data["_seeded_categories"] = sorted(seeded)
                changed = True
        if self.data["price_list"] is None:
            self.data["price_list"] = dict(CONFIG.get("price_list") or DEFAULT_PRICE_LIST)
            changed = True
        if self.data["compare"] is None:
            self.data["compare"] = list(CONFIG.get("compare") or list(self.data["price_list"])[:3])
            changed = True
        if not self.data["alerts"] and CONFIG.get("alerts"):
            self.data["alerts"] = dict(CONFIG["alerts"])
            changed = True
        if changed:
            self.save()

    @staticmethod
    def _norm_cat(v):
        if isinstance(v, str):
            v = {"models": [v]}
        models = v.get("models") or ([v["model"]] if v.get("model") else [])
        prio = sched_mod.parse_priority(v.get("priority", 2))
        return {"models": [m for m in models if m], "priority": 2 if prio is None else prio,
                "description": v.get("description") or "", "allow_switch": _allow_switch(v.get("allow_switch", False))}

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)
            self._dirty = False

    def get(self, key):
        """A private deep copy (safe to change)."""
        with self.lock:
            return json.loads(json.dumps(self.data[key]))

    def view(self, key):
        """The current value, shared and READ-ONLY (never change it). Cheap: the hot paths (routing, scheduling)
        read settings thousands of times a second with many machines and clients; copying each time does not scale."""
        v = self._views.get(key)
        if v is None:
            with self.lock:
                v = self._views.get(key)
                if v is None:
                    v = json.loads(json.dumps(self.data[key]))
                    self._views[key] = v
        return v

    def update(self, fn, defer=False):
        """Change settings. defer=True (frequent, unimportant changes such as a newly seen client): written to
        disk by the saver thread within a few seconds instead of now."""
        with self.lock:
            fn(self.data)
            self._views = {}
            self.version += 1
            if defer:
                self._dirty = True
            else:
                self.save()

    def flush_loop(self):
        while True:
            time.sleep(5)
            if self._dirty:
                try:
                    self.save()
                except OSError as e:
                    sys.stderr.write(f"could not save state: {e}\n")


# ============================================================================ machines
class Machine:
    """Live view of one backend machine."""

    def __init__(self, bid):
        self.id = bid
        self.online = None          # None = not checked yet
        self.kind = None            # "localllmserver" | "openai"
        self.state = None           # LocalLLMServer: ready | starting | stopped
        self.loaded = None
        self.resident = []          # small models always loaded beside the main one
        self.single_stream = False  # serves one request at a time (e.g. speculative decoding)
        self.models = []            # [{"id", "vision"}]
        self.info = {}
        self.latency_ms = None
        self.error = None
        self.checked_at = 0
        self.changed_at = time.time()
        self.in_flight = 0
        self.fail_streak = 0
        self.open_until = 0.0       # circuit breaker: skipped until then
        self.speed = {}             # measured {"decode_tps", "ttft_ms", "samples"}
        self.misses = 0             # slow health checks in a row
        self.offline_since = 0.0
        self.busy_until = 0.0       # it answered "busy" with fewer requests running than we thought it takes...
        self.busy_cap = 0           # ...so until busy_until it gets at most this many


class Fleet:
    def __init__(self, state):
        self.state = state
        self.lock = threading.RLock()
        self.machines = {}
        self._wake = threading.Event()
        self._speeds_at = 0
        self.version = 0             # bumped when a machine's models or reachability change (routing caches)
        self._models_cache = (None, None)

    def machine(self, bid):
        with self.lock:
            if bid not in self.machines:
                self.machines[bid] = Machine(bid)
            return self.machines[bid]

    # ------------------------------------------------------------------ health
    def _get_json(self, url, timeout, headers=None):
        u = urlparse(url)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=CONNECT_TIMEOUT)
        try:
            conn.connect()
            conn.sock.settimeout(timeout)
            conn.request("GET", u.path or "/", headers=headers or {})
            r = conn.getresponse()
            body = r.read()
            return r.status, (json.loads(body) if body else None)
        finally:
            conn.close()

    def check(self, bid):
        b = self.state.view("backends").get(bid)
        if not b:
            return
        m = self.machine(bid)
        t0 = time.time()
        online, kind, info, models, error, refused = False, None, {}, [], None, False
        hdrs = {"Authorization": "Bearer " + b["api_key"]} if b.get("api_key") else None
        try:
            try:  # LocalLLMServer tells us everything in one call
                status, data = self._get_json(b["url"] + "/admin/info", HEALTH_TIMEOUT, hdrs)
            except ValueError:  # answered, but not with JSON: some other kind of server
                status, data = None, None
            if status == 200 and isinstance(data, dict) and data.get("server") == "LocalLLMServer":
                online, kind, info = True, "localllmserver", data
                models = [{"id": x["id"], "vision": bool(x.get("vision")), "efforts": x.get("reasoning_efforts"),
                           "reasoning": x.get("reasoning")} for x in data.get("models") or []]
            else:  # any OpenAI-compatible server
                status, data = self._get_json(b["url"] + "/v1/models", HEALTH_TIMEOUT, hdrs)
                if status == 200 and isinstance(data, dict):
                    online, kind = True, "openai"
                    models = [{"id": x["id"], "vision": "vision" in (x.get("capabilities") or []),
                               "efforts": x.get("reasoning_efforts"), "reasoning": x.get("reasoning")}
                              for x in data.get("data") or [] if x.get("id")]
                else:
                    error = f"HTTP {status} from /v1/models"
        except (OSError, http.client.HTTPException, ValueError) as e:
            error = str(e) or e.__class__.__name__
            refused = isinstance(e, (ConnectionRefusedError, socket.gaierror))
        was = m.online
        now_t = time.time()
        with self.lock:
            if online:
                m.misses = 0
                if not was and m.open_until <= now_t:
                    m.fail_streak = 0  # back after an outage: a single failure later must not trip the breaker
            elif was and not refused:
                m.misses += 1
                if m.misses < HEALTH_MISSES:
                    m.error, m.checked_at = f"slow health check ({error}); {m.misses} of {HEALTH_MISSES}", now_t
                    return  # probably just busy: keep it online (and keep its cache memory) for now
            if not online and was:
                m.offline_since = now_t
            back_after = (now_t - m.offline_since) if (online and not was and m.offline_since) else 0
            m.online, m.error, m.checked_at = online, error, now_t
            m.latency_ms = int((time.time() - t0) * 1000) if online else None
            cache_gone = False
            if online and (m.models != models or not was):
                self.version += 1
            if online:
                new_state = info.get("state") if kind == "localllmserver" else "ready"
                # another model, or a restart: its prompt cache is gone
                cache_gone = (m.loaded != info.get("loaded") or (m.state == "ready" and new_state != "ready")
                              or back_after > 60)  # away for a while: it may have restarted
                m.kind, m.info, m.models = kind, info, models
                m.state = new_state
                m.loaded = info.get("loaded")
                m.resident = list(info.get("resident") or [])
                m.single_stream = bool(info.get("single_stream"))
            if was != online:
                m.changed_at = time.time()
        if cache_gone:
            sched.forget(bid)  # outside fleet.lock (the scheduler calls into the fleet while holding its own lock)
        if online:
            ids = sorted(x["id"] for x in models)
            if self.state.view("known_models").get(bid) != ids:  # remembered while the machine is offline
                self.state.update(lambda d: d["known_models"].__setitem__(bid, ids), defer=True)
            # Work that didn't come through us (other clients calling the machine directly) keeps it "busy" for
            # the background rule.
            if (info.get("in_flight") or 0) + (info.get("queued") or 0) > sched.running_on(bid):
                sched.note_activity(bid)
            sched.wake()
        if was is not None and was != online:
            name = b.get("name") or bid
            store.log_event("online" if online else "offline",
                            f"{name} is {'back online' if online else 'offline'}" + ("" if online else f" ({error})"))
            on_machine_change(bid, name, online, error)

    def mark_failed(self, bid, error, hard=True):
        """A request to the machine failed. hard: unreachable (marks it offline); else e.g. a 5xx."""
        m = self.machine(bid)
        name = self.state.get("backends").get(bid, {}).get("name", bid)
        with self.lock:
            was = m.online
            m.fail_streak += 1
            tripped = m.fail_streak >= CIRCUIT_FAILURES and m.open_until < time.time()
            if tripped:
                m.open_until = time.time() + CIRCUIT_COOLDOWN
            if hard:
                m.online, m.error = False, error
                if was:
                    m.changed_at = time.time()
        if hard and was:
            store.log_event("offline", f"{name} stopped answering ({error})")
            on_machine_change(bid, name, False, error)
        if tripped:
            store.log_event("circuit", f"{name}: {m.fail_streak} failures in a row; skipped for {int(CIRCUIT_COOLDOWN)} s")
        self._wake.set()  # re-check soon

    def note_busy(self, bid, retry_after=None):
        """The machine answered 409/429 although the proxy had free room there: it takes fewer requests than
        assumed (e.g. its concurrency is set lower). Use what it was running as its limit for 10 minutes."""
        m = self.machine(bid)
        running = sched.running_on(bid)  # includes the request that was just refused
        with self.lock:
            m.busy_cap = max(1, running - 1)
            m.busy_until = time.time() + 600
        try:
            ra = float(retry_after) if retry_after else 0.0
        except ValueError:
            ra = 0.0
        return min(ra, 60.0)

    def mark_ok(self, bid):
        m = self.machine(bid)
        with self.lock:
            m.fail_streak, m.open_until = 0, 0.0

    def check_all(self):
        # Paused machines aren't checked (with dozens of machines that adds up); they are checked again when resumed.
        threads = [threading.Thread(target=self.check, args=(bid,), daemon=True)
                   for bid, b in self.state.view("backends").items() if b.get("enabled", True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(CONNECT_TIMEOUT + 6)
        if time.time() - self._speeds_at > 60:
            self._speeds_at = time.time()
            try:
                speeds = store.machine_speeds()
                for bid, b in self.state.view("backends").items():
                    self.machine(bid).speed = speeds.get(bid) or speeds.get(b.get("name") or bid, {})
            except Exception:  # noqa: BLE001
                pass

    def loop(self):
        while True:
            try:
                self.check_all()
            except Exception as e:  # the checker must never die
                sys.stderr.write(f"health check error: {e!r}\n")
            self._wake.wait(HEALTH_INTERVAL)
            self._wake.clear()

    # ------------------------------------------------------------------ routing
    def models_of(self, bid):
        """Model ids a machine serves: live list if online, else what it had when last seen."""
        m = self.machine(bid)
        if m.online:
            return [x["id"] for x in m.models]
        return self.state.view("known_models").get(bid, [])

    def all_models(self):
        """{model id: [machine ids that have it, in the configured order]}. Machines without a configured order
        come after, fastest measured first. Cached until the settings or a machine's model list change (READ-ONLY)."""
        key = (self.state.version, self.version)
        k, v = self._models_cache
        if k == key:
            return v
        v = self._all_models()
        self._models_cache = (key, v)
        return v

    def _all_models(self):
        backends, routes = self.state.view("backends"), self.state.view("routes")
        have = {}
        for bid in backends:
            for mid in self.models_of(bid):
                have.setdefault(mid, []).append(bid)
        out = {}
        for mid, bids in have.items():
            order = [b for b in routes.get(mid, []) if b in bids]
            rest = sorted((b for b in bids if b not in order), key=lambda b: -(self.machine(b).speed.get("decode_tps") or 0))
            out[mid] = order + rest
        for mid, order in routes.items():  # routed models nobody currently reports keep their order
            out.setdefault(mid, [b for b in order if b in backends])
        return out

    def vision(self, model):
        for bid in self.state.view("backends"):
            m = self.machine(bid)
            if any(x["id"] == model and x["vision"] for x in m.models):
                return True
        return False

    def text_only(self, model, bid):
        """True when machine `bid` is known to serve `model` without image support (LocalLLMServer says so);
        False when it can see images or we can't tell (other servers don't report it)."""
        m = self.machine(bid)
        if m.kind != "localllmserver":
            return False
        return any(x["id"] == model and not x["vision"] for x in m.models)

    def context_of(self, bid):
        """Longest prompt (tokens) machine `bid` accepts, if it reports one (LocalLLMServer), else None."""
        info = self.machine(bid).info or {}
        v = info.get("max_context_tokens")
        return int(v) if isinstance(v, (int, float)) and v > 0 else None

    def model_meta(self, model):
        """{"context_length", "vision", "reasoning_efforts", "reasoning"} for /v1/models, from the machines that
        serve it. "reasoning" is OpenRouter's {supported_efforts, default_effort, ...} as the machine reports it."""
        ctx, vision, efforts, think = [], False, None, None
        for bid in self.all_models().get(model, []):
            m = self.machine(bid)
            for x in m.models:
                if x["id"] == model:
                    vision = vision or bool(x["vision"])
                    efforts = efforts or x.get("efforts")
                    think = think or (x.get("reasoning") if isinstance(x.get("reasoning"), dict) else None)
            c = self.context_of(bid)
            if c:
                ctx.append(c)
        return {"context_length": max(ctx) if ctx else None, "vision": vision, "reasoning_efforts": efforts,
                "reasoning": think}

    def category(self, name):
        """(category name, settings) if `name` is a category, else (None, None)."""
        n = (name or "").strip().lower()
        cats = self.state.view("categories") or {}
        return (n, cats[n]) if n in cats else (None, None)

    def resolve(self, name):
        name = (name or "").strip()
        aliases = {k.lower(): v for k, v in self.state.view("aliases").items()}
        return aliases.get(name.lower(), name)

    def _default_chain(self):
        chain = [self.resolve(x) for x in self.state.view("default_chain") if x]
        if not chain:
            chain = sorted(self.all_models())[:1]
        return chain

    def chain_for(self, requested):
        """(models to try in order, is_default, category name or None, category settings or None)."""
        cname, cat = self.category(requested)
        if cat:
            chain = []
            for m in cat["models"]:
                for x in (self._default_chain() if m.lower() == "default" else [self.resolve(m)]):
                    if x not in chain:
                        chain.append(x)
            return chain, False, cname, cat
        name = self.resolve(requested)
        if name and name.lower() != "default":
            return [name], False, None, None
        return self._default_chain(), True, None, None

    def candidates(self, requested):
        """[candidate dict] in the order to try, and the model chain.

        A candidate is {"model", "bid", "slot", "online", "now"}. For each model (in chain order): first the
        machines that can answer right away (online, ready, and - with PREFER_LOADED - running that model, or
        holding it as a resident small model), then the other reachable ones (they would have to load or switch
        models), each group in the model's machine order. Machines believed offline, or skipped after repeated
        failures, come last of all, in case they are back before the health check noticed.
        For a category (unless it has allow_switch), machines that would have to switch models are left out when
        a machine that runs another model: a "fast" request must not evict the big model."""
        chain, _, _, cat = self.chain_for(requested)
        disabled = set(self.state.view("disabled_models"))
        backends = self.state.view("backends")
        models = self.all_models()
        now_t = time.time()
        ordered, offline = [], []
        for mid in chain:
            if mid in disabled:
                continue
            now, later = [], []
            for bid in models.get(mid, []):
                if not backends.get(bid, {}).get("enabled", True):
                    continue
                m = self.machine(bid)
                resident = mid in (m.resident or [])
                c = {"model": mid, "bid": bid, "slot": (bid, "r:" + mid) if resident else (bid, "main"),
                     "online": bool(m.online) and m.open_until <= now_t, "now": False}
                if m.online is False or m.open_until > now_t:
                    offline.append(c)
                elif resident or (m.online and m.state == "ready" and (not PREFER_LOADED or m.kind != "localllmserver"
                                                                        or m.loaded == mid)):
                    c["now"] = True
                    now.append(c)
                else:
                    later.append(c)
            ordered += now + later
        allow = cat.get("allow_switch") if cat else True
        if cat and allow is not True:
            # Never make a LocalLLMServer unload the model it is running: only machines that answer without
            # switching, have nothing loaded, or are listed in the category's allow_switch.
            def keeps_model(c):
                m = self.machine(c["bid"])
                return (c["now"] or c["slot"][1] != "main" or m.kind != "localllmserver" or not m.loaded
                        or m.loaded == c["model"] or (isinstance(allow, list) and c["bid"] in allow))
            ordered = [c for c in ordered if keeps_model(c)]
            offline = [c for c in offline if keeps_model(c)]
        return ordered + offline, chain

    def capacity(self, slot):
        bid, kind = slot
        if kind != "main":
            return RESIDENT_CONCURRENCY
        b = self.state.view("backends").get(bid) or {}
        if int(b.get("concurrency") or 0) > 0:
            return int(b["concurrency"])
        m = self.machine(bid)
        if m.single_stream:
            base = 1
        else:
            base = 2 if m.kind == "localllmserver" else 4
        if m.busy_until > time.time():
            return max(1, min(base, m.busy_cap))  # it said "busy" below what we assumed: send it less for a while
        return base


state = State(STATE_PATH)
fleet = Fleet(state)
def override_for(tag):
    """Active timed override for a client tag: "boost" | "throttle" | "pause" | None ("*" = everyone else)."""
    ov = state.view("overrides")
    if not ov:
        return None  # the usual case, asked millions of times under load: answer it without any work
    now = time.time()
    o = ov.get(tag or "")
    if o and o.get("until", 0) > now:
        return o.get("mode")
    o = ov.get("*")
    if o and o.get("until", 0) > now and tag != o.get("except"):
        return o.get("mode")
    return None


def _text_len(obj):
    """Characters of text in a request part (image data excluded)."""
    if isinstance(obj, str):
        return 0 if obj.startswith("data:") else len(obj)
    if isinstance(obj, list):
        return sum(_text_len(x) for x in obj)
    if isinstance(obj, dict):
        if obj.get("type") in ("image_url", "input_image"):
            return 0
        return sum(_text_len(v) for v in obj.values())
    return 0


def _image_count(msg):
    c = msg.get("content") if isinstance(msg, dict) else None
    return sum(1 for p in c if isinstance(p, dict) and p.get("type") in ("image_url", "input_image")) \
        if isinstance(c, list) else 0


def cloud_models_list():
    """Cloud models / categories in /v1/models (only while the cloud is ready)."""
    return cloud_gw.models_list() if cloud_gw else []


def cloud_metrics():
    return cloud_gw.metrics() if cloud_gw else []


# The gatekeeper asks LOCAL models through the proxy itself, so it gets the same routing, failover and queue (at high
# priority). The token marks those requests: they never reach the cloud and aren't counted as client traffic.
INTERNAL_TOKEN = secrets.token_urlsafe(24)


def ask_local(model, messages, max_tokens, timeout):
    body = {"model": model, "messages": messages, "max_tokens": int(max_tokens), "temperature": 0, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    host = "127.0.0.1" if LISTEN_HOST in ("0.0.0.0", "", "::") else LISTEN_HOST
    conn = http.client.HTTPConnection(host, LISTEN_PORT, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body),
                     headers={"Content-Type": "application/json", "X-LocalLLM-Internal": INTERNAL_TOKEN,
                              "X-Priority": "high"})
        r = conn.getresponse()
        data = json.loads(r.read() or b"{}")
    finally:
        conn.close()
    if r.status != 200:
        raise RuntimeError(f"local model {model}: HTTP {r.status} {str(data.get('error'))[:200]}")
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


cloud_gw = None


def has_images(body):
    for msg in body.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image")
                                             for p in content):
            return True
    return False


def fit_candidates(cands, need_vision, prompt_tokens):
    """IDEAS 4 and 5: an image request skips models a machine serves text-only (instead of a wasted round trip,
    or a model switch); a long prompt skips machines whose context window is too small, as long as some machine
    can take it whole (a smaller machine would silently compact the conversation). Returns (cands, reason)."""
    if need_vision:
        seeing = [c for c in cands if not fleet.text_only(c["model"], c["bid"])]
        if not seeing:
            return [], "none of the models this request can use reads images on any machine"
        cands = seeing
    if prompt_tokens:
        need = int(prompt_tokens * 1.1)
        fits = [c for c in cands if (fleet.context_of(c["bid"]) or 10 ** 9) >= need]
        if fits:
            cands = fits
    return cands, None


def conversation_of(body):
    """(fingerprint, prompt size estimate in tokens). The fingerprint covers what stays the same from one turn of
    a conversation to the next (tools, system prompt, first user message), so all its turns share it."""
    msgs = body.get("messages") if isinstance(body.get("messages"), list) else None
    if not msgs:
        return None, 0
    head = []
    for msg in msgs:
        head.append(msg)
        if isinstance(msg, dict) and msg.get("role") == "user":
            break
    tools = [((t.get("function") or {}).get("name") if isinstance(t, dict) else str(t)) for t in body.get("tools") or []]
    raw = json.dumps({"head": head, "tools": tools}, sort_keys=True, default=str)
    est = _text_len(msgs) // 4 + 1000 * sum(_image_count(m) for m in msgs)  # an image is ~1k tokens, not its base64
    return hashlib.sha1(raw.encode()).hexdigest()[:12], est


_learned_efforts = {}         # model -> reasoning levels named in a machine's error message


def thinking_fields(meta, vision=False):
    """reasoning_efforts / reasoning / supported_parameters / capabilities for a /v1/models entry, so apps can offer
    a thinking-level picker. Uses the machine's own "reasoning" object (LocalLLMServer 1.5+), else builds one from
    its reasoning_efforts list (older servers)."""
    if not meta:
        return reasoning.model_fields(None, vision)
    eff = meta.get("reasoning_efforts")
    out = reasoning.model_fields({"thinking": True, "efforts": eff, "default": None, "tools": True,
                                  "can_disable": True}, vision)
    if not eff:
        out.pop("reasoning_efforts", None)
    if isinstance(meta.get("reasoning"), dict) and meta["reasoning"].get("supported_efforts"):
        out["reasoning"] = dict(out["reasoning"], **meta["reasoning"])
    return out


def thinking_label(body, mid=None):
    """The thinking level a request runs with on model `mid` ("low", "off", "high (default)" ...), for the
    dashboard. Without a model (still waiting), or for a model that reports no levels: only what the client asked."""
    meta = fleet.model_meta(mid) if mid else {}
    r = meta.get("reasoning") if isinstance(meta.get("reasoning"), dict) else {}
    eff = meta.get("reasoning_efforts") or r.get("supported_efforts")
    if eff:
        return reasoning.effective(body, {"thinking": True, "efforts": eff, "default": r.get("default_effort")})
    level = reasoning.requested(body)
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    if (level and level.lower() in reasoning.OFF) or ctk.get("enable_thinking", body.get("enable_thinking")) is False:
        return "off"
    return level.lower() if level else None


def efforts_for(bid, mid):
    """Reasoning levels model `mid` accepts on machine `bid` (as it reports them, or as learned from an error)."""
    for x in fleet.machine(bid).models or []:
        if x.get("id") == mid and x.get("efforts"):
            return x["efforts"]
    for other in list(state.view("backends")):  # the same model reported by another (newer) machine
        for x in fleet.machine(other).models or []:
            if x.get("id") == mid and x.get("efforts"):
                return x["efforts"]
    return _learned_efforts.get(mid)


def _trusted_proxy(ip):
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_PROXIES)


_stats_cache = {}
_seen = {}                    # credential id -> live usage {last_seen, requests, ip} (not persisted)
_seen_lock = threading.Lock()


def note_credential(cid, name, kind, asks_weight, ip, approved):
    """Count a request for a credential; an unknown one is listed as pending (for the admin to approve)."""
    now = int(time.time())
    with _seen_lock:
        u = _seen.setdefault(cid, {"requests": 0})
        u.update(last_seen=now, ip=ip)
        u["requests"] += 1
    if approved or cid in (state.view("pending") or {}):
        return

    def add(d):
        d["pending"][cid] = {"name": name, "kind": kind, "asks_weight": asks_weight, "first_seen": now, "ip": ip}
        if len(d["pending"]) > 100:  # keep the 100 newest
            for old in sorted(d["pending"], key=lambda k: d["pending"][k]["first_seen"])[:len(d["pending"]) - 100]:
                d["pending"].pop(old, None)
    state.update(add)


sched = sched_mod.Scheduler(fleet.capacity, BACKGROUND_IDLE_SECONDS, age_start=BACKGROUND_AGING_START,
                            age_full=BACKGROUND_AGING_FULL, activity_window=BACKGROUND_ACTIVITY_WINDOW,
                            busy_requests=BACKGROUND_BUSY_REQUESTS, override=override_for,
                            cache_affinity=CACHE_AFFINITY_SECONDS, cache_conversations=CACHE_CONVERSATIONS,
                            cache_min_tokens=CACHE_MIN_TOKENS)
alerts = alerts_mod.Alerts(lambda: state.get("alerts"), store.log_event)
_tag_hits = collections.defaultdict(collections.deque)   # tag -> request times (last hour), for per-hour limits
_tag_lock = threading.Lock()
_login_fails = collections.defaultdict(collections.deque)   # ip -> wrong admin key times (last 10 min)


def on_machine_change(bid, name, online, error):
    cfg = alerts.settings()
    if not cfg.get("machine_offline"):
        return
    if online:
        if alerts._last.get("offline:" + bid):
            alerts.clear("offline:" + bid)
            alerts.notify("online:" + bid, "LLM machine back", f"{name} is back online.", force=True)
    else:
        alerts.notify("offline:" + bid, "LLM machine offline", f"{name} stopped answering ({error or 'no reply'}).")


def alert_loop():
    while True:
        time.sleep(20)
        try:
            cfg = alerts.settings()
            c = sched.counts()
            if cfg.get("queue_backlog") and c["waiting"] >= int(cfg["queue_backlog"]) and \
                    c["oldest_wait_s"] >= float(cfg.get("queue_wait_minutes") or 0) * 60:
                alerts.notify("backlog", "LLM queue backing up",
                              f"{c['waiting']} requests waiting, the oldest for {int(c['oldest_wait_s'] // 60)} min.")
            failed, total = store.recent_error_rate(600)
            if cfg.get("error_rate_pct") and total >= 5 and 100.0 * failed / total >= float(cfg["error_rate_pct"]):
                alerts.notify("errors", "LLM errors", f"{failed} of {total} requests failed in the last 10 minutes.")
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"alert check error: {e!r}\n")


# ============================================================================ HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------------ helpers
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Expose-Headers",
                         "X-LocalLLM-Machine, X-LocalLLM-Model, X-LocalLLM-Failovers, X-LocalLLM-Priority, X-LocalLLM-Queue-Ms, "
                         "X-LocalLLM-Queue-Ahead, X-LocalLLM-Est-Wait-S, X-LocalLLM-Weight, X-LocalLLM-Note, "
                         "X-LocalLLM-Privacy, X-LocalLLM-Preset")

    def _json(self, status, obj, headers=None):
        body = json.dumps(obj).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionError, OSError):
            pass

    def _error(self, status, message, code=None, etype="invalid_request_error", headers=None):
        if getattr(self, "_early", False):  # a stream was already started: report it in the stream
            err = json.dumps({"error": {"message": message, "type": etype, "code": code}})
            self._stop_keepalive()
            self._write(f"data: {err}\n\ndata: [DONE]\n\n".encode(), True)
            self._write(b"", True, final=True)
            return
        self._json(status, {"error": {"message": message, "type": etype, "code": code}}, headers)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return None

    def _page(self, name):
        try:
            with open(os.path.join(HERE, name), "rb") as f:
                body = f.read()
        except OSError:
            body = f"<h1>{name} missing</h1>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _client_gone(self):
        """True if the client closed its end of the connection (checked while it waits in line)."""
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            if not r:
                return False
            return self.connection.recv(1, socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0)) == b""
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True

    # ------------------------------------------------------------------ who is calling
    @staticmethod
    def _split_weight(tag):
        """'MacM5Pro-2x' -> ('MacM5Pro', 2.0); the suffix never shows up as part of the tag."""
        m = _WEIGHT_RE.match(tag or "")
        if not m:
            return tag, None
        return m.group(1), min(10.0, max(0.1, float(m.group(2))))

    # ------------------------------------------------------------------ admin sign-in
    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _is_admin(self):
        if not ADMIN_KEY:
            return True
        given = (self.headers.get("X-Admin-Key") or "").strip()
        auth = (self.headers.get("Authorization") or "").strip()
        if not given and auth.lower().startswith("bearer "):
            given = auth[7:].strip()
        if given and hmac.compare_digest(given.encode(), ADMIN_KEY.encode()):
            return True
        c = self._cookie("llmproxy_admin")
        return bool(c) and hmac.compare_digest(c.encode(), _SESSION.encode())

    def _caller(self, body, count=True):
        """(tag, ip, weight, approved). Callers without a tag are named by their IP. With an admin key, only
        approved credentials (an API key, or a tag/IP name the admin approved) get normal access."""
        tag, ip, weight, key = self._identify(body)
        tagged = bool(tag)
        if not tag:
            tag = ip or "unknown"
        tset = (state.view("tags") or {}).get(tag, {})
        if not ADMIN_KEY:
            if weight is None:
                weight = tset.get("weight") or (1.0 if tagged else LOW_WEIGHT)
            return tag, ip, float(weight), tagged
        if key:
            cid, kind = "key:" + hashlib.sha256(key.encode()).hexdigest()[:32], "key"
        else:
            cid, kind = "tag:" + tag, "name"
        rec = (state.view("approved") or {}).get(cid)
        if rec is None and not key and self._is_admin():  # e.g. the chat page in the admin's own browser
            rec = {"name": tag}
        if count:
            note_credential(cid, tag, kind, weight, ip, rec is not None)
        self._cred = {"id": cid, "kind": kind, "approved_key": rec is not None and kind == "key",
                      "cloud_allowed": bool(rec and rec.get("cloud"))}
        if rec is None:
            return tag, ip, LOW_WEIGHT, False
        tag = rec.get("name") or tag
        tset = (state.view("tags") or {}).get(tag, {})
        return tag, ip, float(rec.get("weight") or tset.get("weight") or 1.0), True

    def _identify(self, body):
        """(tag or None, real client IP, weight from a "-2x" suffix or None, API key or None). Tag: X-Client
        header, else the API key, else the OpenAI "user" field."""
        ip = self.client_address[0] if self.client_address else None
        # X-Forwarded-For / X-Real-IP can be set by anyone: believed only from a reverse proxy listed in
        # trusted_proxies (default: this machine and Docker's private bridge networks).
        if _trusted_proxy(ip):
            fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or (self.headers.get("X-Real-IP") or "").strip()
            if fwd:
                ip = fwd
        weight, raw_key = None, None
        tag = (self.headers.get("X-Client") or self.headers.get("X-Client-Tag") or self.headers.get("X-Tag") or "").strip()
        tag = re.sub(r"[^A-Za-z0-9._@:+-]+", "-", tag).strip("-")[:52]
        tag, weight = self._split_weight(tag)
        auth = (self.headers.get("Authorization") or "").strip()
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else (self.headers.get("X-Api-Key") or "").strip()
        if key and key.lower() not in _PLACEHOLDER_KEYS and (not ADMIN_KEY or not hmac.compare_digest(key.encode(), ADMIN_KEY.encode())):
            raw_key = key
        if not tag:
            key, weight = self._split_weight(key)
            if key and key.lower() not in _PLACEHOLDER_KEYS:
                if _TAG_RE.match(key) and not key.lower().startswith(("sk-", "sk_", "pk-", "hf_", "ghp_", "eyj")) \
                        and not (len(key) >= 24 and re.search(r"\d", key) and re.search(r"[a-z]", key) and re.search(r"[A-Z]", key)):
                    tag = key
                else:  # looks like a real secret: never store it, only a hint
                    tag = "key-" + key[-4:]
                    if key.startswith("llm_"):
                        tag = "key-" + key[4:8]
        if not tag and isinstance(body.get("user"), str):
            user, w = self._split_weight(body["user"].strip())
            if _TAG_RE.match(user or ""):
                tag, weight = user, w
        return ((tag or "")[:48] or None), ip, weight, raw_key

    # ------------------------------------------------------------------ GET
    def do_GET(self):
        route = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query)
        if route == "/":
            self.send_response(302)
            self.send_header("Location", "/chat")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if route in ("/chat", "/dashboard"):
            return self._page(route[1:] + ".html")
        if route in ("/health", "/admin/health"):
            up = [b for b in state.get("backends") if fleet.machine(b).online]
            return self._json(200 if up else 503, {"ok": bool(up), "machines_online": len(up)})
        if route.startswith(("/v1/models/", "/models/")):
            # One model (OpenAI's GET /v1/models/{id}); ids may contain "/".
            mid = unquote(route.split("/models/", 1)[1])
            found = next((e for e in self._models_list()["data"] if e.get("id") == mid), None)
            if found:
                return self._json(200, found)
            return self._error(404, f"The model '{mid}' does not exist", code="model_not_found")
        if route in ("/v1/models", "/models"):
            return self._json(200, self._models_list())
        if route == "/api/state":
            v = self._state_view()
            if ADMIN_KEY and not self._is_admin():
                # Signed out: routing health only. Who calls the proxy (names, IPs, counts), machine addresses,
                # alert targets and limits are for the admin.
                v = {k: v[k] for k in ("name", "version", "uptime_s", "models", "default_chain", "effective_default",
                                       "aliases", "categories", "queue", "auth", "settings")}
                v["machines"] = [{k: m[k] for k in m if k not in ("url", "error")} for m in self._state_view()["machines"]]
            return self._json(200, v)
        if route == "/metrics":
            return self._metrics()
        if route.startswith("/api/cloud/"):
            if not self._is_admin():
                return self._json(401, {"ok": False, "error": "Sign in with the admin key."})
            if cloud_gw is None:
                return self._json(503, {"ok": False, "error": "cloud features failed to start (see the log)"})
            st, obj = cloud_gw.admin(route[len("/api/cloud/"):], "GET", {}, q)
            return self._json(st, obj)
        if route == "/settings":
            return self._page("settings.html")
        if route == "/api/stats":
            # Several open dashboards poll this: compute each view at most every 5 s.
            group = (q.get("group") or ["backend"])[0]
            signed_out = bool(ADMIN_KEY) and not self._is_admin()
            if signed_out and group == "tag":
                group = "category"  # who the clients are is for the admin
            key = ((q.get("range") or ["24h"])[0], group, state.version, signed_out)
            hit = _stats_cache.get(key)
            if not hit or time.time() - hit[0] > 5:
                data = store.stats(key[0], key[1], pricing=state.view("pricing"),
                                   price_list=state.view("price_list"), compare=state.view("compare"))
                if signed_out:  # empty, not missing: the dashboard still draws its panels
                    for k in ("by_client", "by_tag", "recent", "clients"):
                        if k in data:
                            data[k] = [] if isinstance(data[k], list) else {}
                hit = (time.time(), data)
                _stats_cache.clear()
                _stats_cache[key] = hit
            return self._json(200, hit[1])
        if route == "/api/queue":
            jobs = sched.snapshot()
            if ADMIN_KEY and not self._is_admin():  # signed out: no client names or addresses
                jobs = [{k: v for k, v in j.items() if k not in ("tag", "ip")} for j in jobs]
            return self._json(200, {"jobs": jobs, "counts": sched.counts()})
        if route in ("/v1/queue", "/queue"):
            tag, ip, weight, tagged = self._caller({}, count=False)
            return self._json(200, {"you": {"tag": tag, "approved" if ADMIN_KEY else "tagged": tagged, "weight": weight,
                                            "override": override_for(tag)},
                                    "requests": sched.for_caller(tag, ip), "counts": sched.counts()})
        self._error(404, f"Unknown path {route}", code="not_found")

    def _models_list(self):
        """IDEAS 6: besides the ids, what clients otherwise hard-code: context length (the largest any machine
        offers: long prompts wait for that machine, see fit_candidates), images, reasoning levels, priority. Field
        names are the ones vLLM / LM Studio / OpenRouter clients already read."""
        disabled = set(state.view("disabled_models"))

        def entry(mid, owned, chain, priority=None, description=None):
            metas = [fleet.model_meta(m) for m in chain if m not in disabled]
            ctx = max((x["context_length"] for x in metas if x["context_length"]), default=None)
            e = {"id": mid, "object": "model", "owned_by": owned}
            if ctx:
                e.update(context_length=ctx, max_context_length=ctx, max_model_len=ctx)
            if metas:
                e["vision"] = any(x["vision"] for x in metas)
                # Thinking levels of the first model in the chain that has any (requests that fall back to another
                # model get their level mapped onto that model's, see reasoning.normalize).
                head = next((x for x in metas if x["reasoning"] or x["reasoning_efforts"]), None)
                e.update(thinking_fields(head, e["vision"]))
            if priority is not None:
                e["priority"] = sched_mod.PRIORITY_NAMES.get(priority, priority)
            if description:
                e["description"] = description
            return e

        data = [entry("default", "localllmproxy", fleet.chain_for(None)[0])]
        for name, cat in sorted((state.view("categories") or {}).items()):
            data.append(entry(name, "localllmproxy-category", fleet.chain_for(name)[0], cat.get("priority"),
                              cat.get("description")))
        for mid in sorted(fleet.all_models()):
            if mid not in disabled:
                data.append(entry(mid, "localllmproxy", [mid]))
        for alias, target in state.view("aliases").items():
            if target not in disabled:
                data.append(entry(alias, "localllmproxy", fleet.chain_for(alias)[0]))
        data += cloud_models_list()
        return {"object": "list", "data": data}

    def _state_view(self):
        backends = state.get("backends")
        machines = []
        now_t = time.time()
        for bid, b in backends.items():
            m = fleet.machine(bid)
            machines.append({
                "id": bid, "name": b.get("name") or bid, "url": b["url"], "enabled": b.get("enabled", True),
                "online": m.online, "kind": m.kind, "state": m.state, "loaded": m.loaded, "error": m.error,
                "latency_ms": m.latency_ms, "checked_at": int(m.checked_at) or None, "since": int(m.changed_at),
                "models": fleet.models_of(bid), "in_flight": m.in_flight, "running": sched.running_on(bid),
                "busy": (m.info or {}).get("in_flight"), "gpu_limit_gib": (m.info or {}).get("gpu_limit_gib"),
                "default_model": (m.info or {}).get("default"), "backend": (m.info or {}).get("backend"),
                "resident": m.resident, "single_stream": m.single_stream, "capacity": fleet.capacity((bid, "main")),
                "concurrency": int(b.get("concurrency") or 0), "speed": m.speed, "has_key": bool(b.get("api_key")),
                "background_wait_s": round(sched.bg_wait(bid), 1),
                "circuit_open_s": int(m.open_until - now_t) if m.open_until > now_t else 0,
            })
        disabled = set(state.get("disabled_models"))
        models = []
        for mid, order in sorted(fleet.all_models().items()):
            models.append({"id": mid, "enabled": mid not in disabled, "vision": fleet.vision(mid),
                           "machines": [{"id": b, "name": backends.get(b, {}).get("name", b),
                                         "online": fleet.machine(b).online, "ready": fleet.machine(b).state == "ready",
                                         "loaded": fleet.machine(b).loaded == mid or mid in fleet.machine(b).resident,
                                         "resident": mid in fleet.machine(b).resident} for b in order]})
        cands, _ = fleet.candidates(None)
        categories = {}
        for name, cat in (state.get("categories") or {}).items():
            cc, chain = fleet.candidates(name)
            categories[name] = dict(cat, chain=chain, now=[[c["model"], c["bid"]] for c in cc][:3])
        return {"name": NAME, "version": VERSION, "uptime_s": int(time.time() - STARTED), "machines": machines,
                "models": models,
                "default_chain": state.get("default_chain"),
                "effective_default": [cands[0]["model"], cands[0]["bid"]] if cands else None,
                "aliases": state.get("aliases"), "categories": categories, "tags": state.get("tags"),
                "pricing": state.get("pricing"), "price_list": state.get("price_list"), "compare": state.get("compare"),
                "alerts": alerts.settings(), "alerts_sent": alerts.sent, "queue": sched.counts(),
                "auth": {"admin_key_set": bool(ADMIN_KEY), "admin": self._is_admin(), "low_weight": LOW_WEIGHT},
                "keys": self._keys_view(), "overrides": self._overrides_view(),
                "settings": {"health_interval": HEALTH_INTERVAL, "connect_timeout": CONNECT_TIMEOUT,
                             "prefer_loaded": bool(PREFER_LOADED), "background_idle_seconds": BACKGROUND_IDLE_SECONDS,
                             "background_max_wait": BACKGROUND_MAX_WAIT, "queue_max_wait": QUEUE_MAX_WAIT,
                             "background_activity_window": BACKGROUND_ACTIVITY_WINDOW,
                             "background_busy_requests": BACKGROUND_BUSY_REQUESTS,
                             "background_aging_start": BACKGROUND_AGING_START,
                             "background_aging_full": BACKGROUND_AGING_FULL,
                             "cache_affinity_seconds": CACHE_AFFINITY_SECONDS, "cache_conversations": CACHE_CONVERSATIONS,
                             "cache_min_tokens": CACHE_MIN_TOKENS,
                             "circuit_failures": CIRCUIT_FAILURES, "circuit_cooldown": CIRCUIT_COOLDOWN}}

    def _metrics(self):
        """Prometheus text format: scrape /metrics (no labels with client names or IPs)."""
        lines = []

        def g(name, help_, rows):
            lines.append(f"# HELP llmproxy_{name} {help_}")
            lines.append(f"# TYPE llmproxy_{name} gauge")
            for labels, value in rows:
                lab = ",".join(f'{k}="{str(v).replace(chr(34), "")}"' for k, v in labels.items())
                lines.append(f"llmproxy_{name}{{{lab}}} {value}" if lab else f"llmproxy_{name} {value}")
        backends = state.view("backends")
        g("machine_up", "1 if the machine answers its health check", [({"machine": bid}, 1 if fleet.machine(bid).online else 0)
                                                                      for bid in backends])
        g("machine_running", "requests the proxy runs on the machine", [({"machine": bid}, sched.running_on(bid)) for bid in backends])
        g("machine_capacity", "requests the machine takes at once", [({"machine": bid}, fleet.capacity((bid, "main")))
                                                                     for bid in backends])
        c = sched.counts()
        g("queue_waiting", "requests waiting for a machine", [({}, c["waiting"])])
        g("queue_running", "requests running", [({}, c["running"])])
        g("queue_oldest_wait_seconds", "longest current wait", [({}, c["oldest_wait_s"])])
        g("uptime_seconds", "seconds since the proxy started", [({}, int(time.time() - STARTED))])
        for row in cloud_metrics():
            g(*row)
        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _keys_view(self):
        with _seen_lock:
            seen = {k: dict(v) for k, v in _seen.items()}

        def row(cid, r):
            u = seen.get(cid, {})
            return dict(r, id=cid, last_seen=u.get("last_seen"), requests=u.get("requests", 0),
                        ip=u.get("ip") or r.get("ip"))
        return {"approval": bool(ADMIN_KEY),
                "approved": sorted((row(k, v) for k, v in (state.get("approved") or {}).items()), key=lambda r: r["name"].lower()),
                "pending": sorted((row(k, v) for k, v in (state.get("pending") or {}).items()),
                                  key=lambda r: -(r.get("last_seen") or r.get("first_seen") or 0))}

    def _overrides_view(self):
        now = time.time()
        return [{"tag": t, "mode": o["mode"], "until": o["until"], "left_s": int(o["until"] - now),
                 "except": o.get("except")} for t, o in (state.get("overrides") or {}).items() if o.get("until", 0) > now]

    # ------------------------------------------------------------------ POST / DELETE
    def do_POST(self):
        route = urlparse(self.path).path
        if route.startswith("/v1/") or route in ("/chat/completions", "/completions"):
            return self._route_request()
        if route.startswith("/api/"):
            return self._admin(route[len("/api/"):])
        self._error(404, f"Unknown path {route}", code="not_found")

    def do_DELETE(self):
        route = urlparse(self.path).path
        if route.startswith("/api/"):
            return self._admin(route[len("/api/"):], method="DELETE")
        self._error(404, f"Unknown path {route}", code="not_found")

    def _login(self, body):
        ip = self.client_address[0] if self.client_address else "?"
        now = time.time()
        with _seen_lock:
            fails = _login_fails[ip]
            while fails and fails[0] < now - 600:
                fails.popleft()
            if len(fails) >= 5:
                return self._json(429, {"ok": False, "error": "Too many wrong keys. Try again in 10 minutes."})
        if not ADMIN_KEY:
            return self._json(200, {"ok": True, "note": "no admin key is set: settings are open to everyone"})
        given = str(body.get("key") or "").strip()
        if not hmac.compare_digest(given.encode(), ADMIN_KEY.encode()):
            with _seen_lock:
                _login_fails[ip].append(now)
            store.log_event("security", f"wrong admin key from {ip}")
            time.sleep(1)
            return self._json(401, {"ok": False, "error": "Wrong admin key."})
        return self._json(200, {"ok": True}, headers={
            "Set-Cookie": f"llmproxy_admin={_SESSION}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict"})

    def _admin(self, action, method="POST"):
        body = self._body()
        if body is None:
            return self._error(400, "invalid JSON")
        if action == "login":
            return self._login(body)
        if action == "logout":
            return self._json(200, {"ok": True}, headers={
                "Set-Cookie": "llmproxy_admin=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if not self._is_admin():
            return self._json(401, {"ok": False, "error": "Read-only: sign in with the admin key to change settings."})
        if action.startswith("cloud/"):
            if cloud_gw is None:
                return self._json(503, {"ok": False, "error": "cloud features failed to start (see the log)"})
            try:
                st, obj = cloud_gw.admin(action[len("cloud/"):], method, body, parse_qs(urlparse(self.path).query))
            except (ValueError, KeyError) as e:
                st, obj = 400, {"ok": False, "error": str(e)}
            return self._json(st, obj)
        try:
            if action in ("keys/approve", "keys/update"):
                cid = str(body.get("id") or "")
                src = (state.get("pending") or {}).get(cid) or (state.view("approved") or {}).get(cid)
                if not src:
                    raise ValueError("unknown key")
                name = re.sub(r"[^A-Za-z0-9._@:+-]+", "-", str(body.get("name") or src.get("name") or "")).strip("-")[:48]
                if not name:
                    raise ValueError("name is required")
                w = body.get("weight") if body.get("weight") not in (None, "") else src.get("weight") or src.get("asks_weight") or 1
                rec = dict({k: v for k, v in src.items() if k in ("created", "ip")},
                           name=name, weight=min(10.0, max(0.1, float(w))), kind=src.get("kind", "key"),
                           approved_at=src.get("approved_at") or int(time.time()))
                cloud_ok = body.get("cloud") if "cloud" in body else src.get("cloud", False)
                if cloud_ok and rec["kind"] != "key":
                    raise ValueError("only an API key can be allowed cloud models (a name or IP can be faked)")
                rec["cloud"] = bool(cloud_ok)

                def put(d):
                    d["pending"].pop(cid, None)
                    d["approved"][cid] = rec
                state.update(put)
                store.log_event("config", f"key {name}: approved, weight {rec['weight']:g}")
                sched.wake()
                return self._json(200, {"ok": True})
            if action == "keys/create":
                name = re.sub(r"[^A-Za-z0-9._@:+-]+", "-", str(body.get("name") or "")).strip("-")[:48]
                if not name:
                    raise ValueError("name is required")
                key = "llm_" + secrets.token_urlsafe(24)
                cid = "key:" + hashlib.sha256(key.encode()).hexdigest()[:32]
                w = min(10.0, max(0.1, float(body.get("weight") or 1)))
                state.update(lambda d: d["approved"].__setitem__(cid, {"name": name, "weight": w, "kind": "key",
                                                                       "approved_at": int(time.time()), "created": True,
                                                                       "cloud": bool(body.get("cloud"))}))
                store.log_event("config", f"key {name}: created, weight {w:g}")
                return self._json(200, {"ok": True, "id": cid, "key": key})
            if action == "keys" and method == "DELETE":
                cid = str(body.get("id") or "")

                def drop(d):
                    d["approved"].pop(cid, None)
                    d["pending"].pop(cid, None)
                state.update(drop)
                store.log_event("config", f"key {cid.split(':', 1)[-1][:12]}: removed")
                return self._json(200, {"ok": True})
            if action == "overrides" and method == "POST":
                tag = str(body.get("tag") or "").strip()[:48]
                mode = str(body.get("mode") or "")
                minutes = float(body.get("minutes") or 30)
                if not tag or mode not in ("boost", "throttle", "pause"):
                    raise ValueError("tag and mode (boost, throttle or pause) are required")
                if not 1 <= minutes <= 24 * 60:
                    raise ValueError("minutes: 1 to 1440")
                until = int(time.time() + minutes * 60)

                def put_ov(d):
                    ov = {k: v for k, v in d["overrides"].items() if v.get("until", 0) > time.time()}
                    ov[tag] = {"mode": mode, "until": until}
                    if mode == "boost" and body.get("others"):
                        ov["*"] = {"mode": str(body.get("others_mode") or "throttle"), "until": until, "except": tag}
                    d["overrides"] = ov
                state.update(put_ov)
                store.log_event("config", f"{mode} {tag} for {minutes:g} min" + (" (everyone else throttled)" if body.get("others") and mode == "boost" else ""))
                sched.wake()
                return self._json(200, {"ok": True, "until": until})
            if action == "overrides" and method == "DELETE":
                tag = str(body.get("tag") or "")

                def end(d):
                    d["overrides"].pop(tag, None)
                    if d["overrides"].get("*", {}).get("except") == tag:
                        d["overrides"].pop("*", None)
                state.update(end)
                store.log_event("config", f"override for {tag} ended")
                sched.wake()
                return self._json(200, {"ok": True})
            if action == "machines" and method == "POST":
                url = (body.get("url") or "").strip().rstrip("/")
                if not re.match(r"^https?://[^/\s]+$", url):
                    raise ValueError("URL must look like http://m5-pro.local:8080")
                name = (body.get("name") or "").strip() or urlparse(url).hostname
                bid = _slug(name)
                if bid in state.get("backends"):
                    raise ValueError(f"A machine named '{name}' already exists.")
                state.update(lambda d: d["backends"].__setitem__(bid, {"name": name, "url": url, "enabled": True}))
                store.log_event("config", f"added machine {name} ({url})")
                fleet.check(bid)
                return self._json(200, {"ok": True, "id": bid, "online": fleet.machine(bid).online})
            if action == "machines" and method == "DELETE":
                bid = body.get("id") or (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
                if bid not in state.get("backends"):
                    raise ValueError("unknown machine")

                def drop(d):
                    d["backends"].pop(bid, None)
                    d["known_models"].pop(bid, None)
                    for mid in d["routes"]:
                        d["routes"][mid] = [b for b in d["routes"][mid] if b != bid]
                state.update(drop)
                store.log_event("config", f"removed machine {bid}")
                return self._json(200, {"ok": True})
            if action == "machines/enable":
                bid, on = body.get("id"), bool(body.get("enabled"))
                if bid not in state.get("backends"):
                    raise ValueError("unknown machine")
                state.update(lambda d: d["backends"][bid].__setitem__("enabled", on))
                store.log_event("config", f"{'enabled' if on else 'paused'} machine {bid}")
                if on:
                    fleet.check(bid)
                return self._json(200, {"ok": True})
            if action == "machines/settings":
                bid = body.get("id")
                if bid not in state.get("backends"):
                    raise ValueError("unknown machine")
                conc = max(0, min(64, int(body.get("concurrency") or 0)))

                def put_settings(d):
                    if "concurrency" in body:  # changing only the machine key keeps the concurrency
                        d["backends"][bid]["concurrency"] = conc
                    if "api_key" in body:  # the key this machine needs (LocalLLMServer api_keys); "" removes it
                        k = str(body.get("api_key") or "").strip()
                        if k:
                            d["backends"][bid]["api_key"] = k
                        else:
                            d["backends"][bid].pop("api_key", None)
                state.update(put_settings)
                store.log_event("config", f"{bid}: requests at once = {conc or 'auto'}"
                                + ("; machine key updated" if "api_key" in body else ""))
                sched.wake()
                return self._json(200, {"ok": True})
            if action == "routes":
                mid, order = body.get("model"), body.get("order") or []
                if not mid or not isinstance(order, list):
                    raise ValueError("model and order (list of machine ids) are required")
                state.update(lambda d: d["routes"].__setitem__(mid, [b for b in order if b in d["backends"]]))
                store.log_event("config", f"machine order for {mid}: {' > '.join(order)}")
                return self._json(200, {"ok": True})
            if action == "default_chain":
                models = [m for m in (body.get("models") or []) if m]
                state.update(lambda d: d.__setitem__("default_chain", models))
                store.log_event("config", "default models: " + (" > ".join(models) or "(none)"))
                return self._json(200, {"ok": True})
            if action == "models/enable":
                mid, on = body.get("model"), bool(body.get("enabled"))

                def toggle(d):
                    s = set(d["disabled_models"])
                    (s.discard if on else s.add)(mid)
                    d["disabled_models"] = sorted(s)
                state.update(toggle)
                store.log_event("config", f"{'enabled' if on else 'disabled'} model {mid}")
                return self._json(200, {"ok": True})
            if action == "aliases":
                alias, target = (body.get("alias") or "").strip(), (body.get("model") or "").strip()
                if not alias:
                    raise ValueError("alias is required")
                if alias.lower() in (state.get("categories") or {}):
                    if method == "DELETE" or not target:
                        raise ValueError(f"'{alias}' is a category; edit or delete it under Categories")
                    state.update(lambda d: d["categories"][alias.lower()].__setitem__("models", [target]))
                    store.log_event("config", f"category {alias.lower()}: {target}")
                elif method == "DELETE" or not target:
                    state.update(lambda d: d["aliases"].pop(alias, None))
                else:
                    state.update(lambda d: d["aliases"].__setitem__(alias, target))
                return self._json(200, {"ok": True})
            if action == "categories":
                name = (body.get("name") or "").strip().lower()
                if not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", name):
                    raise ValueError("category name: letters, digits, . _ - (max 32)")
                if method == "DELETE":
                    state.update(lambda d: d["categories"].pop(name, None))
                    store.log_event("config", f"deleted category {name}")
                    return self._json(200, {"ok": True})
                models = [m.strip() for m in (body.get("models") or []) if isinstance(m, str) and m.strip()]
                if not models:
                    raise ValueError("pick at least one model (or 'default')")
                prio = sched_mod.parse_priority(body.get("priority"))
                if prio is None:
                    raise ValueError("priority must be interactive, high, normal or background")
                old = (state.get("categories") or {}).get(name) or {}
                allow = _allow_switch(body.get("allow_switch"))
                if allow is True and isinstance(old.get("allow_switch"), list):
                    allow = old["allow_switch"]  # the dashboard's checkbox keeps a per-machine list as it is
                cat = {"models": models, "priority": prio, "description": (body.get("description") or "")[:200],
                       "allow_switch": allow}

                def put(d):
                    d["categories"][name] = cat
                    d["aliases"].pop(name, None)
                state.update(put)
                store.log_event("config", f"category {name}: {' > '.join(models)} ({sched_mod.PRIORITY_NAMES[prio]})")
                return self._json(200, {"ok": True})
            if action == "tags":
                tag = (body.get("tag") or "").strip()
                if not tag or not _TAG_RE.match(tag):
                    raise ValueError("tag: letters, digits, . _ @ : + - (max 48)")
                if method == "DELETE":
                    state.update(lambda d: d["tags"].pop(tag, None))
                    return self._json(200, {"ok": True})
                prio = sched_mod.parse_priority(body.get("priority")) if body.get("priority") not in (None, "") else None
                t = {"label": (body.get("label") or "")[:80], "priority": prio,
                     "max_in_flight": max(0, int(body.get("max_in_flight") or 0)),
                     "max_per_hour": max(0, int(body.get("max_per_hour") or 0)),
                     "weight": min(10.0, max(0.1, float(body["weight"]))) if body.get("weight") not in (None, "", 0) else None}
                state.update(lambda d: d["tags"].__setitem__(tag, t))
                store.log_event("config", f"tag {tag}: {t}")
                return self._json(200, {"ok": True})
            if action == "pricing":
                model, cloud = (body.get("model") or "").strip(), (body.get("cloud") or "").strip()
                if not model:
                    raise ValueError("model is required")
                if cloud and cloud not in state.get("price_list"):
                    raise ValueError("unknown cloud model; add it to the price list first")
                state.update(lambda d: d["pricing"].__setitem__(model, cloud) if cloud else d["pricing"].pop(model, None))
                return self._json(200, {"ok": True})
            if action == "price_list":
                name = (body.get("name") or "").strip()[:60]
                if not name:
                    raise ValueError("name is required")
                if method == "DELETE":
                    def drop_price(d):
                        d["price_list"].pop(name, None)
                        d["compare"] = [c for c in d["compare"] if c != name]
                        d["pricing"] = {k: v for k, v in d["pricing"].items() if v != name}
                    state.update(drop_price)
                    return self._json(200, {"ok": True})
                pin, pout = float(body.get("in")), float(body.get("out"))
                if pin < 0 or pout < 0:
                    raise ValueError("prices must be >= 0")
                state.update(lambda d: d["price_list"].__setitem__(name, {"in": pin, "out": pout}))
                return self._json(200, {"ok": True})
            if action == "compare":
                names = [n for n in (body.get("names") or []) if n in state.get("price_list")][:6]
                state.update(lambda d: d.__setitem__("compare", names))
                return self._json(200, {"ok": True})
            if action == "alerts":
                allowed = set(alerts_mod.DEFAULTS)
                new = {k: v for k, v in body.items() if k in allowed}
                if new.get("webhook") and not re.match(r"^https?://\S+$", new["webhook"]):
                    raise ValueError("webhook must be an http(s) URL")
                state.update(lambda d: d.__setitem__("alerts", dict(d.get("alerts") or {}, **new)))
                return self._json(200, {"ok": True})
            if action == "alerts/test":
                alerts.notify("test", "LLM proxy test alert", f"Alerts from {NAME} work.", force=True)
                return self._json(200, {"ok": True})
            if action == "queue/cancel":
                if not sched.cancel(int(body.get("id") or 0)):
                    raise ValueError("no such request (it may have finished)")
                return self._json(200, {"ok": True})
            if action == "check":
                fleet.check_all()
                return self._json(200, {"ok": True})
        except (ValueError, TypeError) as e:
            return self._json(400, {"ok": False, "error": str(e)})
        self._json(404, {"ok": False, "error": f"unknown action {action}"})

    # ------------------------------------------------------------------ routing a request
    def _route_request(self):
        t0 = time.time()
        self._early = False          # True once a waiting stream got its headers (keep-alive comments)
        self._est = self._est_first = None   # place in line: latest / when it first had to wait
        self._plain = False          # thinking fields were dropped because the model refused them
        self._tools_stripped = False
        self._effort_note = None
        self._effort_retried = set()
        self._wlock = threading.Lock()
        self._head_lock = threading.Lock()   # the 200 + headers go out once: from the request thread or a timer
        self._head_sent = False
        self._ka_stop = None
        self._needs_vision = False
        self._cloud_note = None
        self._status_mode = ""
        self._status_last = (None, 0.0)
        rec = {"ts": t0, "client": self.client_address[0] if self.client_address else None, "tried": [],
               "failovers": 0, "status": "error"}
        job = None
        try:
            job = self._route_inner(rec, t0)
        except Exception as e:  # noqa: BLE001  (never drop a client without an answer)
            sys.stderr.write(f"request error: {e!r}\n")
            rec["status"], rec["error"] = "error", f"proxy error: {e!r}"[:300]
            self._error(500, f"Proxy error: {e}", code="proxy_error", etype="server_error")
        finally:
            self._stop_keepalive()
            if job is not None:
                sched.finish(job)
            rec["latency_ms"] = int((time.time() - t0) * 1000)
            store.log_request(rec)

    def _route_inner(self, rec, t0):
        body = self._body()
        if body is None:
            rec["status"] = "client_error"
            self._error(400, "Request body is not valid JSON.")
            return None
        requested = body.get("model")
        self._req_body = body
        self._status_mode = (self.headers.get("X-LocalLLM-Status") or "").strip().lower()
        try:
            body = pdfparts.expand(body)  # IDEAS 7: PDF parts -> page images (+ text) for vision models
        except pdfparts.PdfError as e:
            rec["status"] = "client_error"
            self._error(400, str(e), code="pdf_not_supported")
            return None
        self._req_body = body
        self._needs_vision = has_images(body)
        self._cred = {}
        internal = bool(INTERNAL_TOKEN) and hmac.compare_digest(
            (self.headers.get("X-LocalLLM-Internal") or "").encode(), INTERNAL_TOKEN.encode())
        if internal:  # the gatekeeper asking a local model: high priority, not counted as client traffic
            tag, ip, weight, tagged = "gatekeeper", "127.0.0.1", 1.0, True
            rec["internal"] = 1
        else:
            tag, ip, weight, tagged = self._caller(body)
        targets = cloud_gw.targets(requested) if cloud_gw else None
        if targets is not None:
            rec.update(requested=requested, stream=bool(body.get("stream")), tag=tag, ip=ip, client=ip)
            if internal:
                rec["status"] = "client_error"
                self._error(400, "Internal checks never use cloud models.", code="internal_cloud_refused")
                return None
            conv, est = conversation_of(body)
            cred = dict(self._cred, tag=tag)
            if not ADMIN_KEY:
                cred["approved_key"] = cred["cloud_allowed"] = False
            out = cloud_gw.handle(self, body, requested, targets, cred,
                                  conv or hashlib.sha1(json.dumps(body.get("messages"), default=str).encode()).hexdigest()[:12],
                                  est, rec)
            if out is None:
                return None
            requested, self._cloud_note = out  # kept local: answered by a local category instead
            body = dict(body, model=requested)
            self._req_body = body
        self._weight = weight
        rec.update(requested=requested or "default", stream=bool(body.get("stream")), tag=tag, ip=ip, client=ip)
        cands, chain = fleet.candidates(requested)
        cname, cat = fleet.category(requested)
        rec["category"] = cname
        if not cands:
            rec["status"] = "client_error"
            if fleet.resolve(requested) in state.view("disabled_models"):
                self._error(404, f"Model '{requested}' is disabled on this proxy.", code="model_disabled")
                return None
            what = f"model '{requested}'" if requested and requested != "default" else "a default model"
            self._error(404, f"No machine is set up to serve {what}. Known models: "
                             f"{', '.join(sorted(fleet.all_models())) or 'none yet'}.", code="model_not_found")
            return None
        tset = (state.view("tags") or {}).get(tag or "", {})
        prio = sched_mod.parse_priority(self.headers.get("X-Priority"))
        if prio is None and rec.get("internal"):
            prio = sched_mod.HIGH
        if prio is None and cat:
            prio = cat["priority"]
        if prio is None and tset.get("priority") is not None:
            prio = tset["priority"]
        if prio is None:
            prio = sched_mod.NORMAL
        floor = sched_mod.parse_priority(LOW_PRIORITY)
        if not tagged and floor is not None:
            prio = max(prio, floor)  # low-priority callers are never more urgent than this
        rec["priority"] = prio
        # ---- per-tag limits
        if tag and tset.get("max_in_flight") and sched.active_for_tag(tag) >= tset["max_in_flight"]:
            rec["status"] = "client_error"
            self._error(429, f"'{tag}' already has {tset['max_in_flight']} requests running or waiting (its limit).",
                        code="tag_limit", etype="rate_limit_error", headers={"Retry-After": "10"})
            return None
        if tag and tset.get("max_per_hour"):
            with _tag_lock:
                q = _tag_hits[tag]
                while q and q[0] < t0 - 3600:
                    q.popleft()
                if len(q) >= tset["max_per_hour"]:
                    rec["status"] = "client_error"
                    self._error(429, f"'{tag}' reached its limit of {tset['max_per_hour']} requests per hour.",
                                code="tag_hourly_limit", etype="rate_limit_error",
                                headers={"Retry-After": str(int(q[0] + 3600 - t0) + 1)})
                    return None
                q.append(t0)
        conv, est = conversation_of(body)
        job = sched.new_job(prio, tag=tag, category=cname, requested=requested or "default", ip=ip,
                            stream=bool(body.get("stream")), weight=weight, conv=conv, prompt_est=est)
        job.thinking = thinking_label(body)  # what the client asked for; the real level once a machine is chosen
        self._schedule(job, requested, body, rec, t0)
        return job

    def _schedule(self, job, requested, body, rec, t0):
        """Find a slot (by priority), try the machine, move on / wait / retry as needed."""
        hard, retry_at, busy_n = {}, {}, {}   # (model, machine) -> reason / time it may be tried again / busy answers
        last, last_ka = None, time.time()
        while True:
            if job.cancel.is_set():
                rec["status"], rec["error"] = "cancelled", "cancelled from the dashboard"
                self._error(503, "This request was cancelled on the proxy dashboard.", code="cancelled",
                            etype="server_error")
                return
            if self._client_gone():
                rec["status"] = "client_gone"
                return
            cands, _ = fleet.candidates(requested)
            cands, why = fit_candidates(cands, self._needs_vision, job.prompt_est)
            if why:
                rec["status"], rec["error"] = "client_error", why
                self._error(400, f"This request has images, but {why}.", code="images_not_supported")
                return
            usable = [c for c in cands if (c["model"], c["bid"]) not in hard]
            if not usable:
                rec["status"], rec["error"] = "error", last
                tried = ", ".join(dict.fromkeys(state.view("backends").get(b, {}).get("name", b) for b in rec["tried"]))
                self._error(503, f"No machine could serve this request (tried: {tried or 'none'}). Last problem: {last}",
                            code="no_machine_available", etype="server_error")
                return
            now = time.time()
            ready = [c for c in usable if retry_at.get((c["model"], c["bid"]), 0) <= now]
            # Same model on several machines: the one that still has this conversation cached goes first.
            first = {}
            for i, c in enumerate(ready):
                first.setdefault(c["model"], i)
            ready = [c for _, c in sorted(enumerate(ready), key=lambda ic: (
                first[ic[1]["model"]], 0 if sched.is_warm(job, ic[1]["bid"]) else 1, ic[0]))]
            slots = list(dict.fromkeys(c["slot"] for c in ready))
            slot = sched.try_acquire(job, slots) if slots else None
            if slot is not None:
                cand = next(c for c in ready if c["slot"] == slot)
                rec["queue_ms"] = int((time.time() - t0) * 1000)
                rec["tried"].append(cand["bid"])
                # Failovers = other machines tried before this one (trying a busy machine again isn't one).
                attempts = len(dict.fromkeys(rec["tried"])) - 1
                rec["failovers"] = attempts
                job.model = cand["model"]
                job.note = ""
                try:
                    result = self._try_machine(job, cand["bid"], cand["model"], body, rec, attempts)
                finally:
                    sched.release(job)
                if result is None:
                    if rec.get("status") == "ok" and cand["slot"][1] == "main":
                        sched.served(job, cand["bid"])  # its prompt is in that machine's cache now
                    return
                kind, reason = result
                key = (cand["model"], cand["bid"])
                if kind == "preempted":
                    rec["preempted"] = 1
                    job.note = job.note or "paused for an urgent request"
                    continue
                if kind == "cancelled":
                    continue  # loop top reports it
                if kind == "effort":
                    continue  # same machine again, with a level the model accepts (learned just now)
                if kind == "plain":
                    # the model refused the thinking/reasoning fields: same machine again, without them
                    for f in _THINKING_FIELDS:
                        body.pop(f, None)
                    ctk = body.get("chat_template_kwargs")
                    if isinstance(ctk, dict):
                        for f in ("enable_thinking", "thinking", "reasoning_effort"):
                            ctk.pop(f, None)
                        if not ctk:
                            body.pop("chat_template_kwargs", None)
                    self._plain = True
                    continue
                last = reason
                if kind == "busy":
                    # The machine is fine, just full. Back off (2, 4, 8 ... 30 s) instead of hammering it every 2 s.
                    busy_n[key] = busy_n.get(key, 0) + 1
                    retry_at[key] = time.time() + min(30.0, BUSY_RETRY_SECONDS * 2 ** (busy_n[key] - 1))
                    rec["busy_retries"] = rec.get("busy_retries", 0) + 1
                else:
                    hard[key] = reason
                continue
            # Nothing free for us right now: work out our place in line (sent back in headers and SSE comments).
            # It compares this request with everyone else in line, so with hundreds waiting it is worked out every
            # few seconds, not on every wake-up.
            est = None
            if time.time() - getattr(self, "_est_at", 0) >= (1 if self._est_first is None else 5):
                self._est_at = time.time()
                est = sched.estimate(job)
            if est:
                self._est = est
                if self._est_first is None:
                    self._est_first = est
            online_slots = list(dict.fromkeys(c["slot"] for c in usable if c["online"]))
            sched.maybe_preempt(job, online_slots)  # only urgent (or boosted) requests may
            held = job.priority >= sched_mod.BACKGROUND or override_for(job.tag) in ("throttle", "pause")
            if time.time() > t0 + (BACKGROUND_MAX_WAIT if held else QUEUE_MAX_WAIT):
                rec["status"], rec["error"] = "error", "waited too long"
                # Most SDKs retry 5xx at once, which would put this request back in the same line for hours again.
                # x-should-retry: false (honoured by the OpenAI SDKs) plus a Retry-After says "not now".
                self._error(QUEUE_TIMEOUT_STATUS, f"Waited {int(time.time() - t0)} s in line without a free machine "
                                                  f"(last problem: {last or 'all busy'}). Try again later.",
                            code="queue_timeout", etype="server_error",
                            headers={"x-should-retry": "false", "Retry-After": "600"})
                return
            if job.stream and not self._early and time.time() - t0 > 3:
                self._start_early_stream(job)
            if self._early and time.time() - last_ka > KEEPALIVE_SECONDS and self._ka_stop is None:
                last_ka = time.time()
                if not self._write(f": waiting for a free machine{self._queue_text()}\n\n".encode(), True):
                    rec["status"] = "client_gone"
                    return
            if self._early:
                self._send_status(job)
            sched.wait_job(job, 1.0)

    # ------------------------------------------------------------------ early stream + keep-alive
    def _start_early_stream(self, job):
        """A streamed request that has to wait: answer 200 now and send SSE comments so the client and any proxy in
        between don't time out. Problems after this point are reported inside the stream."""
        with self._head_lock:
            if self._head_sent or self._early:
                return
            self._head_sent = True
            self._start_early_stream_locked(job)

    def _start_early_stream_locked(self, job):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-LocalLLM-Priority", sched_mod.PRIORITY_NAMES.get(job.priority, str(job.priority)))
            self._queue_headers()
            self.send_header("Transfer-Encoding", "chunked")
            self._cors()
            self.end_headers()
            self._early = True
            self._write(f": queued{self._queue_text()}\n\n".encode(), True)
        except (BrokenPipeError, ConnectionError, OSError):
            pass

    def _send_status(self, job, text=None):
        """IDEAS 1. With "X-LocalLLM-Status: reasoning", a waiting streamed request also gets its place in line as
        real chunks in the reasoning field, which apps like OpenCode show (they ignore SSE comments): when the
        numbers change, else once a minute. Status lines always come before any model output."""
        if self._status_mode != "reasoning" or not self._early:
            return
        if text is None:
            e = self._est or {}
            if not e:
                return
            mins = e["est_wait_s"] / 60
            text = (f"Queued: {e['ahead']} ahead of you, {e['running']} running, about "
                    + (f"{mins:.0f} min" if mins >= 1.5 else f"{e['est_wait_s']} s") + ".")
        last_text, last_t = self._status_last
        if text == last_text and time.time() - last_t < 60:
            return
        self._status_last = (text, time.time())
        ev = {"id": f"status-{job.id}", "object": "chat.completion.chunk", "created": int(time.time()),
              "model": job.requested, "choices": [{"index": 0, "delta": {"reasoning_content": text + "\n",
                                                                          "reasoning": text + "\n"}}]}
        self._write(f"data: {json.dumps(ev)}\n\n".encode(), True)

    def _queue_text(self):
        e = self._est or {}
        if not e:
            return ""
        return f" (ahead of you: {e['ahead']}, running: {e['running']}, estimated wait: {e['est_wait_s']} s)"

    def _queue_headers(self):
        """Place in line when the request first had to wait, and the estimate then (absent if it never waited)."""
        e = self._est_first or {}
        if e:
            self.send_header("X-LocalLLM-Queue-Ahead", str(e["ahead"]))
            self.send_header("X-LocalLLM-Est-Wait-S", str(e["est_wait_s"]))
        self.send_header("X-LocalLLM-Weight", f"{getattr(self, '_weight', 1.0):g}")
        notes = []
        if getattr(self, "_plain", False):
            notes.append("thinking options ignored: this model does not support them")
        if getattr(self, "_effort_note", None):
            notes.append(self._effort_note)
        if getattr(self, "_tools_stripped", False):
            notes.append("tools removed: this model is too small to use them")
        if getattr(self, "_cloud_note", None):
            notes.append(self._cloud_note)
        if notes:
            self.send_header("X-LocalLLM-Note", "; ".join(notes))

    def _start_keepalive(self):
        if not self._early or self._ka_stop is not None:
            return
        stop = threading.Event()
        self._ka_stop = stop

        def run():
            while not stop.wait(KEEPALIVE_SECONDS):
                if not self._write(b": working\n\n", True):
                    return
        threading.Thread(target=run, daemon=True).start()

    def _stop_keepalive(self):
        stop = getattr(self, "_ka_stop", None)
        if stop is not None:
            stop.set()
            self._ka_stop = None

    # ------------------------------------------------------------------ one machine
    def _try_machine(self, job, bid, mid, body, rec, attempt):
        """Forward to one machine. Returns None once the client has its answer, else (kind, reason) with kind
        busy (try this machine again soon) | fail (try the next one) | preempted | cancelled."""
        b = state.view("backends").get(bid)
        if not b:
            return "fail", "machine removed"
        u = urlparse(b["url"])
        out = dict(body, model=mid)
        for k in ("reasoning", "chat_template_kwargs"):  # normalize() edits these: don't touch the original
            if isinstance(out.get(k), dict):
                out[k] = dict(out[k])
        note = reasoning.normalize(out, efforts_for(bid, mid))
        if note:
            self._effort_note = note
        job.thinking = rec["thinking"] = thinking_label(out, mid)  # shown in the live queue and recent requests
        if mid in STRIP_TOOLS_MODELS and out.get("tools"):
            for f in ("tools", "tool_choice", "parallel_tool_calls"):
                out.pop(f, None)
            self._tools_stripped = True
        payload = json.dumps(out).encode()
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=CONNECT_TIMEOUT)
        m = fleet.machine(bid)
        with fleet.lock:
            m.in_flight += 1
        try:
            try:
                conn.connect()  # short timeout: an offline machine costs seconds, not minutes
                conn.sock.settimeout(READ_TIMEOUT)
                job.conn = conn
                headers = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
                # The client's own Authorization is NEVER passed on (it is the client's proxy key). A machine that
                # needs a key gets the one set for it on the dashboard (backend "api_key").
                if b.get("api_key"):
                    headers["Authorization"] = "Bearer " + b["api_key"]
                if job.tag:
                    headers["X-Client"] = job.tag
                if job.ip:
                    headers["X-Forwarded-For"] = job.ip
                path = urlparse(self.path).path
                conn.request("POST", path if path.startswith("/v1/") else "/v1" + path, body=payload, headers=headers)
                t_send = time.time()
                waiter = None
                if job.stream:
                    # IDEAS 3: reading a long prompt can take minutes before the first byte. Past KEEPALIVE_SECONDS,
                    # start the stream (200 + comments) so clients with idle timeouts don't drop the request. A
                    # failure after that is still sent to the next machine; only its error text moves into the stream.
                    def first_byte_watch(done):
                        if done.wait(KEEPALIVE_SECONDS):
                            return
                        with self._head_lock:  # _relay takes this lock before writing: no comment mid-event
                            if done.is_set():
                                return
                            if not self._head_sent and not self._early:
                                self._head_sent = True
                                self._start_early_stream_locked(job)
                            self._send_status(job, f"Reading your prompt on {b.get('name', bid)}...")
                            self._start_keepalive()
                    waiter = threading.Event()
                    threading.Thread(target=first_byte_watch, args=(waiter,), daemon=True).start()
                try:
                    resp = conn.getresponse()
                finally:
                    if waiter is not None:
                        waiter.set()
            except (OSError, http.client.HTTPException) as e:
                if job.preempt.is_set():
                    return "preempted", "paused"
                if job.cancel.is_set():
                    return "cancelled", "cancelled"
                fleet.mark_failed(bid, str(e) or e.__class__.__name__)
                return "fail", f"{b.get('name', bid)} unreachable ({e or e.__class__.__name__})"
            return self._relay(job, resp, b, bid, mid, rec, attempt, t_send)
        finally:
            job.conn = None
            with fleet.lock:
                m.in_flight = max(0, m.in_flight - 1)
            conn.close()

    def _relay(self, job, resp, b, bid, mid, rec, attempt, t_send):
        """Pass a machine's answer to the client, or return (kind, reason) to try again / elsewhere."""
        name = b.get("name", bid)
        if resp.status in RETRY_STATUSES or resp.status in (400, 404):
            data = resp.read()
            code, msg = None, data[:300].decode(errors="replace")
            try:
                err = json.loads(data).get("error")
                if isinstance(err, dict):
                    code, msg = err.get("code"), err.get("message") or msg
                elif err:
                    msg = str(err)
            except (ValueError, AttributeError):
                pass
            refused = self._thinking_refusal(mid, msg)
            if refused:
                return refused, f"{name}: refused the reasoning options ({msg[:120]})"
            if resp.status == 400 and self._has_thinking(job):
                return "plain", f"{name}: refused thinking options ({msg[:120]})"
            if resp.status != 400 or code in RETRY_CODES:
                # busy, can't switch models now, model or feature missing there, server trouble: next machine
                if resp.status in BUSY_STATUSES:
                    fleet.note_busy(bid, resp.getheader("Retry-After"))
                    return "busy", f"{name}: HTTP {resp.status} {msg}"
                if resp.status >= 500 or resp.status == 408:
                    fleet.mark_failed(bid, f"HTTP {resp.status}", hard=False)
                    if resp.status in (502, 503, 504) and code is None:
                        fleet._wake.set()  # might be going down: re-check soon
                return "fail", f"{name}: HTTP {resp.status} {msg}"
            # a genuine client error (e.g. prompt too long): the same request would fail everywhere
            rec.update(backend=name, model=mid, http_status=400, status="client_error", error=msg)
            if self._early:
                self._error(400, msg, code=code)
                return None
            try:
                self.send_response(400)
                self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-LocalLLM-Machine", name)
                self._cors()
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionError, OSError):
                pass
            return None
        if resp.status == 422 and self._has_thinking(job):  # schema validation (e.g. FastAPI servers)
            resp.read()
            return "plain", f"{name}: refused thinking options (HTTP 422)"
        is_sse = "event-stream" in (resp.getheader("Content-Type") or "")
        length = resp.getheader("Content-Length")
        # Background work is read completely before anything reaches the client, so it can step aside (and start
        # over later) without the client ever seeing half a reply.
        buffered = job.priority >= sched_mod.BACKGROUND
        if buffered:
            if job.stream:
                # IDEAS 2: headers and ": working" keep-alives flow at once, even when a machine took it straight
                # away (else the client sees nothing until the whole reply is done and may give up).
                self._start_early_stream(job)
            self._start_keepalive()
            parts, t_first, size = [], None, 0
            while True:
                try:
                    chunk = resp.read1(65536)
                except (OSError, http.client.HTTPException, ValueError) as e:
                    if job.preempt.is_set():
                        return "preempted", "paused"
                    if job.cancel.is_set():
                        return "cancelled", "cancelled"
                    fleet.mark_failed(bid, str(e), hard=False)
                    return "fail", f"{name}: connection lost mid-reply ({e})"
                if job.preempt.is_set():
                    return "preempted", "paused"
                if not chunk:
                    break
                if t_first is None and (not is_sse or _TOKEN_RE.search(chunk)):
                    t_first = time.time()
                parts.append(chunk)
                size += len(chunk)
            self._stop_keepalive()
            data = b"".join(parts)
            fleet.mark_ok(bid)
            rec.update(backend=name, backend_id=bid, model=mid, http_status=resp.status)
            with self._head_lock:
                early = self._early
                if not early:
                    self._head_sent = True
            if not early:
                try:
                    self._send_head(resp, name, mid, attempt, job, rec, length=len(data) if not is_sse else None)
                except (BrokenPipeError, ConnectionError, OSError):
                    rec["status"] = "client_gone"
                    return None
            chunked = self._early or is_sse
            if not self._write(data, chunked) or not self._write(b"", chunked, final=True):
                rec["status"] = "client_gone"
                return None
            self._finish_rec(rec, resp, data[-4096:] if is_sse else data, is_sse, t_send, t_first)
            return None
        # Commit to this machine: stream its answer to the client.
        rec.update(backend=name, backend_id=bid, model=mid, http_status=resp.status)
        with self._head_lock:
            self._stop_keepalive()  # a comment must never land in the middle of the machine's SSE events
            early = self._early
            if not early:
                self._head_sent = True
        if early:
            chunked = True
        else:
            try:
                self._send_head(resp, name, mid, attempt, job, rec, length=length if (length and not is_sse) else None)
            except (BrokenPipeError, ConnectionError, OSError):
                rec["status"] = "client_gone"
                return None
            chunked = not (length and not is_sse)
        buf, tail, t_first = bytearray(), b"", None
        while True:
            try:
                chunk = resp.read1(65536)
            except (OSError, http.client.HTTPException, ValueError) as e:
                if job.cancel.is_set():
                    rec["status"], rec["error"] = "cancelled", "cancelled from the dashboard"
                    msg = "This request was cancelled on the proxy dashboard."
                else:
                    rec["status"], rec["error"] = "error", f"connection lost mid-reply: {e}"
                    fleet.mark_failed(bid, str(e))
                    msg = f"{name} stopped responding mid-reply. Please retry."
                if is_sse or self._early:
                    err = json.dumps({"error": {"message": msg, "type": "upstream_interrupted"}})
                    self._write(f"data: {err}\n\ndata: [DONE]\n\n".encode(), chunked)
                self._write(b"", chunked, final=True)
                return None
            if not chunk:
                break
            if is_sse:
                if t_first is None and _TOKEN_RE.search(chunk):
                    t_first = time.time()
                tail = (tail + chunk)[-4096:]
            elif len(buf) < 8 * 1024 * 1024:
                buf.extend(chunk)
            if not self._write(chunk, chunked):
                rec["status"] = "client_gone"
                return None
        self._write(b"", chunked, final=True)
        fleet.mark_ok(bid)
        self._finish_rec(rec, resp, tail if is_sse else bytes(buf), is_sse, t_send, t_first)
        return None

    def _thinking_refusal(self, mid, msg):
        """"effort" (retry with a level the model named), "plain" (retry without thinking options) or None."""
        low = (msg or "").lower()
        if not self._has_thinking(None) or not any(w in low for w in ("reasoning", "thinking", "effort")):
            return None
        supported = reasoning.supported_from_message(msg) if "effort" in low else None
        if supported and mid not in self._effort_retried:
            self._effort_retried.add(mid)
            _learned_efforts[mid] = supported
            return "effort"
        return "plain"

    def _has_thinking(self, job):
        b = getattr(self, "_req_body", None) or {}
        ctk = b.get("chat_template_kwargs")
        return not self._plain and (any(f in b for f in _THINKING_FIELDS) or
                                    (isinstance(ctk, dict) and any(f in ctk for f in ("enable_thinking", "thinking", "reasoning_effort"))))

    def _send_head(self, resp, name, mid, attempt, job, rec, length=None):
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("content-length", "transfer-encoding", "connection", "access-control-allow-origin",
                                 "access-control-allow-methods", "access-control-allow-headers",
                                 "access-control-expose-headers", "date", "server"):
                self.send_header(k, v)
        self.send_header("X-LocalLLM-Machine", name)
        self.send_header("X-LocalLLM-Model", mid)
        self.send_header("X-LocalLLM-Failovers", str(attempt))
        self.send_header("X-LocalLLM-Priority", sched_mod.PRIORITY_NAMES.get(job.priority, str(job.priority)))
        self.send_header("X-LocalLLM-Queue-Ms", str(rec.get("queue_ms") or 0))
        self._queue_headers()
        self._cors()
        if length is not None:
            self.send_header("Content-Length", str(length))
        else:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _finish_rec(self, rec, resp, data, is_sse, t_send, t_first):
        rec["status"] = "ok" if resp.status < 400 else "client_error"
        text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
        p = re.findall(r'"prompt_tokens"\s*:\s*(\d+)', text)
        c = re.findall(r'"completion_tokens"\s*:\s*(\d+)', text)
        rec["prompt_tokens"] = int(p[-1]) if p else None
        rec["completion_tokens"] = int(c[-1]) if c else None
        k = re.findall(r'"cached_tokens"\s*:\s*(\d+)', text)
        rec["cached_tokens"] = int(k[-1]) if k else None
        if t_first and is_sse:
            rec["ttft_ms"] = int((t_first - t_send) * 1000)
            rec["gen_ms"] = int((time.time() - t_first) * 1000)
        if resp.status >= 400:
            rec["error"] = text[:300]

    def _write(self, data, chunked, final=False):
        try:
            with self._wlock:
                if chunked:
                    if data:
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    if final:
                        self.wfile.write(b"0\r\n\r\n")
                elif data:
                    self.wfile.write(data)
                self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionError, OSError):
            return False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4096   # hundreds of clients may connect at the same moment


def main():
    global cloud_gw
    store.init()
    threading.Thread(target=state.flush_loop, daemon=True).start()
    try:
        cloud_gw = cloudroute.CloudGateway(DATA_DIR, os.path.join(DATA_DIR, "requests.db"), state, bool(ADMIN_KEY),
                                           ask_local, ask_local, notify=lambda k, t, x: alerts.notify(k, t, x),
                                           log_event=store.log_event)
        if cloud_gw.settings().get("enabled") and cloud_gw.problems():
            store.log_event("cloud", "cloud models are on but not usable: " + "; ".join(cloud_gw.problems()))
    except Exception as e:  # noqa: BLE001  (the local proxy must run even if the cloud part can't start)
        sys.stderr.write(f"cloud features unavailable: {e!r}\n")
        cloud_gw = None
    store.prune()
    store.log_event("start", f"LocalLLMProxy {VERSION} started on port {LISTEN_PORT}")
    threading.Thread(target=fleet.loop, daemon=True).start()
    threading.Thread(target=alert_loop, daemon=True).start()
    srv = Server((LISTEN_HOST, LISTEN_PORT), Handler)
    sys.stderr.write(f"LocalLLMProxy listening on http://{LISTEN_HOST}:{LISTEN_PORT}  (data: {DATA_DIR})\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()
