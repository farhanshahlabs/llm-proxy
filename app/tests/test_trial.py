"""Trial mode (trial.py): requests are checked, a page shows what would have been sent, and nothing leaves.

End to end through the real proxy, against the fake provider that notes every request it gets."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import secretbox  # noqa: E402
import trial  # noqa: E402
from test_cloud_e2e import SECRET_TEXT, CloudCase  # noqa: E402
from test_proxy import ProxyCase, Q4  # noqa: E402

PEM = "-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----"


class TrialCase(CloudCase):
    def setUp(self):
        super().setUp()
        self.spend_before = self.admin("GET", "cloud/budgets")[1]["spend"]
        self.assertEqual(self.admin("POST", "cloud/trial", {"on": True})[0], 200)

    def trial(self, n=None):
        """What the page shows, once n requests have been checked."""
        until = time.time() + 20
        while True:
            st, d = self.admin("GET", "cloud/trial")
            self.assertEqual(st, 200, d)
            if n is None or d["summary"]["checked"] >= n and not d["waiting"] or time.time() > until:
                return d
            time.sleep(0.1)

    def full(self, entry):
        return self.admin("GET", f"cloud/trial?id={entry['id']}")[1]["entries"][0]


class TestTrial(TrialCase):
    def test_nothing_leaves_and_the_page_shows_what_would_have(self):
        """The provider, an account with a key and an allowed client are all there: only trial mode stands between them."""
        for text, stream in ((SECRET_TEXT, False), ("what is the capital of Finland?", True), ("check this key\n" + PEM, False)):
            st, data, headers = self.ask(text, stream=stream)
            self.assertEqual(st, 200, data)
            self.assertIn("trial mode", headers.get("X-LocalLLM-Note", ""))
            if not stream:
                self.assertTrue(data["choices"][0]["message"]["content"].startswith("m"))   # a local machine answered
                self.assertNotIn("X-LocalLLM-Privacy", headers)
        d = self.trial(3)
        self.assertEqual(self.fake.requests, [], "not one request of any kind reached the provider")
        self.assertEqual({k: d["summary"][k] for k in ("checked", "sent", "anonymised", "kept_local")},
                         {"checked": 3, "sent": 1, "anonymised": 1, "kept_local": 1})
        kept, plain, hidden = d["entries"]
        self.assertEqual([hidden["client"], hidden["asked"], hidden["source"]], ["alice", "gpt-6-luna", "cloud"])
        self.assertNotIn("request", hidden)                         # the list has no requests in it
        out = json.dumps(self.full(hidden)["request"])
        self.assertIn("my router is at", out)
        for secret in ("192.168.1.20", "Sunflower-77-xyz", "eyJhbGciOiJIUzI1NiJ9"):
            self.assertNotIn(secret, out)
        self.assertGreaterEqual(sum(hidden["counts"].values()), 3)
        self.assertIn("capital of Finland", json.dumps(self.full(plain)["request"]))
        self.assertTrue(kept["reason"])
        self.assertIsNone(self.full(kept)["request"])
        # Nothing is charged, and "What was sent" stays empty.
        self.assertEqual(self.admin("GET", "cloud/log")[1]["entries"], [])
        self.assertEqual(self.admin("GET", "cloud/budgets")[1]["spend"], self.spend_before)

    def test_it_shows_the_same_as_what_is_really_sent_later(self):
        self.ask(SECRET_TEXT)
        would = self.full(self.trial(1)["entries"][0])["request"]
        self.assertEqual(self.admin("POST", "cloud/enable", {"enabled": True})[0], 200)
        self.assertEqual(self.ask(SECRET_TEXT)[0], 200)
        real = self.sent()[-1]["body"]
        self.assertEqual(would["messages"], real["messages"])

    def test_never_both(self):
        status = lambda: (lambda s: (s["enabled"], s["trial"]["on"], s["ready"]))(self.admin("GET", "cloud/status")[1])  # noqa: E731
        self.assertEqual(status(), (False, True, False))
        self.admin("POST", "cloud/enable", {"enabled": True})
        self.assertEqual(status(), (True, False, True))
        self.admin("POST", "cloud/trial", {"on": True})
        self.assertEqual(status(), (False, True, False))
        self.admin("POST", "cloud/trial", {"on": False})
        self.assertEqual(status(), (False, False, False))
        self.assertEqual(self.ask("hi")[0], 503)                    # off is off: no local model steps in, as before
        self.assertEqual(self.trial()["summary"]["checked"], 0)

    def test_only_clients_that_may_use_the_cloud(self):
        self.assertEqual(self.ask("hi", key=self.key_no_cloud)[0], 403)
        self.assertEqual(self.req("GET", "/api/cloud/trial")[0], 401)
        self.assertEqual(self.req("POST", "/api/cloud/trial", {"on": False})[0], 401)
        self.assertEqual(self.trial()["summary"]["checked"], 0)

    def test_requests_to_local_models_only_on_a_wish(self):
        def local(key):
            return self.ask("the wifi password: Sunflower-77-xyz", key=key, model=Q4)
        self.assertEqual(local(self.key)[0], 200)
        time.sleep(0.5)
        self.assertEqual(self.trial()["summary"]["checked"], 0)
        self.assertEqual(self.admin("POST", "cloud/trial", {"local": True})[0], 200)
        self.assertEqual(local(self.key_no_cloud)[0], 200)          # not allowed the cloud: none of its requests is looked at
        st, data, headers = local(self.key)
        self.assertEqual(st, 200)
        self.assertNotIn("trial", headers.get("X-LocalLLM-Note", ""))   # answered as ever
        (e,) = self.trial(1)["entries"]
        self.assertEqual((e["client"], e["source"], e["asked"]), ("alice", "local", Q4))
        self.assertNotIn("Sunflower", json.dumps(self.full(e)))
        self.assertEqual(self.fake.requests, [])

    def test_wrong_settings_and_deleting(self):
        for wrong in ({}, {"on": "yes"}, {"local": 1}, {"enabled": True}):
            self.assertEqual(self.admin("POST", "cloud/trial", wrong)[0], 400, wrong)
        self.ask("hello")
        self.assertEqual(self.trial(1)["summary"]["checked"], 1)
        self.assertEqual(self.admin("DELETE", "cloud/trial")[0], 200)
        self.assertEqual(self.trial()["entries"], [])
        for odd in ("0", "x", "1%20OR%201"):
            self.assertEqual(self.admin("GET", "cloud/trial?id=" + odd)[1]["entries"], [])


class TestSwitchedWhileChecking(TrialCase):
    gatekeeper_model = Q4

    def test_a_request_that_is_being_checked_does_not_leave_after_the_switch(self):
        """The check of a real cloud request takes its time. Trial mode begins meanwhile: a local model answers it."""
        import threading
        self.admin("POST", "cloud/enable", {"enabled": True})
        self.mode("m1", reply=json.dumps({"verdict": "send", "items": []}), delay=2)
        got = []
        t = threading.Thread(target=lambda: got.append(self.ask("SLOW please greet somebody for me, it is a nice day today")))
        t.start()
        time.sleep(1)
        self.admin("POST", "cloud/trial", {"on": True})
        t.join(60)
        self.assertEqual(got[0][0], 200, got)
        self.assertEqual(self.sent(), [])
        self.assertIn("switched off meanwhile", got[0][2].get("X-LocalLLM-Note", ""))


@unittest.skipUnless(secretbox.AESGCM, "the cloud features need the cryptography package")
class TestWithoutAnAccount(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123", "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789"}

    def test_it_needs_no_cloud_account(self):
        admin = {"X-Admin-Key": "admin-key-for-tests-123"}
        self.req("POST", "/api/cloud/gatekeeper", {"gatekeeper": {"model": "", "images": False}}, headers=admin)
        self.assertEqual(self.req("POST", "/api/cloud/trial", {"on": True}, headers=admin)[0], 200)
        key = self.req("POST", "/api/keys/create", {"name": "alice", "cloud": True}, headers=admin)[1]["key"]
        st, data, _ = self.req("POST", "/v1/chat/completions", {"model": "gpt-6-luna", "messages": [{"role": "user", "content": "hello"}]}, headers={"Authorization": "Bearer " + key})
        self.assertEqual(st, 200, data)
        until = time.time() + 20
        while time.time() < until:
            d = self.req("GET", "/api/cloud/trial", headers=admin)[1]
            if d["summary"]["checked"]:
                break
            time.sleep(0.1)
        self.assertEqual((d["problems"], d["entries"][0]["verdict"]), ([], "sent"))


class TestWithoutVaultKey(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123"}

    def test_it_says_what_is_missing(self):
        admin = {"X-Admin-Key": "admin-key-for-tests-123"}
        st, d, _ = self.req("POST", "/api/cloud/trial", {"on": True}, headers=admin)
        self.assertEqual(st, 409)
        self.assertRegex(d["error"], "VAULT_KEY|cryptography")
        self.assertEqual(self.req("GET", "/api/cloud/trial", headers=admin)[1]["on"], False)


@unittest.skipUnless(secretbox.AESGCM, "the cloud features need the cryptography package")
class TestRecords(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db, self.now = os.path.join(self.dir.name, "r.db"), 1_800_000_000
        self.box = secretbox.Box(self.dir.name, key="vault-key-for-tests-0123456789")
        self.r = trial.Records(self.db, self.box, clock=lambda: self.now)

    def test_encrypted_on_the_disk_and_gone_after_seven_days(self):
        self.r.add("alice", "gpt-6-luna", "cloud", "sent", {}, {"messages": [{"role": "user", "content": "Marzipan street"}]})
        self.r.add("alice", "gpt-6-luna", "cloud", "kept_local", reason="the model said Marzipan")
        with open(self.db, "rb") as f:
            self.assertNotIn(b"Marzipan", f.read())
        self.assertEqual(self.r.list()[1]["reason"], None)
        self.now += 7 * 86400 + 1
        self.assertEqual((self.r.list(), self.r.summary()["checked"]), ([], 0))     # not shown, also before they are cleared away
        self.r.prune()
        c = sqlite3.connect(self.db)
        self.addCleanup(c.close)
        self.assertEqual(c.execute("SELECT count(*) FROM trial_log").fetchone()[0], 0)

    def test_at_most_so_many_and_another_vault_key(self):
        for i in range(trial.MOST + 5):
            self.r.add("a", "m", "cloud", "sent", {}, {"n": i})
        self.r.prune()
        self.assertEqual(self.r.summary()["checked"], trial.MOST)
        self.assertEqual(self.r.list(limit=1)[0]["id"], trial.MOST + 5)
        other = trial.Records(self.db, secretbox.Box(self.dir.name, key="another-key-for-tests-9876543210"), clock=lambda: self.now)
        self.assertIn("vault key was changed", other.list(limit=1)[0]["reason"])

    def test_too_many_at_once_are_counted_and_local_ones_wait_for_nobody(self):
        import threading
        go = threading.Event()

        def slow(body, conv, source, need):
            go.wait(20)
            return body, {"verdict": "sent"}
        t = trial.Trial(self.r, slow, lambda: True)
        took = [t.look({"n": i}, "c", "a", "m", "cloud") for i in range(trial.WAITING + 5)]
        self.assertGreaterEqual(t.missed, 4)
        self.assertEqual(took.count(False), t.missed)
        self.assertFalse(t.look({}, "c", "a", "m", "local"))
        go.set()
        until = time.time() + 20
        while t.in_line() and time.time() < until:
            time.sleep(0.05)
        self.assertEqual(self.r.summary()["checked"], took.count(True))


if __name__ == "__main__":
    unittest.main()
