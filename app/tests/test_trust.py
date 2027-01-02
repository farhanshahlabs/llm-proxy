"""How far each place is trusted (trust.py): what asks for a level never goes below it, and nothing is sent unchecked because of a level."""
import json
import os
import subprocess
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import modelinfo  # noqa: E402
import trust  # noqa: E402
from test_cloud_e2e import ADMIN, CloudCase  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

SECRET = "hunter2-Sunflower77x"


class FakeState:
    def __init__(self, **data):
        self.data = dict({"backends": {}, "facts": {}}, **data)

    def view(self, key):
        return self.data[key]


class TestLevels(unittest.TestCase):
    def test_defaults_and_the_lower_one_counts(self):
        t = trust.Trust(FakeState(backends={"a": {}, "b": {"trust": "limited"}, "c": {"trust": "typo"}}, facts={"m": {"trust": "limited"}, "n": {"trust": "untrusted"}, "o": {"trust": "oops"}}))
        self.assertEqual([t.machine(b) for b in ("a", "b", "c", "gone")], ["trusted", "limited", "untrusted", "trusted"])
        self.assertEqual([t.local(m, "a") for m in ("x", "m", "n", "o")], ["trusted", "limited", "untrusted", "untrusted"])
        self.assertEqual(t.local("n", "b"), "untrusted")
        self.assertEqual([t.cloud("x", a) for a in ({}, None, {"trust": "limited"}, {"trust": "trusted"})], ["untrusted", "untrusted", "limited", "untrusted"])
        self.assertEqual(t.cloud("n", {"trust": "limited"}), "untrusted")

    def test_lowest_level(self):
        self.assertEqual([trust.lowest_level(v) for v in (None, "", "untrusted", "limited", "trusted")], [None, None, None, "limited", "trusted"])
        for v, most in (("best", "trusted"), ("trusted", "limited"), (3, "trusted")):
            with self.assertRaises(ValueError):
                trust.lowest_level(v, most)
        self.assertEqual([trust.rank(v) for v in (None, "limited", "trusted", "a typo in the file")], [0, 1, 2, 2])

    def test_addresses_on_the_internet(self):
        for url in ("http://m5.local:8080", "http://192.168.1.5:1", "http://nas:80", "http://localhost:1", "http://100.101.1.2:80", "http://x.tail1.ts.net", "http://[fd00::1]:80", "http://host.docker.internal:8080"):
            self.assertFalse(modelinfo.on_the_internet(url), url)
        for url in ("https://api.example.com", "http://8.8.8.8:80"):
            self.assertTrue(modelinfo.on_the_internet(url), url)


class TrustCase(ProxyCase):
    machines = {"m5": {"models": [Q8, Q4], "loaded": Q8}, "friend": {"models": [Q8, Q4], "loaded": Q8}}
    config = {"default_chain": [Q8, Q4], "categories": {"best": {"models": [Q8], "priority": "normal"}, "private": {"models": [Q8], "priority": "normal", "description": "x"}}}
    extra_env = {"LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"], "LLM_PROXY_CIRCUIT_COOLDOWN": "1"}

    def state(self):
        return self.req("GET", "/api/state", headers=ADMIN)[1]

    def admin(self, path, status=200, **body):
        st, data, _ = self.req("POST", "/api/" + path, body, headers=ADMIN)
        self.assertEqual(st, status, data)
        return data

    def key(self, name, **more):
        k = self.admin("keys/create", name=name)
        self.admin("keys/update", id=k["id"], name=name, **more)
        return k["id"], {"Authorization": "Bearer " + k["key"]}


class TestMachines(TrustCase):
    def test_a_request_never_goes_below_its_level(self):
        self.admin("machines/settings", id="friend", trust="limited")
        self.admin("routes", model=Q8, order=["friend", "m5"])                     # the less trusted one would be first
        _, only = self.key("bank", min_trust="trusted")
        _, lim = self.key("mail", min_trust="limited")
        _, any_ = self.key("game")
        self.admin("categories/trust", name="private", min_trust="trusted")
        self.assertEqual(self.chat(Q8, headers=any_)[1], f"friend:{Q8}")
        self.assertEqual(self.chat(Q8, headers=lim)[1], f"friend:{Q8}")
        for model in (Q8, None, "best", "private"):
            self.assertEqual(self.chat(model, headers=only)[1], f"m5:{Q8}", model)
        self.assertEqual(self.chat("private", headers=any_)[1], f"m5:{Q8}")        # the category asks for it
        self.assertEqual(self.chat("private")[1], f"m5:{Q8}")                      # also for somebody without a key
        # the trusted machine goes: no answer is better than one from the other
        self.stop_machine("m5")
        before = self.hits("friend")
        for model, h in ((Q8, only), ("private", any_), (None, only)):
            st, _, data, _ = self.chat(model, headers=h)
            self.assertEqual(st, 503, data)
        self.assertEqual(self.hits("friend"), before)
        self.admin("machines/settings", id="friend", trust="untrusted")
        st, _, data, _ = self.chat(Q8, headers=lim)
        self.assertEqual(st, 503, data)                                            # limited was asked for: m5 would do, but it is off
        self.assertEqual(self.hits("friend"), before)

    def test_nobody_is_trusted_enough(self):
        for m in ("m5", "friend"):
            self.admin("machines/settings", id=m, trust="limited")
        _, only = self.key("bank", min_trust="trusted")
        for stream in (False, True):
            st, data, _ = self.req("POST", "/v1/chat/completions", {"model": Q8, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}, headers=only)
            self.assertEqual((st, data["error"]["code"]), (403, "trust_too_low"))
        self.assertEqual(self.hits("m5") + self.hits("friend"), 0)

    def test_a_model_can_be_trusted_less_than_its_machine(self):
        self.admin("models/facts", model=Q4, trust="untrusted")                    # e.g. a program on the machine that hands it on to a cloud
        _, only = self.key("bank", min_trust="trusted")
        self.assertEqual(self.chat(Q4, headers=only)[0], 403)
        self.assertEqual(self.chat(Q8, headers=only)[0], 200)
        self.admin("models/facts", status=400, model=Q4, trust="trusted")          # never more than the place

    def test_a_level_set_while_a_request_waits_counts(self):
        self.admin("machines/settings", id="friend", trust="limited")
        for m in ("m5", "friend"):
            self.admin("machines/settings", id=m, concurrency=1)
        self.mode("m5", delay=3)
        _, only = self.key("bank", min_trust="trusted")
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.chat(Q8, headers=only, text="SLOW")[1])) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        self.assertEqual(out, [f"m5:{Q8}"] * 2)                                    # the second one waited, the other machine was free

    def test_what_was_set_stays(self):
        kid, h = self.key("bank", min_trust="trusted")
        self.admin("keys/update", id=kid, name="bank 2", weight=2)                 # the dashboard changes other things
        self.admin("keys/update", id=kid, name="bank 2", cloud=True)
        self.assertEqual(self.state()["keys"]["approved"][0]["min_trust"], "trusted")
        self.admin("categories/trust", name="private", min_trust="trusted")
        self.admin("categories", name="private", models=[Q4], priority="high", description="new")
        self.assertEqual(self.state()["categories"]["private"]["min_trust"], "trusted")
        self.admin("machines/settings", id="friend", trust="limited")
        self.admin("machines/settings", id="friend", concurrency=3)
        self.admin("machines/settings", id="friend", api_key="made-up")
        self.proxy.terminate()
        self.proxy.wait(10)
        self.proxy = subprocess.Popen(self.proxy.args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"))
        st = self.state()
        friend = next(m for m in st["machines"] if m["id"] == "friend")
        self.assertEqual((friend["trust"], friend["concurrency"], friend["has_key"]), ("limited", 3, True))
        self.assertEqual((st["keys"]["approved"][0]["min_trust"], st["categories"]["private"]["min_trust"]), ("trusted", "trusted"))
        self.admin("keys/update", id=kid, name="bank", min_trust="")
        self.assertNotIn("min_trust", self.state()["keys"]["approved"][0])
        for path, body in (("keys/update", {"id": kid, "name": "x", "min_trust": "very"}), ("machines/settings", {"id": "m5", "trust": "no"}), ("categories/trust", {"name": "nobody", "min_trust": "limited"}),
                           ("categories", {"name": "c", "models": [Q8], "priority": "normal", "min_trust": "x"})):
            self.admin(path, status=400, **body)


class TestCloud(CloudCase):
    def update(self, aid, status=200, **body):
        st, data, _ = self.req("POST", "/api/cloud/accounts/update", dict(body, id=aid), headers=ADMIN)
        self.assertEqual(st, status, data)

    def lowest(self, level):
        kid = next(k["id"] for k in self.state_keys() if k.get("cloud"))
        self.assertEqual(self.req("POST", "/api/keys/update", {"id": kid, "name": "agent", "min_trust": level}, headers=ADMIN)[0], 200)

    def state_keys(self):
        return self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]["approved"]

    def test_a_cloud_service_below_the_level_gets_nothing(self):
        self.assertEqual(self.admin("GET", "cloud/accounts")[1]["accounts"][0]["trust"], "untrusted")
        self.lowest("limited")
        st, data, h = self.ask("hello")
        self.assertEqual(st, 200, data)
        self.assertEqual(self.sent(), [])                                          # answered in the house instead
        self.assertTrue(data["choices"][0]["message"]["content"].startswith("m5:"))
        self.assertIn("no cloud service with this model is trusted enough", h["X-LocalLLM-Note"])
        self.update(self.acc, trust="limited")
        self.assertEqual(self.ask("hello")[0], 200)
        self.assertEqual(len(self.sent()), 1)
        self.lowest("trusted")                                                     # no cloud service can reach that
        self.assertEqual(self.ask("hello")[0], 200)
        self.assertEqual(len(self.sent()), 1)
        self.update(self.acc, status=400, trust="trusted")

    def test_every_level_is_checked_for_private_data(self):
        self.update(self.acc, trust="limited")
        self.assertEqual(self.ask(f"ECHO the wifi password: {SECRET}")[0], 200)
        self.assertNotIn(SECRET, json.dumps(self.sent()[-1]["body"]))

    def test_only_the_trusted_account_is_tried(self):
        r = self.admin("POST", "cloud/accounts", {"provider": "openai", "label": "keeps nothing", "api_key": "sk-fake-provider-key-2", "base_url": self.fake.url + "/v1"})
        self.update(r[1]["id"], trust="limited")
        self.lowest("limited")
        st, data, _ = self.ask("FAIL_QUOTA please")                                # it is empty: the other one is no way out
        self.assertEqual((st, data["error"]["code"]), (503, "no_cloud_account"))
        self.assertEqual({x["headers"]["authorization"] for x in self.sent()}, {"Bearer sk-fake-provider-key-2"})
        self.assertEqual(self.ask("hello")[0], 503)                                # not even now that only the other one is free
        self.assertEqual({x["headers"]["authorization"] for x in self.sent()}, {"Bearer sk-fake-provider-key-2"})
        self.admin("POST", "models/facts", {"model": "gpt-6-luna", "trust": "untrusted"})
        self.admin("POST", "cloud/accounts/update", {"id": r[1]["id"], "reset": True})
        n = len(self.sent())
        self.assertIn("kept local", self.ask("hello")[2].get("X-LocalLLM-Note", ""))   # the model itself was set lower
        self.assertEqual(len(self.sent()), n)

    def test_a_cloud_category_can_ask_too(self):
        self.assertEqual(self.admin("POST", "cloud/categories", {"name": "cloud-best", "models": ["gpt-6-luna"]})[0], 200)
        self.assertEqual(self.ask("hello", model="cloud-best")[0], 200)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.admin("POST", "cloud/categories/trust", {"name": "cloud-best", "min_trust": "limited"})[0], 200)
        self.assertEqual(self.admin("POST", "cloud/categories", {"name": "cloud-best", "models": ["gpt-6-luna"], "description": "edited"})[0], 200)
        self.assertEqual(self.ask("hello", model="Cloud-Best")[0], 200)
        self.assertEqual(len(self.sent()), 1)
        for bad in ({"name": "cloud-best", "min_trust": "trusted"}, {"name": "nobody", "min_trust": "limited"}):
            self.assertEqual(self.admin("POST", "cloud/categories/trust", bad)[0], 400)

    def test_what_stays_in_the_house_goes_to_a_trusted_machine(self):
        pem = "-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----"
        self.assertEqual(self.admin("POST", "machines/settings", {"id": "m5", "trust": "limited"})[0], 200)
        st, data, _ = self.ask("check this key\n" + pem)
        self.assertEqual((st, data["choices"][0]["message"]["content"][:3]), (200, "m1:"))      # not m5, which would be first
        self.assertEqual(self.admin("POST", "machines/settings", {"id": "m1", "trust": "untrusted"})[0], 200)
        st, data, _ = self.ask("check this key\n" + pem)
        self.assertEqual((st, data["error"]["code"]), (403, "trust_too_low"))
        self.assertEqual((self.sent(), self.hits("m5"), self.hits("m1")), ([], 0, 1))


class TestTheCheckItself(CloudCase):
    gatekeeper_model = Q4

    def test_it_runs_only_on_a_trusted_machine(self):
        answer = json.dumps({"verdict": "send", "items": []})
        for m in ("m5", "m1"):
            self.mode(m, reply=answer)
        self.assertEqual(self.ask("hello")[0], 200)
        self.assertEqual(len(self.sent()), 1)
        self.admin("POST", "machines/settings", {"id": "m1", "trust": "limited"})  # it did the checking until now
        before = self.hits("m1")
        self.assertEqual(self.ask("hello again")[0], 200)
        self.assertEqual((len(self.sent()), self.hits("m1")), (2, before))         # the trusted one checks instead
        self.admin("POST", "machines/settings", {"id": "m5", "trust": "limited"})
        before = self.hits("m5") + self.hits("m1")
        st, data, _ = self.ask("hello once more")
        self.assertEqual((st, data["error"]["code"]), (403, "trust_too_low"))      # nobody may check it: it is not sent, and nobody else gets it
        self.assertEqual((len(self.sent()), self.hits("m5") + self.hits("m1")), (2, before))


del CloudCase, ProxyCase, TrustCase                                               # their tests run where they are at home


if __name__ == "__main__":
    unittest.main()
