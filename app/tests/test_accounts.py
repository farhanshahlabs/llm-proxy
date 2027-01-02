"""Tests for accounts.py: sealed keys, public views, the account state machine, choose(). Run from app/:
python -m unittest tests.test_accounts"""
import base64
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import accounts as accounts_mod  # noqa: E402
from privacykit import secretbox  # noqa: E402
from accounts import Accounts  # noqa: E402

# Made up, and written in two parts, so that no scanner for keys takes them for real ones.
KEY = "sk-" "test-Abc123SECRETxyz7890-qwerty-tail9876"
KEY2 = "sk-" "other-ZZZ999SECRETyyy111-asdfgh-tail5555"
CATALOG = {"models": {
    "claude-x": {"providers": {"anthropic": "claude-x", "openrouter": "anthropic/claude-x"},
                 "price": {"in": 4.0, "out": 20.0}},
    "deep-x": {"providers": {"deepseek": "deep-x", "openrouter": "deepseek/deep-x"},
               "price": {"in": 1.32, "out": 3.96},
               "provider_price": {"openrouter": {"in": 0.9, "out": 1.5}}},
    "gpt-x": {"providers": {"openai": "gpt-x"}, "price": None},
}}


class FakeBox:
    """Reversible stand-in for secretbox.Box (so most tests also run without `cryptography`)."""
    key_id = "fake"

    def seal_text(self, text, aad=b""):
        return "fake:" + base64.b64encode(aad + b"|" + text[::-1].encode()).decode()

    def open_text(self, token, aad=b""):
        raw = base64.b64decode(token[5:])
        got_aad, _, body = raw.partition(b"|")
        if got_aad != aad:
            raise ValueError("cannot decrypt")
        return body.decode()[::-1]


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="accounts-test-")
        self.clock = Clock()
        self.alerts = []

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, box=None, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("alert", lambda key, title, text: self.alerts.append((key, title, text)))
        return Accounts(self.dir, FakeBox() if box is None else box, **kw)

    def file_text(self):
        with open(os.path.join(self.dir, "cloud_accounts.json")) as f:
            return f.read()

    def assert_no_key(self, text, key=KEY):
        self.assertNotIn(key, text)
        self.assertNotIn(key[:-4], text)
        self.assertNotIn(key[4:20], text)


class StorageTests(Base):
    def test_public_views_never_hold_the_key(self):
        acc = self.make()
        aid = acc.add("anthropic", "Work", KEY)
        views = acc.list()
        self.assert_no_key(json.dumps(views))
        self.assert_no_key(json.dumps(acc.get(aid)))
        self.assert_no_key(self.file_text())
        v = views[0]
        self.assertEqual(v["key_hint"], "…9876")
        for field in ("id", "provider", "label", "key_hint", "status", "status_reason", "cooldown_until", "enabled",
                      "order", "spend_period"):
            self.assertIn(field, v)
        self.assertNotIn("key", v)
        self.assertEqual(acc.key_of(aid), KEY)

    def test_file_is_private_and_survives_restart(self):
        acc = self.make()
        aid = acc.add("openai", "", KEY, base_url="https://api.example.com/v1/")
        self.assertEqual(os.stat(os.path.join(self.dir, "cloud_accounts.json")).st_mode & 0o777, 0o600)
        acc2 = self.make()
        self.assertEqual(acc2.key_of(aid), KEY)
        self.assertEqual(acc2.get(aid)["label"], "openai")
        self.assertEqual(acc2.get(aid)["base_url"], "https://api.example.com/v1")

    def test_no_box_no_keys(self):
        acc = Accounts(self.dir, None)
        with self.assertRaises(RuntimeError):
            acc.add("openai", "x", KEY)
        self.assertEqual(acc.list(), [])

    def test_bad_input_rejected(self):
        acc = self.make()
        for bad in ("", "   ", "sk-abc\r\nX-Evil: 1", "sk abc"):
            with self.assertRaises(ValueError):
                acc.add("openai", "x", bad)
        with self.assertRaises(ValueError):
            acc.add("Open AI!", "x", KEY)
        with self.assertRaises(ValueError):
            acc.add("openai", "x", KEY, base_url="http://evil.example.com")
        acc.add("openai", "x", KEY, base_url="http://127.0.0.1:9999")

    def test_sealed_key_is_bound_to_its_account(self):
        acc = self.make()
        a1, a2 = acc.add("openai", "1", KEY), acc.add("openai", "2", KEY2)
        with acc._lock:
            acc._find(a1)["key"], acc._find(a2)["key"] = acc._find(a2)["key"], acc._find(a1)["key"]
        with self.assertRaises(ValueError):
            acc.key_of(a1)

    def test_remove_set_key_label_enabled(self):
        acc = self.make()
        aid = acc.add("openai", "x", KEY)
        acc.set_key(aid, KEY2)
        self.assertEqual(acc.key_of(aid), KEY2)
        self.assertEqual(acc.get(aid)["key_hint"], "…5555")
        acc.set_label(aid, "Home")
        acc.set_enabled(aid, False)
        self.assertFalse(acc.get(aid)["enabled"])
        self.assertTrue(acc.remove(aid))
        self.assertFalse(acc.remove(aid))
        self.assertIsNone(acc.get(aid))
        with self.assertRaises(KeyError):
            acc.key_of(aid)
        self.assertFalse(acc.mark(aid, "ok"))

    def test_spend_callback(self):
        acc = self.make(spend_of=lambda aid: {"usd": 1.5, "tokens": 10})
        acc.add("openai", "x", KEY)
        self.assertEqual(acc.list()[0]["spend_period"], {"usd": 1.5, "tokens": 10})


@unittest.skipUnless(secretbox.AESGCM, "needs the cryptography package")
class RealEncryptionTests(Base):
    def test_real_secretbox(self):
        box = secretbox.Box(self.dir, key="test-vault-key-0123456789abcdef")
        acc = self.make(box=box)
        aid = acc.add("deepseek", "DS", KEY)
        self.assert_no_key(json.dumps(acc.list()))
        self.assert_no_key(self.file_text())
        self.assertEqual(acc.key_of(aid), KEY)
        acc2 = self.make(box=secretbox.Box(self.dir, key="test-vault-key-0123456789abcdef"))
        self.assertEqual(acc2.key_of(aid), KEY)
        acc3 = self.make(box=secretbox.Box(self.dir, key="another-vault-key-0123456789abc"))
        with self.assertRaises(ValueError):
            acc3.key_of(aid)


class StateTests(Base):
    def setUp(self):
        super().setUp()
        self.acc = self.make()
        self.a = self.acc.add("anthropic", "A", KEY)
        self.b = self.acc.add("anthropic", "B", KEY2)

    def status(self, aid):
        return self.acc.get(aid)["status"]

    def test_rate_limit_honours_retry_after(self):
        self.acc.mark(self.a, "rate_limit", retry_after=120)
        self.assertEqual(self.status(self.a), "cooldown")
        self.assertEqual(self.acc.get(self.a)["cooldown_until"], int(self.clock.t + 120))
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b])
        self.clock.t += 119
        self.assertEqual(self.status(self.a), "cooldown")
        self.clock.t += 2
        self.assertEqual(self.status(self.a), "healthy")
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.a, self.b])

    def test_rate_limit_default_and_cap(self):
        self.acc.mark(self.a, "rate_limit")
        self.assertEqual(self.acc.get(self.a)["cooldown_until"], int(self.clock.t + accounts_mod.COOLDOWN_DEFAULT))
        self.acc.mark(self.a, "rate_limit", retry_after=10 ** 9)
        self.assertEqual(self.acc.get(self.a)["cooldown_until"], int(self.clock.t + accounts_mod.COOLDOWN_MAX))

    def test_quota_makes_empty_until_recheck_or_reset(self):
        self.acc.mark(self.a, "quota", message="credit balance too low")
        self.assertEqual(self.status(self.a), "empty")
        self.assertEqual(len(self.alerts), 1)
        self.acc.mark(self.a, "quota")
        self.assertEqual(len(self.alerts), 1)                       # alert once per change
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b])
        self.assertEqual(self.make().get(self.a)["status"], "empty")  # kept across restarts
        self.clock.t += accounts_mod.EMPTY_RECHECK_SECONDS + 1
        self.assertEqual(self.status(self.a), "empty_recheck")
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b, self.a])   # probe after healthy ones
        self.acc.mark(self.a, "ok")
        self.assertEqual(self.status(self.a), "healthy")
        self.acc.mark(self.a, "quota")
        self.acc.reset(self.a)
        self.assertEqual(self.status(self.a), "healthy")

    def test_auth_disables_and_persists(self):
        self.acc.mark(self.a, "auth", message=f"invalid x-api-key {KEY}")
        v = self.acc.get(self.a)
        self.assertEqual(v["status"], "disabled")
        self.assert_no_key(json.dumps(self.acc.list()))
        self.assert_no_key(self.file_text())
        self.assertEqual(len(self.alerts), 1)
        self.assert_no_key(json.dumps(self.alerts))
        self.clock.t += 10 ** 7
        self.assertEqual(self.make().get(self.a)["status"], "disabled")
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b])
        self.acc.set_key(self.a, KEY)
        self.assertEqual(self.status(self.a), "healthy")

    def test_message_with_masked_key_is_scrubbed(self):
        self.acc.mark(self.a, "auth", message="Incorrect API key provided: sk-proj-****abcdEFGH1234.")
        self.assertNotIn("abcdEFGH1234", self.acc.get(self.a)["status_reason"])

    def test_circuit_breaker(self):
        self.acc.mark(self.a, "server")
        self.acc.mark(self.a, "network")
        self.assertEqual(self.status(self.a), "healthy")
        self.acc.mark(self.a, "server")
        self.assertEqual(self.status(self.a), "broken")
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b])
        self.clock.t += accounts_mod.BREAKER_OPEN_SECONDS + 1
        self.assertEqual(self.status(self.a), "half_open")
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.b, self.a])
        self.acc.mark(self.a, "server")                              # failed probe: open again
        self.assertEqual(self.status(self.a), "broken")
        self.clock.t += accounts_mod.BREAKER_OPEN_SECONDS + 1
        self.acc.mark(self.a, "ok")
        self.assertEqual(self.status(self.a), "healthy")
        self.acc.mark(self.a, "server")
        self.assertEqual(self.status(self.a), "healthy")             # count was reset

    def test_ok_between_failures_resets_count(self):
        for _ in range(2):
            self.acc.mark(self.a, "server")
        self.acc.mark(self.a, "ok")
        for _ in range(2):
            self.acc.mark(self.a, "server")
        self.assertEqual(self.status(self.a), "healthy")

    def test_bad_request_changes_nothing(self):
        self.acc.mark(self.a, "bad_request", message="messages: field required")
        self.assertEqual(self.status(self.a), "healthy")
        with self.assertRaises(ValueError):
            self.acc.mark(self.a, "weird")


class ChooseTests(Base):
    def setUp(self):
        super().setUp()
        self.acc = self.make()
        self.ant1 = self.acc.add("anthropic", "Anthropic 1", KEY)
        self.ant2 = self.acc.add("anthropic", "Anthropic 2", KEY2)
        self.orr = self.acc.add("openrouter", "OpenRouter", KEY)
        self.ds = self.acc.add("deepseek", "DeepSeek", KEY)

    def test_only_accounts_offering_the_model(self):
        self.assertEqual(set(self.acc.choose("claude-x", CATALOG)), {self.ant1, self.ant2, self.orr})
        self.assertEqual(set(self.acc.choose("deep-x", CATALOG)), {self.ds, self.orr})
        self.assertEqual(self.acc.choose("gpt-x", CATALOG), [])
        self.assertEqual(self.acc.choose("unknown", CATALOG), [])

    def test_cheapest_first(self):
        self.assertEqual(self.acc.choose("deep-x", CATALOG), [self.orr, self.ds])   # OpenRouter is cheaper there

    def test_user_order_breaks_ties(self):
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.ant1, self.ant2, self.orr])
        self.acc.set_order("*", [self.orr, self.ant2, self.ant1])
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.orr, self.ant2, self.ant1])
        self.acc.set_order("claude-x", [self.ant1, "nonexistent"])
        self.assertEqual(self.acc.choose("claude-x", CATALOG), [self.ant1, self.orr, self.ant2])
        self.assertEqual([v["id"] for v in self.acc.list()][:3], [self.orr, self.ant2, self.ant1])
        self.assertEqual(self.acc.get(self.orr)["order"], 0)
        self.assertEqual(self.acc.choose("deep-x", CATALOG), [self.orr, self.ds])   # price still beats order

    def test_exclude_and_disabled(self):
        self.acc.set_enabled(self.ant1, False)
        self.assertEqual(self.acc.choose("claude-x", CATALOG, exclude=[self.ant2]), [self.orr])

    def test_budget_callback(self):
        seen = []

        def left(model, view):
            seen.append((model, view["id"]))
            self.assertNotIn("key", view)
            return view["provider"] != "anthropic"
        acc = self.make(budget_left=left)
        self.assertEqual(acc.choose("claude-x", CATALOG), [self.orr])
        self.assertIn(("claude-x", self.ant1), seen)

    def test_budget_callback_failure_fails_closed(self):
        def broken(model, view):
            raise RuntimeError("db locked")
        self.assertEqual(self.make(budget_left=broken).choose("claude-x", CATALOG), [])

    def test_sticky_conversation(self):
        self.acc.mark(self.orr, "ok", conv_id="conv-1")
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-1")[0], self.orr)
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-2")[0], self.ant1)
        self.assertEqual(self.acc.choose("claude-x", CATALOG)[0], self.ant1)
        # the sticky account can't serve now: the normal order applies
        self.acc.mark(self.orr, "rate_limit", retry_after=60)
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-1"), [self.ant1, self.ant2])
        self.clock.t += 61
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-1")[0], self.orr)
        # the sticky account doesn't offer this model: ignored
        self.acc.mark(self.ds, "ok", conv_id="conv-3")
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-3")[0], self.ant1)
        # switching after a failure re-sticks to the account that answered
        self.acc.mark(self.ant2, "ok", conv_id="conv-1")
        self.assertEqual(self.acc.choose("claude-x", CATALOG, conv_id="conv-1")[0], self.ant2)

    def test_sticky_is_bounded(self):
        acc = self.make(sticky_max=3)
        for i in range(5):
            acc.mark(self.orr, "ok", conv_id=f"c{i}")
        self.assertEqual(list(acc._sticky), ["c2", "c3", "c4"])
        self.assertEqual(acc.choose("claude-x", CATALOG, conv_id="c0")[0], self.ant1)
        self.assertEqual(acc.choose("claude-x", CATALOG, conv_id="c4")[0], self.orr)

    def test_unknown_price_sorts_last(self):
        cat = {"models": {"m": {"providers": {"anthropic": "m", "openrouter": "x/m"}, "price": None,
                                "provider_price": {"openrouter": {"in": 50, "out": 50}}}}}
        self.assertEqual(self.acc.choose("m", cat), [self.orr, self.ant1, self.ant2])

    def test_real_catalog(self):
        import budget
        cat = budget.load_models()
        self.assertEqual(self.acc.choose("claude-opus-5-5", cat), [self.ant1, self.ant2])
        self.assertEqual(self.acc.choose("deepseek-v4-pro", cat), [self.orr, self.ds])


if __name__ == "__main__":
    unittest.main()
