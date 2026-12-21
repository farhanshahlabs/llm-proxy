"""Tests for budget.py: cost formula, reserve/settle/release, periods, alerts, concurrency. Run from app/:
python -m unittest tests.test_budget"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import budget  # noqa: E402
from budget import Budgets  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    HEL = ZoneInfo("Europe/Helsinki")
except Exception:  # noqa: BLE001 - no tz database
    HEL = None

PRICE = {"in": 3.0, "cached_in": 0.3, "cache_write": 3.75, "out": 15.0, "reasoning": None}


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


def ts(y, m, d, hh=12, mm=0, tz=None):
    return datetime(y, m, d, hh, mm, tzinfo=tz or HEL).timestamp()


@unittest.skipIf(HEL is None, "no time zone database")
class BudgetTestBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="budget-test-")
        self.db = os.path.join(self.dir, "requests.db")
        self.clock = Clock(ts(2026, 12, 16))   # a Wednesday
        self.alerts = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, **kw):
        kw.setdefault("tz", "Europe/Helsinki")
        kw.setdefault("clock", self.clock)
        kw.setdefault("alert", lambda key, title, text: self.alerts.append((key, title, text)))
        return Budgets(self.db, self.dir, **kw)


class CostTests(unittest.TestCase):
    def test_plain(self):
        self.assertAlmostEqual(budget.cost_usd(PRICE, {"prompt_tokens": 1000, "completion_tokens": 500}),
                               (1000 * 3 + 500 * 15) / 1e6)

    def test_cached_and_cache_write(self):
        u = {"prompt_tokens": 10000, "cached_tokens": 6000, "cache_write_tokens": 3000, "completion_tokens": 100}
        want = (1000 * 3 + 6000 * 0.3 + 3000 * 3.75 + 100 * 15) / 1e6
        self.assertAlmostEqual(budget.cost_usd(PRICE, u), want)

    def test_uncached_never_negative(self):
        u = {"prompt_tokens": 100, "cached_tokens": 500, "completion_tokens": 0}
        self.assertAlmostEqual(budget.cost_usd(PRICE, u), 500 * 0.3 / 1e6)

    def test_missing_cache_prices_bill_as_input(self):
        p = {"in": 2.0, "out": 8.0}
        u = {"prompt_tokens": 1000, "cached_tokens": 400, "cache_write_tokens": 100}
        self.assertAlmostEqual(budget.cost_usd(p, u), 1000 * 2 / 1e6)

    def test_reasoning_not_billed_twice(self):
        u = {"prompt_tokens": 0, "completion_tokens": 1000, "reasoning_tokens": 800}
        self.assertAlmostEqual(budget.cost_usd(PRICE, u), 1000 * 15 / 1e6)

    def test_separate_reasoning_price(self):
        p = dict(PRICE, reasoning=5.0)
        u = {"prompt_tokens": 0, "completion_tokens": 1000, "reasoning_tokens": 800}
        self.assertAlmostEqual(budget.cost_usd(p, u), (200 * 15 + 800 * 5) / 1e6)

    def test_long_context_tier(self):
        p = {"in": 0.1, "out": 0.5, "above": {"tokens": 100000, "in": 0.5, "out": 2.5}}
        self.assertAlmostEqual(budget.cost_usd(p, {"prompt_tokens": 100000, "completion_tokens": 10}),
                               (100000 * 0.1 + 10 * 0.5) / 1e6)
        self.assertAlmostEqual(budget.cost_usd(p, {"prompt_tokens": 100001, "completion_tokens": 10}),
                               (100001 * 0.5 + 10 * 2.5) / 1e6)

    def test_unknown_price(self):
        self.assertIsNone(budget.cost_usd(None, {"prompt_tokens": 5}))
        self.assertIsNone(budget.cost_usd({"in": 1.0, "out": None}, {"prompt_tokens": 5}))
        self.assertIsNone(budget.max_cost_usd(None, 5, 5))

    def test_max_cost_uses_dearest_input_and_output(self):
        self.assertAlmostEqual(budget.max_cost_usd(PRICE, 1000, 100), (1000 * 3.75 + 100 * 15) / 1e6)

    def test_catalog(self):
        cat = budget.load_models()
        self.assertTrue(cat["_source"].startswith("https://"))
        datetime.strptime(cat["_updated"], "%Y-%m-%d")
        self.assertTrue(cat["models"])
        for name, m in cat["models"].items():
            self.assertTrue(m["providers"], name)
            if m["price"] is not None:
                self.assertTrue(budget.price_known(m["price"]), name)
        self.assertIsNone(budget.price_for(cat, "no-such-model"))
        for name, m in cat["models"].items():
            for prov in m.get("provider_price") or {}:
                self.assertIn(prov, m["providers"])
                self.assertEqual(budget.price_for(cat, name, prov), m["provider_price"][prov])

    def test_bad_tz_falls_back_to_utc(self):
        from datetime import timezone
        self.assertIs(budget.resolve_tz("No/Such_Zone"), timezone.utc)


class PeriodTests(BudgetTestBase):
    def test_day_week_month_bounds(self):
        now = ts(2026, 12, 16, 15)
        s, e, key = budget.period_bounds("day", now, HEL)
        self.assertEqual((s, e, key), (ts(2026, 12, 16, 0), ts(2026, 12, 17, 0), "2026-12-16"))
        s, e, key = budget.period_bounds("week", now, HEL)
        self.assertEqual((s, e, key), (ts(2026, 12, 14, 0), ts(2026, 12, 21, 0), "2026-12-14"))   # Monday
        s, e, key = budget.period_bounds("month", ts(2026, 12, 31, 23, 59), HEL)
        self.assertEqual((s, e, key), (ts(2026, 12, 1, 0), ts(2027, 1, 1, 0), "2026-12-01"))

    def test_week_starts_monday_even_on_monday_and_sunday(self):
        self.assertEqual(budget.period_bounds("week", ts(2026, 12, 14, 0, 1), HEL)[2], "2026-12-14")
        self.assertEqual(budget.period_bounds("week", ts(2026, 12, 20, 23, 59), HEL)[2], "2026-12-14")

    def test_dst_change(self):
        # EU summer time starts on Sunday 2026-03-29: that day and that week are one hour shorter.
        s, e, _ = budget.period_bounds("day", ts(2026, 3, 29, 12), HEL)
        self.assertEqual(e - s, 23 * 3600)
        s, e, _ = budget.period_bounds("week", ts(2026, 3, 25, 12), HEL)
        self.assertEqual(e - s, 7 * 86400 - 3600)
        self.assertEqual(datetime.fromtimestamp(e, HEL).hour, 0)

    def test_spend_resets_with_the_period(self):
        b = self.make()
        rid, _ = b.reserve("m", PRICE, 1000, 1000)
        b.settle(rid, "a1", "anthropic", {"prompt_tokens": 1000, "completion_tokens": 1000})
        self.assertGreater(b.spend("day")["usd"], 0)
        self.clock.t = ts(2026, 12, 17, 0, 1)
        self.assertEqual(b.spend("day")["usd"], 0)
        self.assertGreater(b.spend("week")["usd"], 0)
        self.clock.t = ts(2026, 12, 21, 0, 1)
        self.assertEqual(b.spend("week")["usd"], 0)
        self.assertGreater(b.spend("month")["usd"], 0)
        self.clock.t = ts(2027, 1, 1, 0, 1)
        self.assertEqual(b.spend("month")["usd"], 0)


class ReserveTests(BudgetTestBase):
    def test_reserve_settle_release(self):
        b = self.make()
        lim = b.add_limit("all", "usd", "day", 1.0)
        rid, refusal = b.reserve("m", PRICE, 1000, 1000)
        self.assertIsNone(refusal)
        hold = budget.max_cost_usd(PRICE, 1000, 1000)
        st = b.list_limits()[0]
        self.assertEqual(st["id"], lim["id"])
        self.assertAlmostEqual(st["reserved"], hold)
        self.assertEqual(st["used"], 0)
        cost = b.settle(rid, "acc_1", "anthropic", {"prompt_tokens": 800, "completion_tokens": 200})
        self.assertAlmostEqual(cost, (800 * 3 + 200 * 15) / 1e6)
        st = b.list_limits()[0]
        self.assertEqual(st["reserved"], 0)
        self.assertAlmostEqual(st["used"], cost)
        self.assertIn("resets_at", st)
        self.assertTrue(st["resets_at"].startswith("2026-12-17T00:00"))
        # settling twice changes nothing
        self.assertAlmostEqual(b.settle(rid, "acc_1", "anthropic", {"prompt_tokens": 10 ** 6}), cost)
        self.assertAlmostEqual(b.spend("day")["usd"], cost)
        rid2, _ = b.reserve("m", PRICE, 1000, 1000)
        self.assertTrue(b.release(rid2))
        self.assertFalse(b.release(rid2))
        self.assertEqual(b.list_limits()[0]["reserved"], 0)

    def test_refuses_when_limit_would_pass(self):
        b = self.make()
        lim = b.add_limit("all", "usd", "month", 0.05)
        ok, _ = b.reserve("m", PRICE, 1000, 2000)            # 0.03375 held
        self.assertIsNotNone(ok)
        rid, refusal = b.reserve("m", PRICE, 1000, 2000)
        self.assertIsNone(rid)
        self.assertEqual(refusal["code"], "budget_exceeded")
        self.assertEqual(refusal["limit_id"], lim["id"])
        self.assertTrue(refusal["resets_at"].startswith("2027-01-01T00:00"))
        self.assertIn("resets", refusal["message"])
        b.release(ok)
        self.assertIsNotNone(b.reserve("m", PRICE, 1000, 2000)[0])

    def test_default_max_tokens(self):
        b = self.make()
        b.add_limit("all", "tokens", "day", 10 ** 6)
        b.reserve("m", PRICE, 100, None)
        self.assertEqual(b.list_limits()[0]["reserved"], 100 + budget.DEFAULT_MAX_TOKENS)

    def test_unknown_price_refused_only_with_usd_limit(self):
        b = self.make()
        rid, refusal = b.reserve("mystery", None, 100, 100)
        self.assertIsNotNone(rid)                              # no limits at all
        b.add_limit("mystery", "tokens", "day", 10 ** 6)
        self.assertIsNotNone(b.reserve("mystery", None, 100, 100)[0])
        b.add_limit("all", "usd", "day", 100)
        rid, refusal = b.reserve("mystery", None, 100, 100)
        self.assertIsNone(rid)
        self.assertEqual(refusal["code"], "price_unknown")
        self.assertIn("No price is known", refusal["message"])
        self.assertIn("mystery", refusal["message"])

    def test_token_limit_per_model(self):
        b = self.make()
        b.add_limit("claude-opus-5-5", "tokens", "day", 5000)
        self.assertIsNotNone(b.reserve("claude-opus-5-5", PRICE, 1000, 3000)[0])
        rid, refusal = b.reserve("claude-opus-5-5", PRICE, 1000, 1000)
        self.assertIsNone(rid)
        self.assertEqual(refusal["unit"], "tokens")
        self.assertIsNotNone(b.reserve("other-model", PRICE, 10 ** 6, 10 ** 6)[0])   # other models untouched
        self.assertTrue(b.can_spend("claude-opus-5-5"))        # 4000 of 5000 held, not used up

    def test_can_spend(self):
        b = self.make()
        b.add_limit("all", "usd", "day", 0.001)
        self.assertTrue(b.can_spend("m"))
        b.settle(None, "a", "openai", {"prompt_tokens": 1000}, model="m", price=PRICE)   # 0.003 > limit
        self.assertFalse(b.can_spend("m"))

    def test_holds_do_not_lock_out_account_choice(self):
        # reserve() runs before choose(): the request's own hold must not make choose() return nothing
        import accounts
        b = self.make()
        b.add_limit("all", "usd", "day", 0.03)
        rid, _ = b.reserve("claude-x", {"in": 0.0, "out": 3.0}, 0, 10000)    # exactly the limit
        self.assertIsNotNone(rid)
        self.assertTrue(b.can_spend("claude-x"))

        class Box:
            def seal_text(self, t, aad=b""):
                return t[::-1]

            def open_text(self, t, aad=b""):
                return t[::-1]
        acc = accounts.Accounts(self.dir, Box(), budget_left=lambda m, v: b.can_spend(m))
        aid = acc.add("anthropic", "A", "sk-test-0123456789abcdef")
        cat = {"models": {"claude-x": {"providers": {"anthropic": "claude-x"}, "price": {"in": 0.0, "out": 3.0}}}}
        self.assertEqual(acc.choose("claude-x", cat), [aid])

    def test_table_created_with_spec_columns_is_upgraded(self):
        import sqlite3
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE cloud_spend (ts INTEGER, account TEXT, provider TEXT, model TEXT, tokens_in INTEGER, "
                  "tokens_out INTEGER, cached INTEGER, reasoning INTEGER, cost_usd REAL, reservation_id TEXT, "
                  "settled INTEGER)")
        c.commit()
        c.close()
        b = self.make()
        rid, _ = b.reserve("m", PRICE, 100, 100)
        b.settle(rid, "a", "anthropic", {"prompt_tokens": 1000, "cache_write_tokens": 500})
        self.assertEqual(b.spend("day")["requests"], 1)
        self.assertEqual(b.spend("day")["tz"], "Europe/Helsinki")

    def test_openrouter_cost_wins_even_zero(self):
        b = self.make()
        rid, _ = b.reserve("m", PRICE, 100, 100)
        self.assertEqual(b.settle(rid, "a", "openrouter", {"prompt_tokens": 10 ** 6, "cost_usd": 0.0}), 0.0)
        rid, _ = b.reserve("m", PRICE, 100, 100)
        self.assertAlmostEqual(b.settle(rid, "a", "openrouter", {"prompt_tokens": 1, "cost_usd": 0.42}), 0.42)
        self.assertAlmostEqual(b.spend("day")["usd"], 0.42)

    def test_stale_reservations_expire_and_late_settle_counts(self):
        b = self.make(reservation_ttl=1800)
        b.add_limit("all", "usd", "month", 0.05)
        stale, _ = b.reserve("m", PRICE, 1000, 2000)
        self.assertIsNone(b.reserve("m", PRICE, 1000, 2000)[0])
        self.clock.t += 1801
        fresh, refusal = b.reserve("m", PRICE, 1000, 2000)    # the old hold no longer counts (and is cleaned)
        self.assertIsNone(refusal)
        cost = b.settle(stale, "a", "anthropic", {"prompt_tokens": 1000, "completion_tokens": 100})
        self.assertAlmostEqual(b.spend("month")["usd"], cost)
        self.assertFalse(b.release(stale))

    def test_history_and_limits_survive_restart(self):
        b = self.make()
        lim = b.add_limit("all", "usd", "month", 10)
        rid, _ = b.reserve("m", PRICE, 100, 100)
        b.settle(rid, "acc_1", "anthropic", {"prompt_tokens": 100, "completion_tokens": 100})
        before = b.spend("month")
        b2 = self.make()
        self.assertEqual(b2.spend("month"), before)
        self.assertEqual([x["id"] for x in b2.list_limits()], [lim["id"]])
        with open(os.path.join(self.dir, "budgets.json")) as f:
            self.assertEqual(json.load(f)["limits"][0]["limit"], 10)

    def test_spend_by_scope_and_account(self):
        b = self.make()
        for model, acct in (("m1", "a1"), ("m1", "a2"), ("m2", "a1")):
            rid, _ = b.reserve(model, PRICE, 10, 10)
            b.settle(rid, acct, "openai", {"prompt_tokens": 1000, "completion_tokens": 0})
        self.assertEqual(b.spend("day")["requests"], 3)
        self.assertEqual(b.spend("day", scope="m1")["requests"], 2)
        self.assertEqual(b.spend("day", account="a1")["requests"], 2)
        self.assertEqual(b.spend("day", "m1", account="a1")["tokens"], 1000)

    def test_limit_validation_and_removal(self):
        b = self.make()
        for bad in ({"unit": "eur"}, {"period": "year"}, {"limit": 0}, {"limit": -1}, {"limit": "x"}):
            args = dict({"scope": "all", "unit": "usd", "period": "day", "limit": 1}, **bad)
            with self.assertRaises(ValueError):
                b.add_limit(**args)
        lim = b.add_limit(limit=1)
        self.assertTrue(b.remove_limit(lim["id"]))
        self.assertFalse(b.remove_limit(lim["id"]))
        self.assertEqual(b.list_limits(), [])


class AlertTests(BudgetTestBase):
    def spend(self, b, usd):
        b.settle(None, "a", "openai", {"prompt_tokens": int(round(usd * 1e6))}, model="m", price={"in": 1.0, "out": 1.0})

    def test_80_and_100_once_per_period(self):
        b = self.make()
        lim = b.add_limit("all", "usd", "day", 1.0)
        self.spend(b, 0.5)
        self.assertEqual(self.alerts, [])
        self.spend(b, 0.31)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn(":80:", self.alerts[0][0])
        self.assertIn(lim["id"], self.alerts[0][0])
        self.spend(b, 0.05)
        self.assertEqual(len(self.alerts), 1)
        self.spend(b, 0.2)
        self.assertEqual(len(self.alerts), 2)
        self.assertIn(":100:", self.alerts[1][0])
        self.assertEqual(self.alerts[1][1], "Cloud budget reached")
        self.spend(b, 0.2)
        self.assertEqual(len(self.alerts), 2)
        # a restart does not repeat them
        b2 = self.make()
        self.spend(b2, 0.1)
        self.assertEqual(len(self.alerts), 2)
        # the next period alerts again
        self.clock.t = ts(2026, 12, 17, 9)
        self.spend(b2, 0.9)
        self.assertEqual(len(self.alerts), 3)

    def test_jump_past_100_sends_one_alert(self):
        b = self.make()
        b.add_limit("all", "usd", "day", 1.0)
        self.spend(b, 1.5)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn(":100:", self.alerts[0][0])
        self.spend(b, 0.1)
        self.assertEqual(len(self.alerts), 1)

    def test_alert_failure_does_not_break_settle(self):
        def boom(*a):
            raise RuntimeError("webhook down")
        b = self.make(alert=boom)
        b.add_limit("all", "usd", "day", 1.0)
        self.spend(b, 2)
        self.assertGreater(b.spend("day")["usd"], 1)


class ConcurrencyTests(BudgetTestBase):
    def test_fifty_threads_never_pass_the_limit(self):
        # two Budgets objects on one database: proves the SQLite transaction, not just the Python lock
        b1, b2 = self.make(), self.make()
        b1.add_limit("all", "usd", "day", 1.0)
        b2._limits = b1._load_limits()
        price = {"in": 0.0, "out": 3.0}
        hold = budget.max_cost_usd(price, 0, 10000)        # $0.03 each -> at most 33 fit
        barrier = threading.Barrier(50)
        results, errors = [], []

        def worker(i):
            b = b1 if i % 2 else b2
            try:
                barrier.wait()
                rid, refusal = b.reserve("m", price, 0, 10000)
                results.append(rid)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        granted = [r for r in results if r]
        self.assertEqual(len(granted), int(1.0 // hold + 1e-9))
        reserved = b1.list_limits()[0]["reserved"]
        self.assertLessEqual(reserved, 1.0 + 1e-9)
        self.assertAlmostEqual(reserved, len(granted) * hold)

    def test_concurrent_settles(self):
        b = self.make()
        b.add_limit("all", "usd", "day", 100)
        rids = [b.reserve("m", PRICE, 100, 100)[0] for _ in range(40)]
        threads = [threading.Thread(target=b.settle, args=(r, "a", "openai", {"prompt_tokens": 1000}))
                   for r in rids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        st = b.list_limits()[0]
        self.assertEqual(st["reserved"], 0)
        self.assertAlmostEqual(st["used"], 40 * 1000 * 3 / 1e6)


if __name__ == "__main__":
    unittest.main()
