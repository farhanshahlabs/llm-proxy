"""The proxy's figures for other programs: sums and measurements, and nothing else.

One place decides what may be shared, for every way of sharing (JSON address, live stream, Prometheus, MQTT):

- Only the columns in COLUMNS are ever read from the request records. Who asked, addresses, error texts, what was asked
  for and events are not among them, so no mistake further on can share them.
- Names: a machine is called "Machine 1" until the owner gives it a name for sharing. A model keeps its id only when the
  patterns that check a cloud request find nothing private in it (a path with a user name, a word from "always hide");
  else it is "Model 1". Client-made texts are never used as a name.
- snapshot() has fixed fields (FIELDS). A test puts made-up secrets into every column and looks for them in every way out.

Block adds up requests; Figures makes the snapshot and remembers it for a few seconds; Counters is for Prometheus: it counts
from the start of the proxy, so deleting old records or importing never changes it. Standard library only, Python 3.9+.
"""
import json
import re
import sqlite3
import threading
import time

from privacykit import sanitize
from store import percentile

FORMAT = 1
COLUMNS = ("ts", "model", "backend", "backend_id", "provider", "status", "latency_ms", "ttft_ms", "gen_ms", "prompt_tokens",
           "completion_tokens", "cached_tokens", "queue_ms", "cost_usd")
# What a block of figures holds. Times in seconds, speeds in tokens per second, cost in US dollars (cloud models).
FIELDS = ("requests", "ok", "errors", "tokens_in", "tokens_out", "cached_tokens", "cost_usd", "wait_s", "wait_s_slow", "first_word_s",
          "first_word_s_slow", "read_tps", "read_tps_slow", "write_tps", "write_tps_slow")
LONG_READ = 500          # new tokens in a prompt from which the time to the first word says how fast a machine reads
SLOW = 90                # "slow": one request in ten takes this long or longer (speeds: is this slow or slower)
_PLAIN = re.compile(r"^(?![~/\\])(?!.*(?:\.\.|\\|/(?:home|users)/))[\w][\w.\-:/+@ ()]{0,119}$", re.I)


def label_problem(text, privacy=None):
    """Why this can't be used as a name for sharing, or None."""
    t = (text or "").strip()
    if not t:
        return "a name is needed"
    if len(t) > 60 or not re.match(r"^[^\W_][\w .,\-+()/#&]*$", t):
        return "letters, digits, blanks and . , - + ( ) / # & only, 60 at most"
    if re.search(r"[^\W\d_]\.[^\W\d_]{2}", t):
        return "it looks like the address of a computer"
    found = sanitize.scan_text(t, privacy) or sanitize.scan_text("name: " + t, privacy)
    if found:
        return f"the privacy check would hide {', '.join(repr(f['text']) for f in found[:3])} in it"
    return None


def working_first(backends):
    """[(id, machine)] for the pages: the working ones in their order, then the paused ones."""
    return sorted(backends.items(), key=lambda item: not item[1].get("enabled", True))


class Names:
    """Names for sharing. The numbers are kept in the state ("share"), so "Machine 2" stays the same machine."""

    def __init__(self, state, privacy):
        """privacy() -> the privacy settings, with the owner's words that are always hidden."""
        self.state, self.privacy = state, privacy
        self._clean = {}
        self._clean_for = None

    def _number(self, sort, key):
        n = ((self.state.view("share") or {}).get("numbers") or {}).get(sort, {}).get(key)
        if n is None:
            def put(d):
                have = d["share"].setdefault("numbers", {}).setdefault(sort, {})
                have.setdefault(key, max(have.values(), default=0) + 1)
            self.state.update(put, defer=True)
            n = self.state.view("share")["numbers"][sort][key]
        return n

    def _label(self, sort, key):
        t = ((self.state.view("share") or {}).get("names") or {}).get(sort, {}).get(key)
        return t if t and self._ok(t, label_problem) else None

    def mark(self):
        """Changes when the owner changes what is hidden or how something is called."""
        return json.dumps([self.privacy() or {}, (self.state.view("share") or {}).get("names")], sort_keys=True, default=str)

    def _ok(self, text, problem):
        privacy = self.privacy() or {}
        mark = json.dumps(privacy, sort_keys=True, default=str)
        if mark != self._clean_for:                        # the owner changed what is always hidden
            self._clean, self._clean_for = {}, mark
        key = (text, problem.__name__)
        if key not in self._clean:
            self._clean[key] = problem(text, privacy) is None
        return self._clean[key]

    def may_show(self, text, problem):
        """problem(text, privacy) -> why others must not see the text, or None. Remembered until the owner changes what is hidden."""
        return self._ok(text, problem)

    def machine(self, bid, name=None):
        backends = self.state.view("backends") or {}
        if bid not in backends:                            # records from before 4.0 know only the name
            bid = next((b for b, v in backends.items() if name and v.get("name") == name), None)
        if bid is None:
            return "Former machines"
        return self._label("machines", bid) or f"Machine {self._number('machines', bid)}"

    def model(self, mid):
        if not mid:
            return None
        return self._label("models", mid) or (mid if self._ok(mid, model_problem) else f"Model {self._number('models', mid)}")

    def place(self, row):
        """The machine of a request, or the cloud provider."""
        if row["provider"]:
            p = str(row["provider"])
            return "Cloud: " + (p if p in ("openai", "anthropic", "deepseek", "openrouter", "claude_code") else "other")
        if row["backend"] or row["backend_id"]:
            return self.machine(row["backend_id"], row["backend"])
        return None


def model_problem(mid, privacy=None):
    if not _PLAIN.match(mid):
        return "looks like a path"
    if sanitize.scan_text(mid, privacy) or any(sanitize.scan_text(part, privacy) for part in re.split(r"[/:]", mid)):
        return "the privacy check would hide something in it"
    return None


class Block:
    """Adds up requests."""
    __slots__ = ("requests", "ok", "errors", "tin", "tout", "cached", "cost", "wait", "first", "read", "write")

    def __init__(self):
        self.requests = self.ok = self.errors = self.tin = self.tout = self.cached = 0
        self.cost = 0.0
        self.wait, self.first, self.read, self.write = [], [], [], []

    def add(self, r):
        self.requests += 1
        if r["queue_ms"] is not None:
            self.wait.append(r["queue_ms"] / 1000.0)
        self.cost += r["cost_usd"] or 0.0                  # an interrupted answer costs too
        if r["status"] == "error":
            self.errors += 1
        if r["status"] != "ok":
            return
        self.ok += 1
        tin, tout, cached = r["prompt_tokens"] or 0, r["completion_tokens"] or 0, r["cached_tokens"] or 0
        self.tin += tin
        self.tout += tout
        self.cached += cached
        read, write = speeds(r)
        if r["ttft_ms"] is not None:
            self.first.append(r["ttft_ms"] / 1000.0)
        if read is not None:
            self.read.append(read)
        if write is not None:
            self.write.append(write)

    def figures(self):
        def at(values, p, digits):
            v = percentile(values, p)
            return None if v is None else round(v, digits)
        out = dict(requests=self.requests, ok=self.ok, errors=self.errors, tokens_in=self.tin, tokens_out=self.tout, cached_tokens=self.cached,
                   cost_usd=round(self.cost, 6), wait_s=at(self.wait, 50, 2), wait_s_slow=at(self.wait, SLOW, 2),
                   first_word_s=at(self.first, 50, 2), first_word_s_slow=at(self.first, SLOW, 2),
                   read_tps=at(self.read, 50, 1), read_tps_slow=at(self.read, 100 - SLOW, 1),
                   write_tps=at(self.write, 50, 1), write_tps_slow=at(self.write, 100 - SLOW, 1))
        return {k: out[k] for k in FIELDS}


def speeds(r):
    """(tokens read per second, tokens written per second) of one streamed request; None where it says nothing."""
    read = write = None
    new = (r["prompt_tokens"] or 0) - (r["cached_tokens"] or 0)
    if r["ttft_ms"] and new >= LONG_READ:
        read = new / (r["ttft_ms"] / 1000.0)
    if r["gen_ms"] and (r["completion_tokens"] or 0) > 1:
        write = (r["completion_tokens"] - 1) / (r["gen_ms"] / 1000.0)
    return read, write


def _rows(path, since, until=None):
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        # internal = the gatekeeper's own checks on local models: not client traffic
        yield from c.execute(f"SELECT {', '.join(COLUMNS)} FROM requests WHERE ts >= ? AND ts < ? AND COALESCE(internal, 0) = 0 ORDER BY ts",
                             (int(since), int(until if until is not None else 1 << 60)))
    finally:
        c.close()


def measured(store, names, days=7, now=None):
    """For each model on each machine, from the requests of the last days: [{"model", "machine", **FIELDS}], most used first."""
    store.flush()
    blocks, known = {}, {}
    for r in _rows(store.path, (now or time.time()) - days * 86400):
        if r["model"]:
            key = (r["model"], r["backend_id"], r["backend"], r["provider"])
            if key not in known:
                known[key] = names.model(r["model"]), names.place(r) or "Former machines"
            blocks.setdefault(known[key], Block()).add(r)
    out = [dict({"model": model, "machine": machine}, **b.figures()) for (model, machine), b in blocks.items()]
    return sorted(out, key=lambda x: (-x["requests"], x["model"], x["machine"]))


def _midnight(t, back=0):
    lt = time.localtime(t)
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - back, 0, 0, 0, 0, 0, -1)))     # right also when the clocks change


class Figures:
    """The snapshot, shared by all readers. What changes with every request (today, the last 24 hours) is worked out anew at
    most every NEW seconds and only after a change; the last 30 days at most every OLD seconds."""
    NEW, OLD = 2.0, 60.0

    def __init__(self, store, names, live, version):
        """live() -> {"waiting", "running", "oldest_wait_s", "machines": [(id, online)]}"""
        self.store, self.names, self.live, self.version = store, names, live, version
        self.lock = threading.Lock()
        self._short = self._long = self._mark = None       # (time, changes of the store, data)

    def forget(self):
        """After an import or a change of names."""
        with self.lock:
            self._short = self._long = None

    def snapshot(self, now=None):
        fixed = now is not None
        now = now or time.time()
        live = self.live()
        with self.lock:
            changes, mark = self.store.changes, self.names.mark()
            if mark != self._mark:                         # a word that is hidden from now on is gone at once
                self._short = self._long = None
                self._mark = mark
            if fixed or self._short is None or now - self._short[0] >= (self.NEW if changes != self._short[1] else self.OLD) or _midnight(now) != self._short[2]["midnight"]:
                self._short = (now, changes, self._work_out_short(now))
            if fixed or self._long is None or now - self._long[0] >= self._long[3] or _midnight(now) != self._long[2]["midnight"]:
                t0 = time.time()
                data = self._work_out_long(now)
                self._long = (now, changes, data, max(self.OLD, 20 * (time.time() - t0)))     # a big history: less often
            short, long = self._short[2], self._long[2]
        online = {self.names.machine(b): bool(on) for b, on in live["machines"]}
        empty = Block().figures()
        machines = [{"name": n, "online": online.get(n), "today": short["machines"].get(n, empty), "7d": long["machines"].get(n, empty)}
                    for n in sorted(set(online) | set(short["machines"]) | set(long["machines"]), key=_natural)]
        models = [{"name": n, "today": short["models"].get(n, empty), "7d": long["models"].get(n, empty)}
                  for n in sorted(set(short["models"]) | set(long["models"]), key=_natural)]
        return {"format": FORMAT, "generated": int(now), "proxy_version": self.version,
                "now": {"waiting": int(live["waiting"]), "running": int(live["running"]), "oldest_wait_s": round(float(live["oldest_wait_s"]), 1),
                        "machines": len(live["machines"]), "machines_online": sum(1 for _b, on in live["machines"] if on)},
                "totals": {"today": short["today"], "7d": long["7d"], "30d": long["30d"]},
                "course": {"hours": short["hours"], "days": long["days"]},
                "models": models, "machines": machines, "models_on_machines": long["pairs"]}

    def _work_out_short(self, now):
        self.store.flush()
        midnight = _midnight(now)
        hour0 = int(now) // 3600 * 3600 - 23 * 3600
        today, hours, models, machines = Block(), [Block() for _ in range(24)], {}, {}
        known = {}
        for r in _rows(self.store.path, min(midnight, hour0)):
            i = (r["ts"] - hour0) // 3600
            if 0 <= i < 24:
                hours[i].add(r)
            if r["ts"] >= midnight:
                today.add(r)
                self._sort(r, models, machines, known)
        return {"midnight": midnight, "today": today.figures(), "hours": [dict({"t": hour0 + i * 3600}, **b.figures()) for i, b in enumerate(hours)],
                "models": {k: b.figures() for k, b in models.items()}, "machines": {k: b.figures() for k, b in machines.items()}}

    def _work_out_long(self, now):
        self.store.flush()
        starts = [_midnight(now, back) for back in range(29, -1, -1)]
        week = _midnight(now, 6)
        month, seven, days, models, machines = Block(), Block(), [Block() for _ in starts], {}, {}
        known = {}
        i = 0
        for r in _rows(self.store.path, starts[0]):
            while i < 29 and r["ts"] >= starts[i + 1]:
                i += 1
            days[i].add(r)
            month.add(r)
            if r["ts"] >= week:
                seven.add(r)
                self._sort(r, models, machines, known)
        return {"midnight": starts[-1], "7d": seven.figures(), "30d": month.figures(), "days": [dict({"t": t}, **b.figures()) for t, b in zip(starts, days)],
                "models": {k: b.figures() for k, b in models.items()}, "machines": {k: b.figures() for k, b in machines.items()},
                "pairs": measured(self.store, self.names, 7, now)}

    def _sort(self, r, models, machines, known):
        key = (r["model"], r["backend_id"], r["backend"], r["provider"])
        if key not in known:                               # judging a name takes longer than adding up
            known[key] = self.names.model(r["model"]), self.names.place(r)
        model, machine = known[key]
        if model:
            models.setdefault(model, Block()).add(r)
        if machine:
            machines.setdefault(machine, Block()).add(r)


def _natural(name):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", name)]
