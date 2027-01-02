"""What is known about each model: the owner's words, and GET /v1/models/info for other programs."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import modelinfo  # noqa: E402
import store as store_mod  # noqa: E402
from test_cloud_e2e import ADMIN, CloudCase  # noqa: E402
from test_proxy import Q4, Q8  # noqa: E402

LUNA = "gpt-6-luna"
MODEL = {"id", "id_is_real", "kind", "costs_money", "available", "trust", "good_for", "note", "price", "context_length", "images", "thinking_levels", "tools", "places"}


class InfoCase(CloudCase):
    machines = {"saras-macbook": {"models": [Q8, Q4], "loaded": Q8}, "m1": {"models": [Q4], "loaded": Q4}}

    def setUp(self):
        super().setUp()
        self.assertEqual(self.admin("POST", "share/settings", {"enabled": True})[0], 200)
        st, d = self.admin("POST", "share/keys", {"name": "Web builder", "for": "models"})
        self.assertEqual(st, 200, d)
        self.info_key = d["key"]
        self.figures_key = self.admin("POST", "share/keys", {"name": "Grafana"})[1]["key"]

    def get(self, path="/v1/models/info", key=None):
        return self.req("GET", path, headers={"Authorization": "Bearer " + key} if key else None)

    def info(self):
        st, d, h = self.get(key=self.info_key)
        self.assertEqual(st, 200, d)
        self.assertEqual(h["Cache-Control"], "no-store")
        return d

    def model(self, mid):
        return next(m for m in self.info()["models"] if m["id"] == mid)

    def facts(self, mid, status=200, **more):
        st, d = self.admin("POST", "models/facts", dict(more, model=mid))
        self.assertEqual(st, status, d)
        return d

    def restart(self):
        self.proxy.terminate()
        self.proxy.wait(10)
        self.proxy = subprocess.Popen(self.proxy.args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"))


class TestTheOwnersWords(InfoCase):
    def test_they_are_kept(self):
        self.facts(Q8, good_for="  code and   long texts ", note="Slow at first.\nThen fine.", price={"in": 0.1, "out": 0.4})
        self.facts(LUNA, good_for="hard questions", trust="untrusted")
        self.restart()
        o = {m["id"]: m for m in self.admin("GET", "models/facts")[1]["models"]}
        self.assertEqual((o[Q8]["good_for"], o[Q8]["note"], o[Q8]["price"], o[Q8]["kind"]), ("code and long texts", "Slow at first.\nThen fine.", {"in": 0.1, "out": 0.4}, "local"))
        self.assertEqual((o[LUNA]["good_for"], o[LUNA]["trust"], o[LUNA]["kind"]), ("hard questions", "untrusted", "cloud"))
        self.assertIsNotNone(o[LUNA]["price"]["in"])                               # from the price list
        self.facts(Q8, note="")                                                    # the other parts stay
        self.assertEqual(self.model(Q8)["good_for"], "code and long texts")
        self.assertIsNone(self.model(Q8)["note"])
        self.facts(Q8, good_for="", price=None)
        self.assertNotIn(Q8, json.load(open(os.path.join(self.tmp.name, "data", "state.json")))["facts"])

    def test_wrong_input(self):
        for more in ({"good_for": "x" * 201}, {"note": "x" * 1001}, {"price": {"in": 1}}, {"price": {"in": -1, "out": 1}}, {"price": {"in": "1", "out": 1}}, {"price": {"in": True, "out": 1}}, {"price": [1, 2]},
                     {"price": {"in": 1, "out": 1, "x": 1}}, {"trust": "trusted"}, {"trust": "a lot"}):
            self.facts(Q8, status=400, **more)
        self.facts("no/such-model", status=400, note="x")
        self.facts(LUNA, status=400, price={"in": 1, "out": 1})                    # one place for a cloud price: the one budgets use
        self.assertEqual(self.req("POST", "/api/models/facts", {"model": Q8, "note": "x"})[0], 401)
        self.assertEqual(self.req("GET", "/api/models/facts")[0], 401)


class TestWhoMayRead(InfoCase):
    def test_keys(self):
        ordinary = self.key
        self.assertEqual(self.get(key=self.info_key)[0], 200)
        self.assertEqual(self.req("GET", "/v1/models/info", headers={"X-Api-Key": self.info_key})[0], 200)
        self.assertEqual(self.req("GET", "/v1/models/info", headers=ADMIN)[0], 200)
        for k in (None, ordinary, "llmmodels_wrong", self.info_key[:-1]):
            self.assertEqual(self.get(key=k)[0], 401, k)
        self.assertEqual(self.get(key=self.figures_key)[0], 403)                   # a key for the figures reads the figures
        self.assertEqual(self.get("/v1/stats", self.figures_key)[0], 200)
        self.admin("POST", "share/settings", {"enabled": False})
        self.assertEqual(self.get(key=self.info_key)[0], 403)
        self.admin("POST", "share/settings", {"enabled": True})
        kid = next(k["id"] for k in self.admin("GET", "share")[1]["keys"] if k["for"] == "models")
        self.assertEqual(self.req("DELETE", "/api/share/keys", {"id": kid}, headers=ADMIN)[0], 200)
        self.assertEqual(self.get(key=self.info_key)[0], 401)
        self.assertEqual(self.admin("POST", "share/keys", {"name": "x", "for": "everything"})[0], 400)
        self.assertNotIn(self.info_key, open(os.path.join(self.tmp.name, "data", "state.json")).read())

    def test_the_key_opens_nothing_else(self):
        self.admin("POST", "share/settings", {"prometheus": True})
        trace = json.dumps(self.req("GET", "/api/state", headers=ADMIN)[1]["keys"])
        for h in ({"Authorization": "Bearer " + self.info_key}, {"X-Api-Key": self.info_key}, {"X-Admin-Key": self.info_key}, {"Authorization": "bearer  " + self.info_key}):
            for method, path in (("GET", "/v1/models"), ("GET", "/models"), ("GET", "/v1/models/" + Q8), ("GET", "/models/info"), ("GET", "/v1/models/info/"), ("GET", "/v1/stats"), ("GET", "/v1/stats/stream"),
                                 ("GET", "/metrics"), ("GET", "/api/state"), ("GET", "/api/stats"), ("GET", "/api/queue"), ("GET", "/api/client"), ("GET", "/api/export"), ("GET", "/api/share"),
                                 ("GET", "/api/share/preview"), ("GET", "/api/models/facts"), ("GET", "/api/cloud/status"), ("GET", "/v1/queue"), ("GET", "/health"), ("GET", "/"), ("GET", "/dashboard"),
                                 ("POST", "/v1/chat/completions"), ("POST", "/v1/models/info"), ("POST", "/v1/embeddings"), ("POST", "/chat/completions"), ("POST", "/api/models/facts"), ("POST", "/api/login"),
                                 ("POST", "/api/import"), ("POST", "/api/share/keys"), ("DELETE", "/api/keys"), ("DELETE", "/v1/models/info")):
                body = {"messages": [{"role": "user", "content": "hi"}]} if method != "GET" else None
                st, data, _ = self.req(method, path, body, headers=h)
                self.assertEqual((st, data["error"]["code"]), (403, "models_key_only"), (method, path, h))
        self.assertEqual(json.dumps(self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]), trace)     # not even a trace
        self.assertEqual(self.hits("saras-macbook") + self.hits("m1"), 0)


class TestWhatItSays(InfoCase):
    def record(self, **kw):
        s = store_mod.Store(os.path.join(self.tmp.name, "data", "requests.db"))
        s.log_request(dict({"ts": int(time.time()) - 600, "status": "ok", "model": Q8, "backend": "saras-macbook", "backend_id": "saras-macbook"}, **kw))
        s.flush()

    def test_places_figures_and_names(self):
        for n in range(1, 12):
            self.record(queue_ms=n * 1000, ttft_ms=2000, gen_ms=1000, prompt_tokens=1500, cached_tokens=500, completion_tokens=n * 10 + 1)
        self.record(model=Q4, backend="m1", backend_id="m1", status="error")
        self.record(model=LUNA, backend="cloud:openai", backend_id=None, provider="openai", gen_ms=1000, ttft_ms=300, completion_tokens=81, prompt_tokens=10, cost_usd=0.5)
        self.admin("POST", "machines/settings", {"id": "m1", "trust": "limited"})
        self.admin("POST", "share/names", {"id": "m1", "name": "Small one"})
        d = self.info()
        self.assertEqual(set(d), {"format", "generated", "proxy_version", "measured_days", "trust_levels", "now", "categories", "models"})
        self.assertEqual((d["format"], d["measured_days"], set(d["trust_levels"])), (1, 7, {"trusted", "limited", "untrusted"}))
        for m in d["models"]:
            self.assertEqual(set(m), MODEL, m["id"])
            for p in m["places"]:
                self.assertEqual(set(p) - {"online", "loaded", "running", "at_once"}, {"name", "trust", "measured"})
                self.assertEqual(tuple(p["measured"]), modelinfo.MEASURED)
        by = {m["id"]: m for m in d["models"]}
        a = by[Q8]
        self.assertEqual((a["kind"], a["costs_money"], a["available"], a["trust"], a["id_is_real"]), ("local", False, True, "trusted", True))
        p = a["places"][0]
        self.assertEqual((p["name"], p["online"], p["loaded"], p["running"], p["at_once"]), ("Machine 1", True, True, 0, 2))
        m = p["measured"]
        self.assertEqual((m["requests"], m["wait_s"], m["wait_s_slow"], m["first_word_s"], m["read_tps"], m["write_tps"], m["write_tps_slow"]), (11, 6.0, 10.0, 2.0, 500.0, 60.0, 20.0))
        b = by[Q4]
        self.assertEqual(b["trust"], "limited")                                    # the lowest of its places: a request may land there
        self.assertEqual({p["name"]: (p["trust"], p["loaded"], p["measured"]["errors"], p["measured"]["wait_s"]) for p in b["places"]}, {"Machine 1": ("trusted", False, 0, None), "Small one": ("limited", True, 1, None)})
        c = by[LUNA]
        self.assertEqual((c["kind"], c["costs_money"], c["available"], c["trust"]), ("cloud", True, True, "untrusted"))
        self.assertEqual([(p["name"], p["measured"]["requests"], p["measured"]["write_tps"]) for p in c["places"]], [("Cloud: openai", 1, 80.0)])
        self.assertGreater(c["price"]["out"], 0)
        self.assertTrue(c["context_length"])
        cats = {x["id"]: x for x in d["categories"]}
        self.assertEqual(cats["best"]["kind"], "local")
        self.assertIn("default", cats)
        self.assertTrue(set(cats["best"]["models"]) <= set(by))
        self.assertEqual(self.admin("GET", "share/preview")[1]["models"]["models"], d["models"])          # the preview is what is sent

    def test_what_is_listed(self):
        self.assertFalse(next(m for m in self.info()["models"] if m["id"].startswith("claude"))["available"])       # no account offers it
        self.admin("POST", "models/enable", {"model": Q4, "enabled": False})
        self.admin("POST", "cloud/models/enable", {"model": LUNA, "enabled": False})
        self.assertEqual({m["id"] for m in self.info()["models"]} & {Q4, LUNA}, set())
        self.admin("POST", "cloud/enable", {"enabled": False})
        self.assertEqual([m["id"] for m in self.info()["models"]], [Q8])
        self.stop_machine("saras-macbook")
        self.wait_for(lambda: self.model(Q8)["available"] is False)
        self.facts(Q8, price={"in": 0, "out": 0})
        self.assertFalse(self.model(Q8)["costs_money"])
        self.facts(Q8, price={"in": 0, "out": 0.2})
        self.assertTrue(self.model(Q8)["costs_money"])

    def test_nothing_private(self):
        """Made-up private things in every place that could end up in the answer."""
        self.admin("POST", "cloud/gatekeeper", {"privacy": {"extra_words": ["Rosewood"]}})
        self.admin("POST", "keys/create", {"name": "matti-phone"})
        for col in ("requested", "client", "error", "tag", "ip", "category", "account", "verdict", "findings", "thinking", "status", "provider", "backend", "backend_id", "model"):
            self.record(**{col: "Sunflower77x matti@koti.fi 192.168.7.21"})
        self.facts(Q8, good_for="ask matti@koti.fi", note="runs on 192.168.7.21, wifi password: Sunflower77x")
        self.facts(Q4, good_for="fine", note="the Rosewood project")
        self.admin("POST", "categories", {"name": "best", "models": [Q8], "priority": "normal", "description": "for matti@koti.fi"})
        self.admin("POST", "cloud/accounts/update", {"id": self.acc, "label": "Matti's account"})
        text = json.dumps(self.info(), ensure_ascii=False)
        for private in ("Sunflower", "matti", "Matti", "koti", "192.168", "osewood", "saras", "alice", "bob", "fake-openai", "acc_", self.fake.url, self.info_key):
            self.assertNotIn(private, text)
        self.assertEqual((self.model(Q8)["good_for"], self.model(Q8)["note"], self.model(Q4)["good_for"]), (None, None, "fine"))
        o = {m["id"]: m for m in self.admin("GET", "models/facts")[1]["models"]}   # the owner sees it all, and why others don't
        self.assertEqual(set(o[Q8]["kept_back"]), {"good_for", "note"})
        self.assertIn("Rosewood", o[Q4]["kept_back"]["note"])


GUIDE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "docs", "MODELS.md")


@unittest.skipUnless(os.path.exists(GUIDE), "the documents aren't here (in the container)")
class TestGuide(InfoCase):
    """The examples in docs/MODELS.md, taken out of the guide and run against the proxy."""

    def setUp(self):
        super().setUp()
        with open(GUIDE, encoding="utf-8") as f:
            self.text = f.read()

    def blocks(self, kind):
        ours = self.text.replace("192.168.1.20:8333", f"127.0.0.1:{self.port}").replace("llmmodels_YOUR_KEY", self.info_key)
        return re.findall(rf"```{kind}\n(.*?)```", ours, re.S)

    def run_it(self, *cmd):
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def test_the_examples_run(self):
        with self.subTest("the example for the shell"):
            if not shutil.which("curl"):
                self.skipTest("the example for the shell needs curl")
            self.assertEqual(json.loads(self.run_it("sh", "-c", self.blocks("bash")[0]))["format"], 1)
        chooses, costs = self.blocks("python")
        self.assertIn(self.run_it(sys.executable, "-c", chooses), (Q8, Q4))
        for m in ("saras-macbook", "m1"):
            self.admin("POST", "machines/settings", {"id": m, "trust": "limited"})
        self.assertEqual(self.run_it(sys.executable, "-c", chooses), "None")       # nothing trusted is left
        self.assertEqual(self.run_it(sys.executable, "-c", chooses + "\nprint(choose('untrusted', may_cost=True) is not None)"), "None\nTrue")
        self.facts(Q8, good_for="code")
        out = self.run_it(sys.executable, "-c", costs)
        self.assertIn(f"{Q8} free None None code", out)
        self.assertRegex(out, LUNA + r" costs money [\d.]+ [\d.]+")

    def test_every_field_is_explained(self):
        d = self.info()
        model = d["models"][0]
        for name in list(d) + list(model) + list(d["categories"][0]) + list(model["places"][0]) + [k for k in model["places"][0]["measured"] if not k.endswith("_slow")]:
            self.assertIn(f"`{name}`", self.text)


del CloudCase


if __name__ == "__main__":
    unittest.main()
