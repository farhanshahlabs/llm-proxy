"""SQLite request log + events + statistics for LocalLLMProxy. Standard library only, Python 3.9+."""

import hashlib
import secrets
import sqlite3
import threading
import time

# range -> (span seconds, bucket seconds)
RANGES = {"1h": (3600, 60), "6h": (6 * 3600, 600), "24h": (24 * 3600, 1800), "7d": (7 * 86400, 3 * 3600),
          "30d": (30 * 86400, 86400), "all": (None, None)}   # all: from the first request; bucket by span
RETENTION_DAYS = 90
GROUPS = {"backend": "backend", "machine": "backend", "model": "model", "tag": "tag", "category": "category",
          "priority": "priority"}
# What the figures need of each request, and where it is in the row
_AT = {name: i for i, name in enumerate(("ts", "status", "model", "backend", "category", "priority", "tag", "ip", "client",
                                         "latency_ms", "queue_ms", "ttft_ms", "gen_ms", "prompt_tokens", "completion_tokens", "cached_tokens", "failovers", "preempted"))}
(_TS, _STATUS, _MODEL, _BACKEND, _CATEGORY, _PRIORITY, _TAG, _IP, _CLIENT,
 _LATENCY_MS, _QUEUE_MS, _TTFT_MS, _GEN_MS, _PROMPT_TOKENS, _COMPLETION_TOKENS, _CACHED_TOKENS, _FAILOVERS, _PREEMPTED) = _AT.values()
_NEW_COLUMNS = {"tag": "TEXT", "ip": "TEXT", "priority": "INTEGER", "category": "TEXT", "queue_ms": "INTEGER",
                "preempted": "INTEGER", "cached_tokens": "INTEGER",
                # 4.0
                "backend_id": "TEXT", "busy_retries": "INTEGER", "provider": "TEXT", "account": "TEXT",
                "cost_usd": "REAL", "verdict": "TEXT", "findings": "TEXT", "internal": "INTEGER",
                # 4.0.1
                "thinking": "TEXT",
                # 4.4: a name of its own for each record, so that an import (history.py) adds none twice
                "uid": "TEXT"}
EVENT_RETENTION_DAYS = 365   # incidents are few and explain outages long after: keep them longer than requests


def percentile(values, p):
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def old_uid(*values):
    """The name of a record from before 4.4: always the same for the same record, also in a copy of the database."""
    return hashlib.sha256(repr(values).encode()).hexdigest()[:16]


def name_records(c):
    """Give the records without a name theirs: from before 4.4, or written by something else."""
    c.create_function("old_uid", -1, old_uid, deterministic=True)
    c.execute("UPDATE requests SET uid = old_uid(id, ts, model, backend, status, latency_ms, prompt_tokens, completion_tokens) WHERE uid IS NULL")
    c.execute("UPDATE events SET uid = old_uid(id, ts, kind, text) WHERE uid IS NULL")


def _r(x, n=1):
    return None if x is None else round(x, n)


def cost_of(prompt, completion, price):
    """USD for token counts at {"in": $/1M, "out": $/1M}."""
    if not price:
        return 0.0
    return ((prompt or 0) * float(price.get("in") or 0) + (completion or 0) * float(price.get("out") or 0)) / 1e6


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.changes = 0                   # goes up with every recorded request: has anything changed since I looked?
        # Writes are queued and committed in batches by one thread (one commit per request doesn't scale to
        # hundreds of clients). Readers flush the queue first, so stats are always up to date.
        self._queue = []
        self._qlock = threading.Lock()
        self._flushing = threading.Lock()  # taking the queue and writing it is one thing: who flushes meanwhile waits
        self._qevent = threading.Event()
        threading.Thread(target=self._writer, daemon=True, name="store-writer").start()

    def _writer(self):
        while True:
            self._qevent.wait(0.5)
            self._qevent.clear()
            self.flush()

    def flush(self):
        """After this, everything that was logged before is in the database, also what another thread was just writing."""
        with self._flushing:
            self._flush()

    def _flush(self):
        with self._qlock:
            batch, self._queue = self._queue, []
        if not batch:
            return
        try:
            with self.lock:
                c = self._conn()
                try:
                    for sql, params in batch:
                        c.execute(sql, params)
                    c.commit()
                finally:
                    c.close()
        except sqlite3.OperationalError:       # locked for longer than the time limit, disk full: try again later
            with self._qlock:
                self._queue = (batch + self._queue)[-50000:]
        except sqlite3.Error:
            pass  # stats must never break routing

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def init(self):
        with self.lock:
            c = self._conn()
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("""CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, requested TEXT, model TEXT,
                    backend TEXT, status TEXT, http_status INTEGER, latency_ms INTEGER, ttft_ms INTEGER,
                    gen_ms INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, failovers INTEGER,
                    tried TEXT, stream INTEGER, client TEXT, error TEXT)""")
                have = {r[1] for r in c.execute("PRAGMA table_info(requests)")}
                for col, typ in _NEW_COLUMNS.items():
                    if col not in have:
                        c.execute(f"ALTER TABLE requests ADD COLUMN {col} {typ}")
                c.execute("""CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT, text TEXT)""")
                if "uid" not in {r[1] for r in c.execute("PRAGMA table_info(events)")}:
                    c.execute("ALTER TABLE events ADD COLUMN uid TEXT")
                name_records(c)
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_req_uid ON requests(uid) WHERE uid IS NOT NULL")
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ev_uid ON events(uid) WHERE uid IS NOT NULL")
                c.execute("CREATE INDEX IF NOT EXISTS idx_req_ts ON requests(ts)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_ev_ts ON events(ts)")
                c.commit()
            finally:
                c.close()

    def _write(self, sql, params):
        with self._qlock:
            self._queue.append((sql, params))
            if len(self._queue) >= 200:
                self._qevent.set()

    def log_request(self, r):
        self._write(
            "INSERT INTO requests (ts, requested, model, backend, status, http_status, latency_ms, ttft_ms, gen_ms,"
            " prompt_tokens, completion_tokens, failovers, tried, stream, client, error,"
            " tag, ip, priority, category, queue_ms, preempted, cached_tokens,"
            " backend_id, busy_retries, provider, account, cost_usd, verdict, findings, internal, thinking, uid)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(r.get("ts") or time.time()), r.get("requested"), r.get("model"), r.get("backend"), r.get("status"),
             r.get("http_status"), r.get("latency_ms"), r.get("ttft_ms"), r.get("gen_ms"), r.get("prompt_tokens"),
             r.get("completion_tokens"), r.get("failovers", 0), ",".join(r.get("tried") or []),
             int(bool(r.get("stream"))), r.get("client"), (r.get("error") or "")[:300] or None,
             r.get("tag"), r.get("ip"), r.get("priority"), r.get("category"), r.get("queue_ms"),
             r.get("preempted") or 0, r.get("cached_tokens"),
             r.get("backend_id"), r.get("busy_retries") or 0, r.get("provider"), r.get("account"), r.get("cost_usd"),
             r.get("verdict"), r.get("findings"), 1 if r.get("internal") else 0, r.get("thinking"), secrets.token_hex(8)))
        self.changes += 1

    def log_event(self, kind, text):
        self._write("INSERT INTO events (ts, kind, text, uid) VALUES (?,?,?,?)", (int(time.time()), kind, (text or "")[:500], secrets.token_hex(8)))

    def prune(self):
        now = int(time.time())
        self._write("DELETE FROM requests WHERE ts < ?", (now - RETENTION_DAYS * 86400,))
        self._write("DELETE FROM events WHERE ts < ?", (now - EVENT_RETENTION_DAYS * 86400,))

    def recent_error_rate(self, seconds=600):
        """(failed, total) over the last `seconds`, counting only requests the proxy could have served."""
        self.flush()
        c = self._conn()
        try:
            row = c.execute("SELECT SUM(status='error'), SUM(status IN ('ok','error')) FROM requests WHERE ts >= ?",
                            (int(time.time()) - seconds,)).fetchone()
        finally:
            c.close()
        return int(row[0] or 0), int(row[1] or 0)

    def machine_speeds(self, days=3):
        """{backend: {"decode_tps", "ttft_ms", "samples"}} from recent streamed requests."""
        self.flush()
        c = self._conn()
        try:
            rows = c.execute("SELECT COALESCE(backend_id, backend) AS backend, ttft_ms, gen_ms, completion_tokens FROM requests WHERE status='ok' AND "
                             "ts >= ? AND gen_ms > 0 AND completion_tokens > 1 ORDER BY ts DESC, id DESC LIMIT 2000",
                             (int(time.time()) - days * 86400,)).fetchall()
        finally:
            c.close()
        out = {}
        for r in rows:
            d = out.setdefault(r["backend"], {"tok": 0, "ms": 0, "ttft": [], "samples": 0})
            if d["samples"] >= 50:
                continue
            d["tok"] += r["completion_tokens"] - 1
            d["ms"] += r["gen_ms"]
            if r["ttft_ms"] is not None:
                d["ttft"].append(r["ttft_ms"])
            d["samples"] += 1
        return {b: {"decode_tps": _r(d["tok"] / (d["ms"] / 1000.0), 1) if d["ms"] else None,
                    "ttft_ms": _r(percentile(d["ttft"], 50), 0), "samples": d["samples"]} for b, d in out.items()}

    # ------------------------------------------------------------------ stats
    def stats(self, range_key="24h", group="backend", pricing=None, price_list=None, compare=None, machine=None):
        """pricing: {local model id: cloud model name}; price_list: {cloud name: {"in", "out"}} ($ per 1M tokens);
        compare: cloud names to price *all* traffic at, side by side; machine(name) -> what a machine is called for this reader."""
        range_key = range_key if range_key in RANGES else "24h"
        gcol = GROUPS.get(group, "backend")
        col = _AT[gcol]
        pricing, price_list = pricing or {}, price_list or {}
        span, bucket = RANGES[range_key]
        now = int(time.time())
        off = time.localtime(now).tm_gmtoff or 0
        self.flush()
        c = self._conn()
        if span is None:  # all time: one bar per day (per week past ~4 months)
            oldest = c.execute("SELECT MIN(ts) FROM requests").fetchone()[0] or now
            bucket = 86400 if now - oldest <= 120 * 86400 else 7 * 86400
            span = max(86400, ((now + off) // bucket - (oldest + off) // bucket + 1) * bucket)
        nb = span // bucket
        first = (now + off) // bucket - nb + 1
        start = first * bucket - off
        try:
            # internal = the gatekeeper's own checks on local models: not client traffic
            # Plain tuples with what is needed below: looking a name up in each row took most of the time.
            plain = c.cursor()
            plain.row_factory = None
            rows = plain.execute(f"SELECT {', '.join(_AT)} FROM requests WHERE ts >= ? AND COALESCE(internal, 0) = 0 ORDER BY ts", (start,)).fetchall()
            recent = c.execute("SELECT * FROM requests ORDER BY ts DESC, id DESC LIMIT 50").fetchall()
            events = c.execute("SELECT ts, kind, text FROM events ORDER BY ts DESC, id DESC LIMIT 60").fetchall()
        finally:
            c.close()
        ok = [r for r in rows if r[_STATUS] == "ok"]
        timed = [r for r in ok if r[_GEN_MS] and (r[_COMPLETION_TOKENS] or 0) > 1]
        dec_tok = sum(r[_COMPLETION_TOKENS] - 1 for r in timed)
        dec_sec = sum(r[_GEN_MS] for r in timed) / 1000.0

        # Prompt cache: share of prompt tokens served from the machines' cache, and the time spent re-reading long
        # prompts that weren't cached (misses: >= 8k tokens, less than half cached), at the measured reading speed.
        known = [r for r in ok if r[_CACHED_TOKENS] is not None and r[_PROMPT_TOKENS]]
        rates = sorted((r[_PROMPT_TOKENS] - r[_CACHED_TOKENS]) / (r[_TTFT_MS] / 1000.0) for r in known
                       if r[_TTFT_MS] and r[_PROMPT_TOKENS] - r[_CACHED_TOKENS] >= 2000)
        read_rate = rates[len(rates) // 2] if rates else 250.0
        misses = [r for r in known if r[_PROMPT_TOKENS] >= 8000 and r[_CACHED_TOKENS] < r[_PROMPT_TOKENS] / 2]
        reread = sum(r[_PROMPT_TOKENS] - r[_CACHED_TOKENS] for r in misses)

        prices = {m: price_list.get(pricing.get(m or "", "")) for m in {r[_MODEL] for r in rows}}
        price_for = prices.get

        def busy_ms(r):
            return max(0, (r[_LATENCY_MS] or 0) - (r[_QUEUE_MS] or 0))

        def per(key, label=None):
            out = {}
            at = _AT[key]
            for r in rows:
                k = r[at] if not (key == "ip" and r[at] is None) else r[_CLIENT]  # rows from before tags
                if key == "tag" and k is None:
                    k = r[_IP] or r[_CLIENT] or "untagged"  # callers without a tag go by their IP
                k = (label(k) if label else k) if k is not None else "–"
                d = out.setdefault(k, {"requests": 0, "ok": 0, "tokens_in": 0, "tokens_out": 0, "lat": [],
                                       "ttft": [], "cost": 0.0, "busy_ms": 0, "queue": [], "cin": 0, "cached": 0})
                d["requests"] += 1
                if r[_QUEUE_MS] is not None:
                    d["queue"].append(r[_QUEUE_MS])
                if r[_STATUS] == "ok":
                    d["ok"] += 1
                    d["tokens_in"] += r[_PROMPT_TOKENS] or 0
                    d["tokens_out"] += r[_COMPLETION_TOKENS] or 0
                    if r[_CACHED_TOKENS] is not None and r[_PROMPT_TOKENS]:
                        d["cin"] += r[_PROMPT_TOKENS]
                        d["cached"] += r[_CACHED_TOKENS]
                    d["lat"].append(r[_LATENCY_MS] or 0)
                    d["busy_ms"] += busy_ms(r)
                    d["cost"] += cost_of(r[_PROMPT_TOKENS], r[_COMPLETION_TOKENS], price_for(r[_MODEL]))
                    if r[_TTFT_MS] is not None:
                        d["ttft"].append(r[_TTFT_MS])
            return [{"name": k, "requests": v["requests"], "ok": v["ok"], "tokens": v["tokens_in"] + v["tokens_out"],
                     "tokens_in": v["tokens_in"], "tokens_out": v["tokens_out"], "cost": round(v["cost"], 4),
                     "busy_s": round(v["busy_ms"] / 1000), "queue_s": round(sum(v["queue"]) / 1000),
                     "cache_pct": _r(100.0 * v["cached"] / v["cin"], 1) if v["cin"] else None,
                     "p50_queue_ms": _r(percentile(v["queue"], 50), 0),
                     "p50_latency_ms": _r(percentile(v["lat"], 50), 0), "p50_ttft_ms": _r(percentile(v["ttft"], 50), 0)}
                    for k, v in sorted(out.items(), key=lambda kv: -kv[1]["requests"])]

        # ---- time series: requests per group, tokens in/out, busy seconds, cost
        def gkey(r):
            v = machine(r[col]) if machine and gcol == "backend" and r[col] else r[col]
            if gcol == "priority":
                v = {0: "interactive", 1: "high", 2: "normal", 3: "background"}.get(v, "normal" if v is None else v)
            if v in (None, "") and gcol == "tag":
                v = r[_IP] or r[_CLIENT] or "untagged"
            return str(v) if v not in (None, "") else "–"

        groups = sorted({gkey(r) for r in ok})
        series = {g: [0] * nb for g in groups}
        tok_series = {g: [0] * nb for g in groups}
        fail_series, tin, tout, busy, cost = [0] * nb, [0] * nb, [0] * nb, [0.0] * nb, [0.0] * nb
        for r in rows:
            i = int((r[_TS] + off) // bucket) - first             # an import may have parts of a second
            if not 0 <= i < nb:
                continue
            if r[_STATUS] == "ok":
                g = gkey(r)
                series[g][i] += 1
                tok_series[g][i] += (r[_PROMPT_TOKENS] or 0) + (r[_COMPLETION_TOKENS] or 0)
                tin[i] += r[_PROMPT_TOKENS] or 0
                tout[i] += r[_COMPLETION_TOKENS] or 0
                busy[i] += busy_ms(r) / 1000.0
                cost[i] += cost_of(r[_PROMPT_TOKENS], r[_COMPLETION_TOKENS], price_for(r[_MODEL]))
            elif r[_STATUS] == "error":
                fail_series[i] += 1
        total_in = sum(r[_PROMPT_TOKENS] or 0 for r in ok)
        total_out = sum(r[_COMPLETION_TOKENS] or 0 for r in ok)
        unpriced = sorted({r[_MODEL] for r in ok if r[_MODEL] and not price_for(r[_MODEL])})
        compare_rows = [{"name": n, "in": price_list[n].get("in"), "out": price_list[n].get("out"),
                         "cost": round(cost_of(total_in, total_out, price_list[n]), 4)}
                        for n in (compare or []) if n in price_list]
        return {
            "range": range_key, "group": group, "generated": now, "bucket_seconds": bucket,
            "kpis": {
                "requests": len(rows), "ok": len(ok),
                "errors": sum(1 for r in rows if r[_STATUS] == "error"),
                "client_errors": sum(1 for r in rows if r[_STATUS] == "client_error"),
                "failed_over": sum(1 for r in rows if (r[_FAILOVERS] or 0) > 0),
                "failovers": sum(r[_FAILOVERS] or 0 for r in rows),
                "preempted": sum(1 for r in rows if r[_PREEMPTED]),
                "success_rate": _r(100.0 * len(ok) / max(1, sum(1 for r in rows if r[_STATUS] in ("ok", "error"))), 2) if rows else None,
                "tokens": total_in + total_out, "tokens_in": total_in, "tokens_out": total_out,
                "busy_s": round(sum(busy)), "busy_pct": _r(100.0 * sum(busy) / span, 1),
                "cost": round(sum(cost), 4),
                "p50_latency_ms": _r(percentile([r[_LATENCY_MS] or 0 for r in ok], 50), 0),
                "p95_latency_ms": _r(percentile([r[_LATENCY_MS] or 0 for r in ok], 95), 0),
                "p50_ttft_ms": _r(percentile([r[_TTFT_MS] for r in ok if r[_TTFT_MS] is not None], 50), 0),
                "p50_queue_ms": _r(percentile([r[_QUEUE_MS] for r in ok if r[_QUEUE_MS] is not None], 50), 0),
                # time requests spent waiting for a busy machine (the cost of one-at-a-time serving)
                "queue_s_total": round(sum((r[_QUEUE_MS] or 0) for r in rows) / 1000),
                "queued_requests": sum(1 for r in rows if (r[_QUEUE_MS] or 0) >= 5000),
                "cache_pct": _r(100.0 * sum(r[_CACHED_TOKENS] for r in known) / sum(r[_PROMPT_TOKENS] for r in known), 1) if known else None,
                "cache_misses": len(misses), "reread_tokens": reread, "reread_s": round(reread / read_rate) if read_rate else None,
                "decode_tps": _r(dec_tok / dec_sec, 1) if dec_sec else None,
            },
            "by_backend": per("backend", machine), "by_model": per("model"), "by_client": per("ip"),
            "by_tag": per("tag"), "by_category": per("category"),
            "series": {"t": [(first + i) * bucket - off for i in range(nb)], "groups": series, "tokens_by_group": tok_series,
                       "backends": series, "failed": fail_series, "tokens_in": tin, "tokens_out": tout,
                       "busy_s": [round(x, 1) for x in busy], "cost": [round(x, 5) for x in cost]},
            "cost": {"total": round(sum(cost), 4), "unpriced_models": unpriced, "compare": compare_rows},
            "recent": [{k: r[k] for k in r.keys() if k != "uid"} for r in recent],
            "events": [{"ts": e["ts"], "kind": e["kind"], "text": e["text"]} for e in events],
        }
