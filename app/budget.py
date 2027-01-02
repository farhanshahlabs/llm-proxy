"""Cloud spending limits for LocalLLMProxy: reserve before a request, settle after it.

Why reserve: the real cost of a cloud request is known only after the reply, and several requests can run at the
same time. So before sending, the proxy holds the most the request could cost (estimated prompt tokens at the
highest input price + max_tokens, or 8192 when the client sets none, at the output price). A request is refused
when any limit would pass 100% with that hold added. After the reply the hold is replaced by the real cost
(`settle`), or dropped when the request failed before anything was sent (`release`).

Limits live in data_dir/budgets.json:
    {"limits": [{"id", "scope": "all" | <canonical model>, "unit": "usd" | "tokens",
                 "period": "day" | "week" | "month", "limit": float}]}
Periods follow the proxy's time zone (the `tz` argument, else the TZ environment variable, else the system's local
zone, else UTC). Weeks start on Monday at 00:00.

Spending is one row per request in the SQLite table `cloud_spend` (in requests.db), so history survives restarts.
A reservation is a row with settled=0 holding the maximum cost; settling turns it into the real row (settled=1).
A reservation that is never settled (process crash, a bug, a request that hangs) stops counting after
`reservation_ttl` seconds (30 minutes by default); a late settle still records the real cost.

Cost of a request (prices in USD per 1M tokens, from cloud_models.json):
    (prompt - cached - cache_write) * in + cached * cached_in + cache_write * cache_write + completion * out
Usage follows the OpenAI convention, which the cloud module must produce for every provider (Anthropic included):
  - prompt_tokens counts ALL input tokens, including cache reads (cached_tokens) and cache writes
    (cache_write_tokens); the uncached rest is clamped at 0.
  - completion_tokens counts ALL output tokens, including reasoning/thinking tokens (OpenAI, DeepSeek and
    Anthropic all bill those as output). Reasoning tokens are therefore NOT added again; only when the price list has
    a separate "reasoning" price are they moved from the output price to that price.
  - cost_usd, when the provider reports it (OpenRouter), wins over the computed cost.
A missing cached_in or cache_write price means "billed as normal input". A price with an "above" block (long-context
pricing, e.g. Haiku over 100k prompt tokens) uses those prices for the whole request when prompt_tokens exceeds
above.tokens.

Alerts: at 80% and at 100% of a limit, once per limit per period (remembered in SQLite table budget_alerts, so a
restart does not repeat them), through the alert(key, title, text) callback.
"""

import json
import math
import os
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import keep

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

DEFAULT_MAX_TOKENS = 8192
RESERVATION_TTL = 30 * 60
PERIODS = ("day", "week", "month")
UNITS = ("usd", "tokens")
ALERT_LEVELS = (80, 100)
_EPS = 1e-9
_SPEND_COLUMNS = {"ts": "REAL", "account": "TEXT", "provider": "TEXT", "model": "TEXT", "tokens_in": "INTEGER",
                  "tokens_out": "INTEGER", "cached": "INTEGER", "cache_write": "INTEGER", "reasoning": "INTEGER",
                  "cost_usd": "REAL", "reservation_id": "TEXT", "settled": "INTEGER NOT NULL DEFAULT 0"}
_HERE = os.path.dirname(os.path.abspath(__file__))
MODELS_PATH = os.path.join(_HERE, "cloud_models.json")


# ---------------------------------------------------------------- price list

def load_models(path=None):
    """The price list (cloud_models.json) as a dict: {"_source", "_updated", "models": {name: entry}}."""
    with open(path or MODELS_PATH, encoding="utf-8") as f:
        return json.load(f)


def model_entry(catalog, model):
    """One model's entry, from either the whole file or just its "models" dict. None when unknown."""
    if not catalog:
        return None
    models = catalog.get("models") if isinstance(catalog.get("models"), dict) else catalog
    entry = models.get(model)
    return entry if isinstance(entry, dict) else None


def price_for(catalog, model, provider=None):
    """The price dict for a model, at a provider when it has its own ("provider_price"). None when unknown."""
    entry = model_entry(catalog, model)
    if not entry:
        return None
    if provider:
        special = (entry.get("provider_price") or {}).get(provider)
        if special:
            return special
    return entry.get("price")


def max_price_for(catalog, model):
    """The dearest price among the model's providers, for a reservation made before the account is chosen."""
    entry = model_entry(catalog, model)
    if not entry:
        return None
    best = None
    for p in [entry.get("price")] + list((entry.get("provider_price") or {}).values()):
        if price_known(p) and (best is None or max_cost_usd(p, 1000, 1000) > max_cost_usd(best, 1000, 1000)):
            best = p
    return best


def _num(x):
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def price_known(price):
    """True when the price has at least an input and an output price."""
    return isinstance(price, dict) and _num(price.get("in")) is not None and _num(price.get("out")) is not None


def _tier(price, prompt_tokens):
    """The price that applies to a request of this size (long-context prices replace the base ones)."""
    above = price.get("above")
    if isinstance(above, dict) and _num(above.get("tokens")) is not None and prompt_tokens > float(above["tokens"]):
        merged = dict(price)
        merged.update({k: v for k, v in above.items() if k != "tokens" and _num(v) is not None})
        return merged
    return price


def _int(usage, key):
    try:
        return max(0, int(usage.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def cost_usd(price, usage):
    """USD for one request's usage at `price` (see the module docstring). None when the price is unknown."""
    if not price_known(price):
        return None
    usage = usage or {}
    prompt, cached = _int(usage, "prompt_tokens"), _int(usage, "cached_tokens")
    written, completion = _int(usage, "cache_write_tokens"), _int(usage, "completion_tokens")
    reasoning = min(_int(usage, "reasoning_tokens"), completion)
    p = _tier(price, prompt)
    p_in, p_out = _num(p["in"]), _num(p["out"])
    p_cached = _num(p.get("cached_in"))
    p_write = _num(p.get("cache_write"))
    p_reason = _num(p.get("reasoning"))
    p_cached = p_in if p_cached is None else p_cached
    p_write = p_in if p_write is None else p_write
    uncached = max(0, prompt - cached - written)
    if p_reason is not None and reasoning:
        out = (completion - reasoning) * p_out + reasoning * p_reason
    else:
        out = completion * p_out
    return (uncached * p_in + cached * p_cached + written * p_write + out) / 1e6


def max_cost_usd(price, est_prompt_tokens, max_tokens):
    """The most a request could cost: every prompt token at the dearest input price, max_tokens at the dearest
    output price. None when the price is unknown."""
    if not price_known(price):
        return None
    p = _tier(price, est_prompt_tokens)
    p_in = max(_num(p.get(k)) or 0.0 for k in ("in", "cached_in", "cache_write"))
    p_out = max(_num(p.get(k)) or 0.0 for k in ("out", "reasoning"))
    return (est_prompt_tokens * p_in + max_tokens * p_out) / 1e6


# ---------------------------------------------------------------- what no provider told us

PRIORITY = 2.5               # what `service_tier: priority` costs at most, times the usual price
HIDDEN_TPS = 150             # tokens per second a model may have written while nothing of it could be seen (thinking)
IMAGE_TOKENS = 1600


def tokens_about(obj):
    """Tokens of a request or an answer, rather too many than too few: everything in it that is written, the names of fields too.
    Plain text is about 4 characters a token, code 3; other alphabets up to one token a character."""
    if isinstance(obj, str):
        if obj.startswith("data:"):
            return 0
        plain = len(obj.encode("ascii", "ignore"))
        return plain / 3.5 + (len(obj) - plain) * 0.8
    if isinstance(obj, dict):
        if obj.get("type") in ("image_url", "input_image"):
            return IMAGE_TOKENS
        return sum(tokens_about(str(k)) + tokens_about(v) for k, v in obj.items())
    if isinstance(obj, list):
        return sum(map(tokens_about, obj)) + 3 * len(obj)
    return 0 if obj is None else 1


def scaled(price, factor):
    """A price list entry, every price of it times factor."""
    if factor == 1 or not isinstance(price, dict):
        return price
    return {k: scaled(v, factor) if isinstance(v, dict) else v * factor if k != "tokens" and _num(v) is not None else v for k, v in price.items()}


def tier_factor(tier):
    """What a service tier costs, times the usual price. Cheaper ones (flex) count at the usual price."""
    return PRIORITY if tier == "priority" else 1


def at_least(usage, asked, most, seen=0, thought=0, hidden_s=0):
    """The usage to book for an answer that didn't come to its end, so the provider never said what it was. asked: tokens of the request;
    most: what it could write; seen: tokens of the answer that came; thought: tokens of its thinking that were shown, often only a
    summary; hidden_s: seconds before the answer itself began."""
    usage = dict(usage or {})
    usage["prompt_tokens"] = _int(usage, "prompt_tokens") or int(asked)
    usage["completion_tokens"] = max(_int(usage, "completion_tokens"), min(int(most), int(seen + max(thought, hidden_s * HIDDEN_TPS))))
    return usage


# ---------------------------------------------------------------- periods

def resolve_tz(name=None):
    """A tzinfo for `name`, else TZ from the environment, else the system's local zone, else UTC."""
    name = (name or os.environ.get("TZ") or "").strip().lstrip(":")
    if ZoneInfo is not None:
        if name:
            try:
                return ZoneInfo(name)
            except Exception:  # noqa: BLE001 - unknown name or no tz database (slim Docker images)
                return timezone.utc
        try:
            with open("/etc/localtime", "rb") as f:
                return ZoneInfo.from_file(f)
        except Exception:  # noqa: BLE001 - no local zone file: use UTC
            pass
    return timezone.utc


def period_bounds(period, ts, tz):
    """(start_ts, end_ts, key) of the day/week/month containing `ts` in time zone `tz`. Boundaries are local
    midnights built from calendar dates, so DST changes are handled; key is the start date (YYYY-MM-DD)."""
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    d = datetime.fromtimestamp(ts, tz).date()
    if period == "week":
        d = d - timedelta(days=d.weekday())
        nd = d + timedelta(days=7)
    elif period == "month":
        d = d.replace(day=1)
        nd = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    else:
        nd = d + timedelta(days=1)
    start = datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
    end = datetime(nd.year, nd.month, nd.day, tzinfo=tz).timestamp()
    return start, end, d.isoformat()


def _fmt_money(x):
    return f"${x:,.2f}" if x >= 0.995 or x == 0 else f"${x:,.4f}"


def describe_limit(lim):
    """A limit in words, e.g. "$5.00 per month for all models"."""
    amount = _fmt_money(lim["limit"]) if lim["unit"] == "usd" else f"{int(lim['limit']):,} tokens"
    what = "all models" if lim["scope"] == "all" else lim["scope"]
    return f"{amount} per {lim['period']} for {what}"


def _validate_limit(lim):
    scope = str(lim.get("scope") or "all").strip()
    if not scope or len(scope) > 200:
        raise ValueError("scope must be 'all' or a model name")
    unit = lim.get("unit") or "usd"
    if unit not in UNITS:
        raise ValueError("unit must be 'usd' or 'tokens'")
    period = lim.get("period") or "month"
    if period not in PERIODS:
        raise ValueError("period must be 'day', 'week' or 'month'")
    value = _num(lim.get("limit"))
    if value is None or value <= 0:
        raise ValueError("limit must be a number above 0")
    lid = str(lim.get("id") or uuid.uuid4().hex[:8])
    return {"id": lid, "scope": scope, "unit": unit, "period": period, "limit": value}


# ---------------------------------------------------------------- budgets

class Budgets:
    """Limits, reservations and recorded spend. Thread-safe; several instances (or processes) may share one
    database, because every check-and-reserve runs inside one SQLite write transaction (BEGIN IMMEDIATE)."""

    def __init__(self, db_path, data_dir, tz=None, alert=None, reservation_ttl=RESERVATION_TTL, clock=time.time, changed=lambda: None):
        self.db_path = db_path
        self.data_dir = data_dir
        self.tz = resolve_tz(tz) if not hasattr(tz, "utcoffset") else tz
        self.tz_name = str(getattr(self.tz, "key", None) or self.tz)   # shown, so a wrong/fallback zone is noticed
        self.alert = alert                      # alert(key, title, text) or None
        self.changed = changed                  # called when a limit was added or removed
        self.ttl = float(reservation_ttl)
        self.clock = clock
        self._lock = threading.RLock()
        self._held = {}                         # reservation id -> {"model", "price", "ts"}
        self._limits_path = os.path.join(data_dir, "budgets.json")
        os.makedirs(data_dir, exist_ok=True)
        self._limits = self._load_limits()
        self._init_db()

    # ---- storage
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self):
        with self._lock:
            c = self._conn()
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("""CREATE TABLE IF NOT EXISTS cloud_spend (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, account TEXT, provider TEXT, model TEXT,
                    tokens_in INTEGER, tokens_out INTEGER, cached INTEGER, cache_write INTEGER, reasoning INTEGER,
                    cost_usd REAL, reservation_id TEXT UNIQUE, settled INTEGER NOT NULL DEFAULT 0)""")
                have = {r[1] for r in c.execute("PRAGMA table_info(cloud_spend)")}
                for col, typ in _SPEND_COLUMNS.items():   # a table created by an older/other version
                    if col not in have:
                        c.execute(f"ALTER TABLE cloud_spend ADD COLUMN {col} {typ}")
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_spend_reservation ON cloud_spend(reservation_id)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_spend_ts ON cloud_spend(ts)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_spend_settled ON cloud_spend(settled, ts)")
                c.execute("""CREATE TABLE IF NOT EXISTS budget_alerts (
                    limit_id TEXT NOT NULL, period_key TEXT NOT NULL, level INTEGER NOT NULL, ts REAL,
                    PRIMARY KEY (limit_id, period_key, level))""")
            finally:
                c.close()

    def _load_limits(self):
        data, self.problem = keep.read(self._limits_path)
        raw = (data or {}).get("limits") or []
        out = []
        for lim in raw:
            try:
                out.append(_validate_limit(lim))
            except (ValueError, AttributeError):
                continue
        return out

    def _save_limits(self):
        keep.write(self._limits_path, {"limits": self._limits})
        self.changed()

    # ---- limits
    def add_limit(self, scope="all", unit="usd", period="month", limit=None, id=None):  # noqa: A002 - spec name
        """Add a limit; returns it (with its id). Raises ValueError for bad values."""
        lim = _validate_limit({"id": id, "scope": scope, "unit": unit, "period": period, "limit": limit})
        with self._lock:
            if any(x["id"] == lim["id"] for x in self._limits):
                raise ValueError("a limit with this id exists")
            self._limits.append(lim)
            self._save_limits()
        return dict(lim)

    def limits(self):
        with self._lock:
            return [dict(x) for x in self._limits]

    def set_limits(self, limits):
        """Replace all limits at once (the Settings page). Raises ValueError and changes nothing on a bad one."""
        new = [_validate_limit(x) for x in limits]
        if len({x["id"] for x in new}) != len(new):
            raise ValueError("limit ids must be unique")
        with self._lock:
            self._limits = new
            self._save_limits()

    def remove_limit(self, limit_id):
        with self._lock:
            before = len(self._limits)
            self._limits = [x for x in self._limits if x["id"] != limit_id]
            if len(self._limits) != before:
                self._save_limits()
                return True
        return False

    def _applicable(self, model):
        with self._lock:
            return [dict(x) for x in self._limits if x["scope"] in ("all", model)]

    def _sums(self, c, lim, now):
        """(used, reserved) for a limit: settled spend in its current period, and live holds."""
        start, end, _ = period_bounds(lim["period"], now, self.tz)
        expr = "COALESCE(cost_usd, 0)" if lim["unit"] == "usd" else "COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)"
        where, args = "", []
        if lim["scope"] != "all":
            where, args = " AND model = ?", [lim["scope"]]
        used = c.execute(f"SELECT COALESCE(SUM({expr}), 0) FROM cloud_spend WHERE settled = 1 AND ts >= ? AND ts < ?"
                         + where, [start, end] + args).fetchone()[0]
        held = c.execute(f"SELECT COALESCE(SUM({expr}), 0) FROM cloud_spend WHERE settled = 0 AND ts >= ?" + where,
                         [now - self.ttl] + args).fetchone()[0]
        return float(used), float(held)

    def _status(self, c, lim, now):
        used, held = self._sums(c, lim, now)
        start, end, key = period_bounds(lim["period"], now, self.tz)
        out = dict(lim)
        out.update({"used": round(used, 6), "reserved": round(held, 6),
                    "pct": round(100.0 * used / lim["limit"], 1), "period_start": self._iso(start),
                    "resets_at": self._iso(end), "resets_at_ts": int(end), "period_key": key, "tz": self.tz_name})
        return out

    def _iso(self, ts):
        return datetime.fromtimestamp(ts, self.tz).isoformat(timespec="minutes")

    def list_limits(self):
        """Every limit with used, reserved (live holds), pct (of used), period_start and resets_at."""
        now = self.clock()
        with self._lock:
            limits = [dict(x) for x in self._limits]
        c = self._conn()
        try:
            return [self._status(c, lim, now) for lim in limits]
        finally:
            c.close()

    def can_spend(self, model):
        """False when a limit that covers `model` is used up by settled spend. For account choice (the
        Accounts budget_left callback). Live holds are not counted: the request asking has already passed reserve(),
        and its own hold must not lock it (or the requests running beside it) out."""
        now = self.clock()
        limits = self._applicable(model)
        if not limits:
            return True
        c = self._conn()
        try:
            for lim in limits:
                used, _ = self._sums(c, lim, now)
                if used >= lim["limit"] - _EPS:
                    return False
        finally:
            c.close()
        return True

    # ---- reserve / settle / release
    def reserve(self, model, price, est_prompt_tokens, max_tokens, account=None, provider=None):
        """Hold the most this request could cost. Returns (reservation_id, None), or (None, refusal) where refusal is
        {"code": "budget_exceeded" | "price_unknown", "limit_id", "message", "resets_at", ...}."""
        est = max(0, int(est_prompt_tokens or 0))
        mt = int(max_tokens) if max_tokens and int(max_tokens) > 0 else DEFAULT_MAX_TOKENS
        hold_usd = max_cost_usd(price, est, mt)
        hold_tokens = est + mt
        limits = self._applicable(model)
        now = self.clock()
        rid = uuid.uuid4().hex
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                try:
                    c.execute("DELETE FROM cloud_spend WHERE settled = 0 AND ts < ?", (now - self.ttl,))
                    for lim in limits:
                        refusal = self._check(c, lim, model, hold_usd, hold_tokens, now)
                        if refusal:
                            c.execute("COMMIT")
                            return None, refusal
                    c.execute("INSERT INTO cloud_spend (ts, account, provider, model, tokens_in, tokens_out, cached, "
                              "cache_write, reasoning, cost_usd, reservation_id, settled) "
                              "VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, 0)",
                              (now, account, provider, model, est, mt, hold_usd or 0.0, rid))
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
            finally:
                c.close()
            self._held[rid] = {"model": model, "price": price, "ts": now}
            if len(self._held) > 10000:
                self._forget_old_holds(now)
        return rid, None

    def _check(self, c, lim, model, hold_usd, hold_tokens, now):
        status = None
        if lim["unit"] == "usd" and hold_usd is None:
            return {"code": "price_unknown", "limit_id": lim["id"], "resets_at": None, "resets_at_ts": None,
                    "message": f"No price is known for the model '{model}', so it can't be checked against the money "
                               f"limit ({describe_limit(lim)}). Add its price to the price list or use another model."}
        add = hold_usd if lim["unit"] == "usd" else hold_tokens
        used, held = self._sums(c, lim, now)
        if used + held + add > lim["limit"] + _EPS:
            status = self._status(c, lim, now)
            if lim["unit"] == "usd":
                detail = (f"used {_fmt_money(used)}, {_fmt_money(held)} held by running requests, this request could "
                          f"cost up to {_fmt_money(add)}")
            else:
                detail = (f"used {int(used):,} tokens, {int(held):,} held by running requests, this request could "
                          f"use up to {int(add):,}")
            return {"code": "budget_exceeded", "limit_id": lim["id"], "scope": lim["scope"], "unit": lim["unit"],
                    "period": lim["period"], "limit": lim["limit"], "used": round(used, 6),
                    "reserved": round(held, 6), "resets_at": status["resets_at"],
                    "resets_at_ts": status["resets_at_ts"],
                    "message": f"Cloud budget reached: {describe_limit(lim)} ({detail}). "
                               f"It resets at {status['resets_at']}."}
        return None

    def _forget_old_holds(self, now):
        for k in [k for k, v in self._held.items() if now - v["ts"] > max(self.ttl * 4, 86400)]:
            self._held.pop(k, None)

    def settle(self, reservation_id, account, provider, usage, model=None, price=None):
        """Replace a hold with the real cost of the reply (OpenRouter's reported cost_usd wins). Returns the cost in
        USD (None when no price is known and the provider reported none). A second settle of the same reservation
        changes nothing and returns the recorded cost. reservation_id None records spend without a reservation
        (then pass model and price)."""
        usage = usage or {}
        now = self.clock()
        with self._lock:
            info = self._held.pop(reservation_id, None) if reservation_id else None
        if info:
            model, price = info["model"], (price if price is not None else info["price"])
        reported = _num(usage.get("cost_usd"))
        cost = reported if reported is not None else cost_usd(price, usage)
        row = (now, account, provider, _int(usage, "prompt_tokens"), _int(usage, "completion_tokens"),
               _int(usage, "cached_tokens"), _int(usage, "cache_write_tokens"), _int(usage, "reasoning_tokens"), cost)
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                try:
                    existing = None
                    if reservation_id:
                        existing = c.execute("SELECT settled, cost_usd, model FROM cloud_spend WHERE reservation_id = ?",
                                             (reservation_id,)).fetchone()
                    if existing is not None and existing["settled"] == 1:
                        c.execute("COMMIT")
                        return existing["cost_usd"]
                    if existing is not None:
                        model = model or existing["model"]
                        c.execute("UPDATE cloud_spend SET ts = ?, account = ?, provider = ?, tokens_in = ?, "
                                  "tokens_out = ?, cached = ?, cache_write = ?, reasoning = ?, cost_usd = ?, "
                                  "model = ?, settled = 1 WHERE reservation_id = ?",
                                  row[:9] + (model, reservation_id))
                    else:   # no reservation, or it expired and was cleaned up: record the real cost anyway
                        c.execute("INSERT INTO cloud_spend (ts, account, provider, tokens_in, tokens_out, cached, "
                                  "cache_write, reasoning, cost_usd, model, reservation_id, settled) "
                                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                                  row + (model, reservation_id))
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
            finally:
                c.close()
        self._check_alerts(model, now)
        return cost

    def release(self, reservation_id):
        """Drop a hold (the request failed before anything was sent). True when a hold was dropped."""
        if not reservation_id:
            return False
        with self._lock:
            self._held.pop(reservation_id, None)
            c = self._conn()
            try:
                cur = c.execute("DELETE FROM cloud_spend WHERE reservation_id = ? AND settled = 0", (reservation_id,))
                return cur.rowcount > 0
            finally:
                c.close()

    def prune(self):
        """Remove expired holds. Returns how many were removed (reserve() also does this)."""
        now = self.clock()
        with self._lock:
            self._forget_old_holds(now)
            c = self._conn()
            try:
                return c.execute("DELETE FROM cloud_spend WHERE settled = 0 AND ts < ?", (now - self.ttl,)).rowcount
            finally:
                c.close()

    # ---- alerts
    def _check_alerts(self, model, now):
        limits = self._applicable(model)
        if not limits:
            return
        fire = []
        with self._lock:
            c = self._conn()
            try:
                for lim in limits:
                    used, _ = self._sums(c, lim, now)
                    pct = 100.0 * used / lim["limit"]
                    _, _, key = period_bounds(lim["period"], now, self.tz)
                    new = []
                    for level in ALERT_LEVELS:
                        if pct + _EPS >= level:
                            cur = c.execute("INSERT OR IGNORE INTO budget_alerts (limit_id, period_key, level, ts) "
                                            "VALUES (?, ?, ?, ?)", (lim["id"], f"{lim['period']}:{key}", level, now))
                            if cur.rowcount == 1:
                                new.append(level)
                    if new:     # both crossed at once: one alert, for the higher level
                        fire.append((lim, max(new), pct, key))
            finally:
                c.close()
        if not self.alert:
            return
        for lim, level, pct, key in fire:
            status = self.list_limit(lim["id"])
            resets = status["resets_at"] if status else ""
            if level >= 100:
                title = "Cloud budget reached"
                text = (f"{describe_limit(lim)}: {pct:.0f}% used. Cloud requests under this limit are refused "
                        f"until {resets}.")
            else:
                title = "Cloud budget at 80%"
                text = f"{describe_limit(lim)}: {pct:.0f}% used. Resets at {resets}."
            try:
                self.alert(f"budget:{lim['id']}:{level}:{key}", title, text)
            except Exception:  # noqa: BLE001 - alerts must never break a request
                pass

    def list_limit(self, limit_id):
        for x in self.list_limits():
            if x["id"] == limit_id:
                return x
        return None

    # ---- reporting
    def spend(self, period, scope="all", account=None):
        """Settled spend in the current day/week/month: {"usd", "tokens", "requests", "period_start", "resets_at", "tz"}.
        scope: "all" or a canonical model; account: only this account's spend."""
        now = self.clock()
        start, end, _ = period_bounds(period, now, self.tz)
        sql = ("SELECT COALESCE(SUM(cost_usd), 0), COALESCE(SUM(COALESCE(tokens_in, 0) + COALESCE(tokens_out, 0)), 0), "
               "COUNT(*) FROM cloud_spend WHERE settled = 1 AND ts >= ? AND ts < ?")
        args = [start, end]
        if scope and scope != "all":
            sql += " AND model = ?"
            args.append(scope)
        if account:
            sql += " AND account = ?"
            args.append(account)
        c = self._conn()
        try:
            usd, tokens, n = c.execute(sql, args).fetchone()
        finally:
            c.close()
        return {"usd": round(float(usd), 6), "tokens": int(tokens), "requests": int(n),
                "period_start": self._iso(start), "resets_at": self._iso(end), "tz": self.tz_name}
