"""The page of one client (clients.py): right figures, nobody else's requests, and only for the admin."""
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import clients  # noqa: E402
import store as store_mod  # noqa: E402
from test_cloud_e2e import ADMIN  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

NOW = int(time.time()) // 3600 * 3600 + 1800


class TestView(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = store_mod.Store(os.path.join(tmp.name, "requests.db"))
        self.store.init()

    def log(self, ago, tag="alice", **kw):
        self.store.log_request(dict({"ts": NOW - ago, "tag": tag, "ip": "192.0.2.7", "client": "172.17.0.1", "status": "ok", "model": "org/a", "backend": "Studio", "backend_id": "studio"}, **kw))

    def test_parts_of_a_second(self):
        """An imported history may have them, and then a list was asked for its entry number 3.0."""
        self.log(60)
        self.store.flush()
        with contextlib.closing(sqlite3.connect(self.store.path)) as c, c:
            c.execute("UPDATE requests SET ts = ts + 0.5")
        self.assertEqual(clients.view(self.store, "alice", "name", "24h", now=NOW)["requests_ever"], 1)
        self.assertEqual(self.store.stats("all")["kpis"]["requests"], 1)

    def test_known_results(self):
        for i in range(10):
            self.log(i * 3600, queue_ms=(i + 1) * 1000, ttft_ms=500, gen_ms=1000, latency_ms=(i + 1) * 1000 + 1500, prompt_tokens=1000, completion_tokens=101)
        self.log(60, model="org/b", backend="Laptop", backend_id="laptop", prompt_tokens=5, completion_tokens=5, category="chat")
        self.log(60, status="error", error='{"error": {"message": "the model\\n fell over"}}', model=None, backend=None)
        self.log(120, status="error", error='{"error": {"message": "the model fell over"}}', model=None, backend=None)
        self.log(180, status="client_gone", model=None, backend=None)
        self.log(200, provider="openai", backend=None, backend_id=None, model="gpt-6-luna", cost_usd=0.5, verdict="anonymise", findings='{"person": 2, "email": 1}')
        self.log(210, verdict="kept_local", findings="broken")
        self.log(30, tag="bob", prompt_tokens=777777)
        self.log(30, internal=True)
        self.log(3 * 86400, prompt_tokens=50)
        v = clients.view(self.store, "alice", now=NOW)
        t = v["totals"]
        self.assertEqual((t["requests"], t["ok"], t["errors"], t["tokens_in"], t["tokens_out"], t["cost_usd"]), (16, 13, 2, 10005, 1015, 0.5))
        self.assertEqual((t["wait_s"], t["wait_s_slow"], t["write_tps"], t["read_tps"]), (5.5, 9.1, 100.0, 2000.0))
        self.assertEqual((t["busy_s"], t["waited_s"]), (15, 55))
        self.assertEqual(v["states"], {"ok": 13, "error": 2, "client_gone": 1})
        self.assertEqual((sum(v["course"]["requests"]), v["course"]["requests"][-1], len(v["course"]["t"])), (16, 7, 24))
        self.assertEqual([(m["name"], m["requests"]) for m in v["models"]], [("org/a", 11), ("gpt-6-luna", 1), ("org/b", 1)])
        self.assertEqual({m["name"] for m in v["machines"]}, {"Studio", "Laptop", "Cloud: openai"})
        self.assertEqual([(e["text"], e["count"], e["last"]) for e in v["errors"]], [("the model fell over", 2, NOW - 60)])
        self.assertEqual(v["privacy"], {"checked": 2, "verdicts": {"anonymise": 1, "kept_local": 1}, "hidden": {"person": 2, "email": 1}})
        self.assertEqual((v["requests_ever"], v["first_seen"], v["last_seen"]), (17, NOW - 3 * 86400, NOW))
        self.assertEqual(len(v["recent"]), 17)
        self.assertEqual({r["tag"] for r in v["recent"]}, {"alice"})
        self.assertNotIn("777777", json.dumps(v))
        for span, n in (("7d", 28), ("30d", 30)):
            w = clients.view(self.store, "alice", span=span, now=NOW)
            self.assertEqual((w["totals"]["requests"], sum(w["course"]["requests"]), len(w["course"]["t"])), (17, 17, n))

    def test_by_address_and_without_a_tag(self):
        self.log(10, tag=None, ip="192.0.2.50")
        self.log(20, tag=None, ip=None, client="192.0.2.51")
        self.log(30, tag="carol", ip="192.0.2.50")
        self.assertEqual(clients.view(self.store, "192.0.2.50", now=NOW)["requests_ever"], 1)
        self.assertEqual(clients.view(self.store, "192.0.2.51", now=NOW)["requests_ever"], 1)
        self.assertEqual(clients.view(self.store, "192.0.2.50", by="ip", now=NOW)["requests_ever"], 2)
        self.assertIsNone(clients.view(self.store, "nobody", now=NOW))
        self.assertIsNone(clients.view(self.store, "x' OR 1=1 --", now=NOW))

    def test_recent_are_the_last_50(self):
        for i in range(70):
            self.log(i, prompt_tokens=i)
        v = clients.view(self.store, "alice", now=NOW)
        self.assertEqual([r["prompt_tokens"] for r in v["recent"]], list(range(50)))


class TestThroughTheProxy(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123"}

    def page(self, name, headers=ADMIN, more=""):
        st, d, _ = self.req("GET", f"/api/client?name={quote(name)}{more}", headers=headers)
        return st, d

    def test_only_for_the_admin(self):
        self.chat(Q8, headers={"X-Client": "alice"})
        self.assertEqual(self.page("alice", headers={})[0], 401)
        key = self.req("POST", "/api/keys/create", {"name": "alice"}, headers=ADMIN)[1]["key"]
        self.assertEqual(self.page("alice", headers={"Authorization": "Bearer " + key})[0], 401)
        self.assertNotIn("alice", json.dumps(self.req("GET", "/api/queue")[1]) + json.dumps(self.req("GET", "/api/stats?group=tag")[1]))
        self.assertEqual(self.page("nobody")[0], 404)
        self.assertEqual(self.page("")[0], 404)

    def test_key_limits_override_and_requests_now(self):
        key = self.req("POST", "/api/keys/create", {"name": "Kitchen-tablet", "weight": 2}, headers=ADMIN)[1]["key"]
        self.req("POST", "/api/tags", {"tag": "Kitchen-tablet", "max_per_hour": 30}, headers=ADMIN)
        self.req("POST", "/api/overrides", {"tag": "Kitchen-tablet", "mode": "boost", "minutes": 5}, headers=ADMIN)
        st, d = self.page("Kitchen-tablet")                # never asked for anything yet
        self.assertEqual((st, d["requests_ever"], d["keys"][0]["weight"], d["limits"]["max_per_hour"], d["override"]["mode"]), (200, 0, 2.0, 30, "boost"))
        t = threading.Thread(target=self.chat, args=(Q8,), kwargs={"text": "SLOW", "headers": {"Authorization": "Bearer " + key}})
        t.start()
        self.wait_for(lambda: self.page("Kitchen-tablet")[1]["jobs"], timeout=5)
        self.assertEqual({j["tag"] for j in self.page("Kitchen-tablet")[1]["jobs"]}, {"Kitchen-tablet"})
        t.join()
        self.chat("no-such-model", headers={"Authorization": "Bearer " + key})
        st, d = self.page("Kitchen-tablet", more="&range=7d")
        self.assertEqual((d["totals"]["requests"], d["jobs"], len(d["errors"])), (2, [], 1))
        kpis = next(x for x in self.req("GET", "/api/stats?range=24h&group=tag", headers=ADMIN)[1]["by_tag"] if x["name"] == "Kitchen-tablet")
        self.assertEqual((d["totals"]["tokens_in"], d["totals"]["tokens_out"]), (kpis["tokens_in"], kpis["tokens_out"]))
        self.assertNotIn(key, json.dumps(d))
        self.assertNotIn("sha", json.dumps(d["keys"]))

    def test_style_sheet(self):
        st, css, h = self.req("GET", "/style.css")
        self.assertEqual((st, h["Content-Type"]), (200, "text/css; charset=utf-8"))
        text = css.decode()
        self.assertNotRegex(text, r"https?://|@import|url\(")                                    # nothing from other sites


if __name__ == "__main__":
    unittest.main()
