"""What one client does: for its page on the dashboard. Only for the admin, because it names who asks and shows error messages.

A client is what the dashboard calls it: its tag (the name of its API key, or what it says it is), else its address.
view() adds up its request records; the sums and measurements are those of figures.py, so they mean the same everywhere.
Standard library only, Python 3.9+.
"""
import calendar
import collections
import datetime
import json
import sqlite3
import time

from privacykit import sanitize
from figures import Block

# range -> (seconds of one step, number of steps)
RANGES = {"24h": (3600, 24), "7d": (6 * 3600, 28), "30d": (86400, 30)}
RECENT = 50
MOST = 12                # rows of a list
_NAME = {"name": "COALESCE(tag, ip, client)", "ip": "COALESCE(ip, client)"}


def monthly(store, name, month, by="name"):
    """One UTC calendar month. Never include request details or arbitrary finding labels."""
    first = datetime.date.fromisoformat(month + "-01")
    if first.strftime("%Y-%m") != month:
        raise ValueError("Expected YYYY-MM")
    start = calendar.timegm(first.timetuple())
    end = start + calendar.monthrange(first.year, first.month)[1] * 86400
    column = _NAME[by]
    totals = dict(month=month, requests=0, tokens_in=0, tokens_out=0, cost_usd=0.0,
                  kept_local=0, hidden={})
    hidden = collections.Counter()
    store.flush()
    c = sqlite3.connect(store.path, timeout=10)
    try:
        rows = c.execute(f"""SELECT status, prompt_tokens, completion_tokens, cost_usd, verdict, findings
                             FROM requests WHERE {column} = ? AND ts >= ? AND ts < ?
                             AND COALESCE(internal, 0) = 0""", (name, start, end))
        for status, tin, tout, cost, verdict, findings in rows:
            totals["requests"] += 1
            totals["cost_usd"] += cost or 0
            if status == "ok":
                totals["tokens_in"] += tin or 0
                totals["tokens_out"] += tout or 0
            if verdict in ("keep_local", "kept_local"):
                totals["kept_local"] += 1
            elif verdict in ("anonymise", "anonymised") and findings:
                try:
                    counts = json.loads(findings)
                except (ValueError, RecursionError):
                    continue
                if isinstance(counts, dict):
                    for kind, count in counts.items():
                        if type(count) is int and count > 0:
                            label = kind if kind in sanitize.KINDS or kind == "image_description" else "other"
                            hidden[label] += count
    finally:
        c.close()
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["hidden"] = dict(hidden)
    return totals


def _short_error(text):
    """Error messages differ in numbers and ids; the same problem is one row."""
    text = (text or "no reason was recorded").strip()
    try:                                                   # {"error": {"message": ...}}
        obj = json.loads(text)
        inner = obj.get("error", obj) if isinstance(obj, dict) else None
        text = str(inner.get("message") or text) if isinstance(inner, dict) else str(inner or text)
    except ValueError:
        pass
    return " ".join(text.split())[:200]


def view(store, name, by="name", span="24h", now=None):
    """Everything about one client in this time, or None when there is no record of it at all."""
    column = _NAME.get(by, _NAME["name"])
    span = span if span in RANGES else "24h"
    step, steps = RANGES[span]
    now = now or time.time()
    off = time.localtime(now).tm_gmtoff or 0
    first = (int(now) + off) // step - steps + 1
    since = first * step - off
    store.flush()
    c = sqlite3.connect(store.path, timeout=10)
    c.row_factory = sqlite3.Row
    who = f"{column} = ? AND COALESCE(internal, 0) = 0"
    try:
        c.execute("BEGIN")                                 # one moment
        seen = c.execute(f"SELECT MIN(ts) AS first, MAX(ts) AS last, COUNT(*) AS n FROM requests WHERE {who}", (name,)).fetchone()
        if not seen["n"]:
            return None
        rows = c.execute(f"SELECT * FROM requests WHERE {who} AND ts >= ? ORDER BY ts, id", (name, since)).fetchall()
        recent = c.execute(f"SELECT * FROM requests WHERE {who} ORDER BY ts DESC, id DESC LIMIT ?", (name, RECENT)).fetchall()
    finally:
        c.close()
    total, course = Block(), [Block() for _ in range(steps)]
    parts = {"models": {}, "machines": {}, "categories": {}}
    states, errors, checks, hidden, places = (collections.Counter() for _ in range(5))
    last_error, busy, waited = {}, 0, 0
    for r in rows:
        total.add(r)
        i = int((r["ts"] + off) // step) - first
        if 0 <= i < steps:
            course[i].add(r)
        states[r["status"] or "error"] += 1
        busy += max(0, (r["latency_ms"] or 0) - (r["queue_ms"] or 0)) if r["status"] == "ok" else 0
        waited += r["queue_ms"] or 0
        for part, key in (("models", r["model"]), ("machines", r["backend"] or r["provider"] and "Cloud: " + r["provider"]), ("categories", r["category"])):
            if key:
                parts[part].setdefault(key, Block()).add(r)
        if r["status"] in ("error", "client_error"):
            text = _short_error(r["error"])
            errors[text] += 1
            last_error[text] = r["ts"]
        if r["verdict"]:
            checks[r["verdict"]] += 1
            try:
                found = json.loads(r["findings"] or "{}")
                hidden.update({str(k): int(v) for k, v in found.items()} if isinstance(found, dict) else {})
            except (ValueError, TypeError):
                pass
        if r["ip"] or r["client"]:
            places[r["ip"] or r["client"]] += 1

    def listed(blocks):
        out = [dict({"name": k}, **b.figures()) for k, b in blocks.items()]
        return sorted(out, key=lambda x: (-x["requests"], x["name"]))[:MOST]
    return {
        "name": name, "by": "ip" if by == "ip" else "name", "range": span, "generated": int(now), "first_seen": seen["first"], "last_seen": seen["last"], "requests_ever": seen["n"],
        "totals": dict(total.figures(), busy_s=round(busy / 1000), waited_s=round(waited / 1000)),
        "states": dict(states),
        "course": {"step": step, "t": [(first + i) * step - off for i in range(steps)], "requests": [b.requests for b in course], "errors": [b.errors for b in course],
                   "tokens_in": [b.tin for b in course], "tokens_out": [b.tout for b in course]},
        "models": listed(parts["models"]), "machines": listed(parts["machines"]), "categories": listed(parts["categories"]),
        "errors": [{"text": t, "count": n, "last": last_error[t]} for t, n in errors.most_common(MOST)],
        "privacy": {"checked": sum(checks.values()), "verdicts": dict(checks), "hidden": dict(hidden.most_common(MOST))},
        "addresses": [{"ip": a, "requests": n} for a, n in places.most_common(MOST)],
        "recent": [{k: r[k] for k in r.keys() if k != "uid"} for r in recent],
    }
