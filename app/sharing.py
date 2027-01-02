"""Sharing the figures (figures.py) with other programs. Everything here is off until the owner switches it on.

- /v1/stats and /v1/stats/stream read them with a key that is made for this and opens nothing else ("llmstats_...").
- /v1/models/info says what each model is good for, costs and does (modelinfo.py), with a key for that and nothing else
  ("llmmodels_...").
- Prometheus reads /metrics with the key for figures: counters and distributions since the proxy started.
- Home Assistant and others get them through an MQTT broker (mqtt.py).

Settings live in the state under "share"; keys only as fingerprints, the broker's password only encrypted.
"""
import collections
import hashlib
import hmac
import json
import re
import secrets
import threading
import time

import figures as figures_mod
import mqtt as mqtt_mod

KEY_PREFIX = "llmstats_"
MODELS_PREFIX = "llmmodels_"
# What a key made here is for: how it starts, the only addresses it opens, and how a refusal says that. A key of one sort opens
# nothing of the other.
KEY_SORTS = {
    "figures": (KEY_PREFIX, ("/v1/stats", "/v1/stats/stream", "/metrics"), "This key only reads the figures", "stats_key_only"),
    "models": (MODELS_PREFIX, ("/v1/models/info",), "This key only reads what is known about the models", "models_key_only"),
}
MAX_KEYS = 50
MAX_READERS = 20
AT_LEAST = 55            # seconds: a reader hears something at least this often
LOOK = 2.0               # seconds between two looks for a change
WAIT_STEPS = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900, 1800)
FIRST_STEPS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 60, 180, 600)
SPEED_STEPS = (2, 5, 10, 20, 30, 50, 75, 100, 150, 250, 500, 1000, 5000)


class Distribution:
    def __init__(self, steps):
        self.steps, self.counts, self.sum, self.n = steps, [0] * len(steps), 0.0, 0

    def add(self, v):
        self.n += 1
        self.sum += v
        for i, s in enumerate(self.steps):
            if v <= s:
                self.counts[i] += 1

    def join(self, other):
        self.n += other.n
        self.sum += other.sum
        self.counts = [a + b for a, b in zip(self.counts, other.counts)]


class Counters:
    """For Prometheus: everything since the proxy started. An import or deleted records never change them."""
    DIST = (("wait_seconds", "how long requests waited in line", WAIT_STEPS), ("first_word_seconds", "time to the first word of streamed answers", FIRST_STEPS),
            ("read_tokens_per_second", "how fast prompts are read", SPEED_STEPS), ("write_tokens_per_second", "how fast answers are written", SPEED_STEPS))

    def __init__(self, names):
        self.names, self.lock = names, threading.Lock()
        self.rows = {}           # (model, backend_id, backend, provider) -> [Counter, {name: Distribution}]

    def add(self, rec):
        if rec.get("internal"):
            return
        r = collections.defaultdict(lambda: None, rec)
        key = (r["model"], r["backend_id"], r["backend"], r["provider"])
        with self.lock:
            if key not in self.rows and len(self.rows) >= 1000:
                key = (None, None, None, None)
            n, dist = self.rows.setdefault(key, (collections.Counter(), {name: Distribution(steps) for name, _h, steps in self.DIST}))
            status = r["status"]
            n["ok" if status == "ok" else "error" if status == "error" else "other"] += 1
            n["cost"] += r["cost_usd"] or 0.0
            if r["queue_ms"] is not None:
                dist["wait_seconds"].add(r["queue_ms"] / 1000.0)
            if status == "ok":
                n["in"] += r["prompt_tokens"] or 0
                n["out"] += r["completion_tokens"] or 0
                n["cached"] += r["cached_tokens"] or 0
                if r["ttft_ms"] is not None:
                    dist["first_word_seconds"].add(r["ttft_ms"] / 1000.0)
                read, write = figures_mod.speeds(r)
                if read is not None:
                    dist["read_tokens_per_second"].add(read)
                if write is not None:
                    dist["write_tokens_per_second"].add(write)

    def text(self):
        """The Prometheus lines, with the names for sharing."""
        joined = {}
        with self.lock:
            for (model, bid, name, provider), (n, dist) in self.rows.items():
                key = (self.names.model(model) or "", self.names.place({"backend_id": bid, "backend": name, "provider": provider}) or "")
                have = joined.setdefault(key, (collections.Counter(), {x: Distribution(steps) for x, _h, steps in self.DIST}))
                have[0].update(n)
                for x in dist:
                    have[1][x].join(dist[x])
        rows = sorted(joined.items())
        out = []

        def head(name, sort, help_):
            out.append(f"# HELP llmproxy_{name} {help_}")
            out.append(f"# TYPE llmproxy_{name} {sort}")

        def lab(key, **more):
            return "{" + ",".join(f'{k}="{escape(v)}"' for k, v in dict({"model": key[0], "machine": key[1]}, **more).items()) + "}"
        head("requests_total", "counter", "requests since the proxy started")
        out += [f"llmproxy_requests_total{lab(k, result=x)} {n[x]}" for k, (n, _d) in rows for x in ("ok", "error", "other")]
        head("tokens_total", "counter", "tokens since the proxy started: read (in), of these from the cache (cached), and written (out)")
        out += [f"llmproxy_tokens_total{lab(k, direction=x)} {n[x]}" for k, (n, _d) in rows for x in ("in", "cached", "out")]
        head("cost_usd_total", "counter", "what cloud models cost since the proxy started, in US dollars")
        out += [f"llmproxy_cost_usd_total{lab(k)} {round(n['cost'], 9):.9g}" for k, (n, _d) in rows]
        for name, help_, _steps in self.DIST:
            head(name, "histogram", help_)
            for k, (_n, dist) in rows:
                d = dist[name]
                out += [f"llmproxy_{name}_bucket{lab(k, le=f'{s:g}')} {c}" for s, c in zip(d.steps, d.counts)]
                out += [f"llmproxy_{name}_bucket{lab(k, le='+Inf')} {d.n}", f"llmproxy_{name}_sum{lab(k)} {d.sum:.9g}", f"llmproxy_{name}_count{lab(k)} {d.n}"]
        return out


def escape(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def sort_of(key):
    """Which sort of key made here this is, or None for any other key."""
    return next((sort for sort, (prefix, *_x) in KEY_SORTS.items() if (key or "").startswith(prefix)), None)


class Sharing:
    def __init__(self, state, store, figures, names, data_dir, box, log_event, version):
        """box() -> secretbox.Box or None, for the broker's password."""
        self.state, self.store, self.figures, self.names, self.box = state, store, figures, names, box
        self.log_event, self.version = log_event, version
        self.counters = Counters(names)
        self.model_info = None                             # modelinfo.ModelInfo, for the preview
        self.used = {}                                     # key id -> when it was last used
        self.cond = threading.Condition()
        self.news = (0, None)                              # (number, snapshot): what readers wait for
        self.readers = 0
        self.wanted = 0                                    # somebody listens: the figures have to be looked at
        self.mqtt = mqtt_mod.Sender(self, data_dir)
        threading.Thread(target=self._look, daemon=True, name="figures").start()

    # ------------------------------------------------------------------ settings
    def settings(self):
        s = self.state.view("share") or {}
        return {"enabled": bool(s.get("enabled")), "prometheus": bool(s.get("prometheus")), "keys": s.get("keys") or {}, "names": s.get("names") or {},
                "mqtt": dict(mqtt_mod.DEFAULTS, **(s.get("mqtt") or {}))}

    def key_ok(self, key, sort="figures"):
        """Is this a key of this sort, and is sharing on?"""
        s = self.settings()
        if not s["enabled"] or sort_of(key) != sort:
            return False
        mark = hashlib.sha256(key.encode()).hexdigest()
        for kid, k in s["keys"].items():
            if (k.get("for") or "figures") == sort and hmac.compare_digest(k.get("sha256") or "", mark):
                self.used[kid] = int(time.time())
                return True
        return False

    def ident(self):
        """A random name for this proxy in topics: says nothing about the computer or its owner."""
        i = (self.state.view("share") or {}).get("id")
        if not i:
            self.state.update(lambda d: d["share"].setdefault("id", secrets.token_hex(4)))
            i = self.state.view("share")["id"]
        return i

    def overview(self):
        """For the Settings page."""
        s = self.settings()
        m = dict(s["mqtt"])
        m["has_password"] = bool(m.pop("password", None))
        backends = self.state.view("backends") or {}
        return {"enabled": s["enabled"], "prometheus": s["prometheus"], "readers": self.readers, "mqtt": m, "mqtt_status": self.mqtt.status(), "can_encrypt": self.box() is not None,
                "keys": sorted(({"id": i, "name": k.get("name"), "for": k.get("for") or "figures", "created": k.get("created"), "last_used": self.used.get(i)} for i, k in s["keys"].items()), key=lambda k: k["created"] or 0),
                "machines": [{"id": b, "real": v.get("name") or b, "name": (s["names"].get("machines") or {}).get(b, ""), "shared_as": self.names.machine(b), "paused": not v.get("enabled", True)} for b, v in figures_mod.working_first(backends)]}

    def preview(self):
        """Exactly what each receiver gets, made by the same code."""
        snap = self.figures.snapshot()
        return {"json": snap, "models": self.model_info.info() if self.model_info else None, "prometheus": "\n".join(self.counters.text()), "mqtt": [{"topic": t, "payload": p} for t, p in self.mqtt.messages(snap)]}

    def admin(self, action, method, body):
        """(status, answer) for /api/share/<action>. Raises ValueError with a text for the owner."""
        if action == "" and method == "GET":
            return 200, self.overview()
        if action == "preview" and method == "GET":
            return 200, self.preview()
        if action == "settings" and method == "POST":
            new = {k: bool(body[k]) for k in ("enabled", "prometheus") if k in body}
            self.state.update(lambda d: d["share"].update(new))
            self.log_event("config", "sharing of figures: " + ", ".join(f"{k} {'on' if v else 'off'}" for k, v in new.items()))
        elif action == "keys" and method == "POST":
            name = re.sub(r"[^\w .\-]+", "-", str(body.get("name") or "")).strip(" -")[:48]
            if not name:
                raise ValueError("Say what the key is for, e.g. Grafana.")
            if len(self.settings()["keys"]) >= MAX_KEYS:
                raise ValueError(f"There are {MAX_KEYS} keys already. Delete one that isn't used.")
            sort = str(body.get("for") or "figures")
            if sort not in KEY_SORTS:
                raise ValueError("a key is for figures or for models")
            key, kid = KEY_SORTS[sort][0] + secrets.token_urlsafe(24), secrets.token_hex(6)
            self.state.update(lambda d: d["share"].setdefault("keys", {}).__setitem__(kid, {"name": name, "for": sort, "sha256": hashlib.sha256(key.encode()).hexdigest(), "created": int(time.time())}))
            self.log_event("config", f"key for {sort} created: {name}")
            return 200, {"ok": True, "id": kid, "key": key}
        elif action == "keys" and method == "DELETE":
            kid = str(body.get("id") or "")
            gone = self.settings()["keys"].get(kid)
            if not gone:
                raise ValueError("unknown key")
            self.state.update(lambda d: d["share"]["keys"].pop(kid, None))
            self.log_event("config", f"key for {gone.get('for') or 'figures'} deleted: {gone.get('name')}")
        elif action == "names" and method == "POST":
            self._save_name(str(body.get("id") or ""), str(body.get("name") or "").strip())
        elif action == "mqtt" and method == "POST":
            self._save_mqtt(body)
        else:
            return 404, {"ok": False, "error": f"unknown action share/{action}"}
        self.figures.forget()
        self.mqtt.wake()
        return 200, {"ok": True}

    def _save_name(self, bid, name):
        backends = self.state.view("backends") or {}
        if bid not in backends:
            raise ValueError("unknown machine")
        if name:
            problem = figures_mod.label_problem(name, self.names.privacy())
            if problem:
                raise ValueError(f"Not a good name for sharing: {problem}.")
            others = {self.names.machine(b).casefold() for b in backends if b != bid}
            if name.casefold() in others or re.match(r"(?i)^(?:machine \d+|cloud\b.*|former machines)$", name):
                raise ValueError("Another machine is called that already.")
        self.state.update(lambda d: d["share"].setdefault("names", {}).setdefault("machines", {}).__setitem__(bid, name))

    def _save_mqtt(self, body):
        m = self.settings()["mqtt"]
        for k in ("host", "user", "prefix"):
            if k in body:
                m[k] = str(body[k] or "").strip()
        for k in ("enabled", "tls"):
            if k in body:
                m[k] = bool(body[k])
        if "port" in body:
            m["port"] = int(body["port"] or 0)
        m["prefix"] = m["prefix"].strip("/") or mqtt_mod.DEFAULTS["prefix"]
        problem = mqtt_mod.problem(m)
        if problem:
            raise ValueError(problem)
        if "password" in body:                             # "" removes it; left out: stays
            pw = str(body["password"] or "")
            if pw and self.box() is None:
                raise ValueError("The password can't be stored encrypted: set PROXY_VAULT_KEY first (docs/SHARING.md), or use a broker without a password.")
            m["password"] = self.box().seal_text(pw, b"mqtt") if pw else ""
        self.state.update(lambda d: d["share"].__setitem__("mqtt", m))
        self.log_event("config", f"MQTT for the figures: {'on' if m['enabled'] else 'off'}")

    # ------------------------------------------------------------------ who listens
    def listen(self, on):
        with self.cond:
            self.wanted += 1 if on else -1
            self.cond.notify_all()

    def _look(self):
        """Looks for changes, but only while somebody listens."""
        last, sent = None, 0.0
        while True:
            with self.cond:
                while self.wanted <= 0:
                    self.cond.wait()
            try:
                snap = self.figures.snapshot()
                same = dict(snap, generated=0)
                now = time.time()
                if same != last or now - sent >= AT_LEAST:
                    last, sent = same, now
                    with self.cond:
                        self.news = (self.news[0] + 1, snap)
                        self.cond.notify_all()
            except Exception as e:  # noqa: BLE001  (sharing must never hurt anything else)
                self.problem = repr(e)
            time.sleep(LOOK)

    def wait(self, seen, seconds):
        """(number, snapshot) newer than `seen`, or the same number after that many seconds."""
        with self.cond:
            if self.news[0] == seen:
                self.cond.wait(seconds)
            return self.news

    def stream(self, send, gone, allowed):
        """Server-sent events until the reader is gone. send(bytes) -> False when it couldn't be sent."""
        seen = None
        self.listen(True)
        try:
            seen = self.news[0]
            if not send(sse(self.figures.snapshot())):
                return
            while not gone() and allowed():
                number, snap = self.wait(seen, 1.0)
                if number != seen and snap is not None:
                    seen = number
                    if not send(sse(snap)):
                        return
        finally:
            self.listen(False)

    def enter(self):
        with self.cond:
            if self.readers >= MAX_READERS:
                return False
            self.readers += 1
            return True

    def leave(self):
        with self.cond:
            self.readers -= 1


def sse(snap):
    return f"event: figures\ndata: {json.dumps(snap, separators=(',', ':'))}\n\n".encode()
