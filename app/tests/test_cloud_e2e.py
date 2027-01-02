"""End-to-end: cloud models through the real proxy, against the fake provider (tests/fake_provider.py).

Needs the `cryptography` package (the cloud features do); skipped without it. Never contacts a real provider."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import secretbox  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}
SECRET_TEXT = ("ECHO my router is at 192.168.1.20 and the wifi password: Sunflower-77-xyz, "
               "token eyJhbGciOiJIUzI1" "NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U")


@unittest.skipUnless(secretbox.AESGCM, "the cloud features need the cryptography package")
class CloudCase(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123", "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789"}
    gatekeeper_model = ""   # code-only checks unless a test sets a local model

    def setUp(self):
        self.fake = FakeProvider()
        self.fake.start()
        super().setUp()
        self.admin("POST", "cloud/gatekeeper", {"gatekeeper": {"model": self.gatekeeper_model, "images": False},
                                                "keep_local_category": "best"})
        r = self.admin("POST", "cloud/accounts", {"provider": "openai", "label": "fake-openai", "api_key": "sk-fake-provider-key-1",
                                                  "base_url": self.fake.url + "/v1"})
        self.assertEqual(r[0], 200, r)
        self.acc = r[1]["id"]
        self.assertEqual(self.admin("POST", "cloud/enable", {"enabled": True})[0], 200)
        r = self.req("POST", "/api/keys/create", {"name": "alice", "cloud": True}, headers=ADMIN)
        self.key = r[1]["key"]
        r = self.req("POST", "/api/keys/create", {"name": "bob"}, headers=ADMIN)
        self.key_no_cloud = r[1]["key"]

    def tearDown(self):
        super().tearDown()
        self.fake.stop()

    def admin(self, method, action, body=None):
        st, data, _ = self.req(method, "/api/" + action, body or {}, headers=ADMIN)
        return st, data

    def ask(self, text, key=None, model="gpt-6-luna", stream=False, **extra):
        body = dict({"model": model, "stream": stream, "messages": [{"role": "user", "content": text}]}, **extra)
        return self.req("POST", "/v1/chat/completions", body,
                        headers={"Authorization": "Bearer " + (key or self.key)})

    def sent(self):
        return [r for r in self.fake.requests if r["path"].endswith("/chat/completions")]


class TestCloudPrivacy(CloudCase):
    def test_secrets_never_leave_and_come_back_in_the_reply(self):
        st, data, headers = self.ask(SECRET_TEXT)
        self.assertEqual(st, 200, data)
        out = json.dumps(self.sent()[-1]["body"])
        for secret in ("192.168.1.20", "Sunflower-77-xyz", "eyJhbGciOiJIUzI1NiJ9"):
            self.assertNotIn(secret, out)
        reply = data["choices"][0]["message"]["content"]
        for secret in ("192.168.1.20", "Sunflower-77-xyz"):
            self.assertIn(secret, reply)   # the echo came back with the real values restored
        self.assertTrue(headers["X-LocalLLM-Privacy"].startswith("anonymised"))

    def test_streamed_replies_are_restored_across_chunks(self):
        st, raw, _ = self.req("POST", "/v1/chat/completions",
                              {"model": "gpt-6-luna", "stream": True, "messages": [{"role": "user", "content": SECRET_TEXT}]},
                              headers={"Authorization": "Bearer " + self.key})
        text = "".join(json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                       for line in (raw.decode() if isinstance(raw, bytes) else str(raw)).splitlines()
                       if line.startswith("data: {") and json.loads(line[6:]).get("choices"))
        self.assertIn("192.168.1.20", text)
        self.assertIn("Sunflower-77-xyz", text)

    def test_client_identity_never_reaches_the_provider(self):
        self.ask("hello", user="alice-laptop")
        r = self.sent()[-1]
        self.assertEqual(r["headers"].get("authorization"), "Bearer sk-fake-provider-key-1")
        for h in ("x-client", "x-forwarded-for"):
            self.assertNotIn(h, r["headers"])
        self.assertNotIn("user", r["body"])

    def test_private_keys_are_kept_local(self):
        pem = "-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----"
        before = len(self.sent())
        st, data, headers = self.ask("check this key\n" + pem)
        self.assertEqual(st, 200)
        self.assertEqual(len(self.sent()), before)                # nothing went to the cloud
        self.assertTrue(data["choices"][0]["message"]["content"].startswith("m5:"))   # a local machine answered
        self.assertIn("kept local", headers.get("X-LocalLLM-Note", ""))

    def test_only_approved_keys_with_cloud_allowed(self):
        self.assertEqual(self.ask("hi", key=self.key_no_cloud)[0], 403)
        st, data, _ = self.req("POST", "/v1/chat/completions", {"model": "gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]},
                               headers={"X-Client": "alice"})
        self.assertEqual(st, 403)   # a name alone never gets cloud access

    def test_admin_api_never_shows_provider_keys(self):
        for action in ("cloud/accounts", "cloud/status", "cloud/models"):
            st, data = self.admin("GET", action)
            self.assertEqual(st, 200)
            self.assertNotIn("sk-fake-provider-key-1", json.dumps(data))
        self.assertNotIn("sk-fake-provider-key-1", json.dumps(self.req("GET", "/api/state", headers=ADMIN)[1]))
        self.assertEqual(self.req("GET", "/api/cloud/accounts")[0], 401)   # signed out


class TestCloudBudgetsAndFailover(CloudCase):
    def test_budget_refuses_and_failover_to_second_account(self):
        r = self.admin("POST", "cloud/accounts", {"provider": "openai", "label": "second", "api_key": "sk-fake-provider-key-2",
                                                  "base_url": self.fake.url + "/v1"})
        st, data, headers = self.ask("FAIL_QUOTA please")   # the first account says its balance is empty
        # both accounts point at the same fake, which fails the keyword every time: the proxy tried both
        self.assertEqual(st, 503)
        self.assertEqual(sum(1 for x in self.sent() if "FAIL_QUOTA" in json.dumps(x["body"])), 2)
        self.admin("POST", "cloud/accounts/update", {"id": self.acc, "reset": True})
        self.admin("POST", "cloud/accounts/update", {"id": r[1]["id"], "reset": True})
        self.assertEqual(self.admin("POST", "cloud/budgets", {"scope": "all", "unit": "usd", "period": "day", "limit": 0.000001})[0], 200)
        st, data, headers = self.ask("hello", max_tokens=1000)
        self.assertEqual((st, data["error"]["code"]), (429, "budget_exceeded"))
        # The same as the Settings page says: refused, with the limit and when it starts again. No local model answers instead.
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn("A request that would go over a limit is refused: the program that sent it gets an error that says which limit it is and when it starts again.", page)
        self.assertRegex(data["error"]["message"], r"^Cloud budget reached: .+ per day .+ It resets at \d{4}-")


class TestFailClosed(CloudCase):
    gatekeeper_model = Q4   # the fake machines don't answer in the gatekeeper's JSON format

    def test_unusable_gatekeeper_answer_keeps_the_request_local(self):
        before = len(self.sent())
        st, data, headers = self.ask("my neighbour Maria Virtanen lives at Mannerheimintie 5")
        self.assertEqual(st, 200)
        self.assertEqual(len(self.sent()), before)
        self.assertIn("kept local", headers.get("X-LocalLLM-Note", ""))
        stats = self.req("GET", "/api/stats", headers=ADMIN)[1]
        self.assertNotIn("gatekeeper", json.dumps(stats.get("by_client") or []))   # its checks aren't client traffic


class TestGatekeeperModel(CloudCase):
    gatekeeper_model = Q4   # m1 serves the 4-bit: it plays the gatekeeper with a fixed JSON answer

    def test_names_the_model_finds_are_replaced_too(self):
        self.mode("m1", reply=json.dumps({"verdict": "anonymise",
                                          "items": [{"text": "Maria Virtanen", "type": "person"}]}))
        st, data, headers = self.ask("ECHO please greet Maria Virtanen for me")
        self.assertEqual(st, 200, data)
        self.assertNotIn("Maria Virtanen", json.dumps(self.sent()[-1]["body"]))
        self.assertIn("Maria Virtanen", data["choices"][0]["message"]["content"])
        self.assertIn("person", headers["X-LocalLLM-Privacy"])
        # the gatekeeper's own request went to the local machine at high priority and isn't client traffic
        seen = self._req(self.ports["m1"], "GET", "/_hits")[1]["seen"]
        self.assertEqual(seen[-1]["client"], "gatekeeper")


class TestCloudOffWithoutVaultKey(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123"}

    def test_cloud_cannot_be_switched_on(self):
        st, data, _ = self.req("POST", "/api/cloud/enable", {"enabled": True}, headers=ADMIN)
        self.assertEqual(st, 409)
        st, data, _ = self.req("GET", "/api/cloud/status", headers=ADMIN)
        self.assertFalse(data["ready"])
        self.assertTrue(any("VAULT_KEY" in p or "cryptography" in p for p in data["problems"]))


if __name__ == "__main__":
    unittest.main()
