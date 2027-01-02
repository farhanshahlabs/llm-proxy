"""What somebody without the admin key gets to see, address by address. The setup is full of private things: names of computers and people,
addresses, a budget, a cloud account, notes. None of them may be in any answer."""
import json
import os
import re
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import secretbox  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8, ROOT  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}
PRIVATE = ("virtanen", "saras", "attic", "alice", "bob-laptop", "sunflower", "accounting", "127.0.0.1:", "acc_", "budget", "wrong admin key", "hooks.example")
# Every address that answers a GET. A new one has to be added here, and with it the question what it gives away.
OPEN = ("/", "/chat", "/dashboard", "/settings", "/style.css", "/live.js", "/health", "/admin/health", "/v1/models", "/models", "/v1/models/" + Q8, "/models/" + Q8, "/api/state",
        "/api/stats", "/api/queue", "/v1/queue", "/queue", "/metrics")
ADMIN_ONLY = ("/api/client", "/api/client/monthly", "/api/share", "/api/share/preview", "/api/export", "/api/backup", "/api/cloud/status", "/api/cloud/accounts", "/api/cloud/models", "/api/cloud/budgets",
              "/api/cloud/gatekeeper", "/api/cloud/log", "/api/cloud/firsts", "/api/cloud/ask", "/api/models/facts", "/api/changes")
WITH_ITS_KEY = ("/v1/stats", "/v1/stats/stream", "/v1/models/info")


class SignedOutCase(ProxyCase):
    machines = {"saras-macbook": {"models": [Q8, Q4], "loaded": Q8}, "virtanen-attic": {"models": [Q4], "loaded": Q4}}
    config = {"default_chain": [Q8, Q4], "alerts": {"webhook": "https://hooks.example/abc", "macos": False},
              "categories": {"best": {"models": [Q8], "priority": "normal", "description": "Good answers", "allow_switch": ["saras-macbook"]}}}
    extra_env = {"LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"], "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789", "LLM_PROXY_NAME": "Virtanen family AI"}

    def state(self):
        return self.req("GET", "/api/state", headers=ADMIN)[1]

    def admin(self, path, method="POST", **body):
        st, data, _ = self.req(method, path, body, headers=ADMIN)
        self.assertEqual(st, 200, data)
        return data

    def clean(self, where, *what):
        text = json.dumps([x.decode("utf-8", "replace") if isinstance(x, bytes) else x for x in what], ensure_ascii=False).lower()
        for p in PRIVATE:
            self.assertNotIn(p, text, where)

    def fill(self):
        """One of everything the admin has. Without the cryptography package there can be no cloud account; everything else is checked all the same."""
        with self.subTest("a cloud account"):
            if not secretbox.AESGCM:
                self.skipTest("a cloud account needs the cryptography package")
            self.admin("/api/cloud/accounts", provider="openai", label="Virtanen accounting", api_key="sk-made-up-sunflower-0001")
        self.admin("/api/cloud/budgets", scope="all", unit="usd", period="month", limit=20)
        self.key = self.admin("/api/keys/create", name="alice-phone")["key"]
        self.admin("/api/tags", tag="bob-laptop", priority="high")
        self.admin("/api/models/facts", model=Q8, good_for="Virtanen accounting", note="alice likes it")
        self.admin("/api/machines/settings", id="virtanen-attic", trust="limited")
        self.assertEqual(self.chat(Q8, headers={"Authorization": "Bearer " + self.key})[0], 200)
        self.assertEqual(self.chat(Q8, headers={"X-Client": "bob-laptop"})[0], 200)
        self.chat("Sunflower77x", headers={"X-Client": "bob-laptop"})
        self.req("POST", "/api/login", {"key": "wrong"})
        self.wait_for(lambda: self.req("GET", "/api/stats", headers=ADMIN)[1]["kpis"]["requests"] >= 3)

    def busy(self):
        """Requests that are running and waiting while we look."""
        self.mode("saras-macbook", delay=6)
        for h, model in (({"X-Client": "bob-laptop"}, Q8), ({"Authorization": "Bearer " + self.key}, Q8), ({"X-Client": "bob-laptop"}, Q8)):
            self.run_bg(self.chat, model, headers=h, text="SLOW")
        self.wait_for(lambda: len(self.req("GET", "/api/queue", headers=ADMIN)[1]["jobs"]) == 3)

    def run_bg(self, fn, *a, **kw):

        def run():
            try:
                fn(*a, **kw)
            except OSError:              # the proxy was stopped at the end of the test
                pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 20)


class TestEveryAddress(SignedOutCase):
    def test_nothing_private_at_any_address(self):
        self.fill()
        self.busy()
        for path in OPEN:
            st, data, headers = self.req("GET", path)
            self.assertIn(st, (200, 302), path)
            if not (isinstance(data, bytes) and b"<!DOCTYPE" in data[:20]) and path not in ("/style.css", "/live.js"):      # the pages are the same for everybody
                self.clean(path, data, {k: v for k, v in headers.items() if k != "Date"})
        for span in ("1h", "all"):
            for group in ("backend", "machine", "tag", "category", "model", "priority", "ip", "client", "error"):
                path = f"/api/stats?range={span}&group={group}"
                self.clean(path, self.req("GET", path)[1])
        for path in ADMIN_ONLY + tuple(p + "?name=alice-phone" for p in ADMIN_ONLY[:1]):
            st, data, _ = self.req("GET", path)
            self.assertEqual(st, 401, path)
            self.clean(path, data)
        for path in WITH_ITS_KEY:
            self.assertIn(self.req("GET", path)[0], (401, 403), path)
        # and the same with an ordinary key, which isn't the admin's
        for path in OPEN:
            st, data, _ = self.req("GET", path, headers={"Authorization": "Bearer " + self.key})
            if path not in ("/v1/queue", "/queue") and not isinstance(data, bytes):                       # those are its own requests
                self.clean(path, data)

    def test_nobody_learns_that_a_setting_was_changed(self):
        before = {p: self.req("GET", p) for p in ("/api/state", "/api/queue")}
        self.admin("/api/tags", tag="bob-laptop", priority="high")
        self.assertIn("X-Rev", self.req("GET", "/api/queue", headers=ADMIN)[2])                 # what tells the admin's other windows
        for path in OPEN + ("/api/stats?group=tag",):
            self.assertNotIn("X-Rev", self.req("GET", path)[2], path)
            self.assertNotIn("X-Rev", self.req("GET", path, headers={"Authorization": "Bearer made-up"})[2], path)
        self.assertEqual({p: sorted(d) for p, (_s, d, _h) in before.items()}, {p: sorted(self.req("GET", p)[1]) for p in before})
        for ask in ("/api/changes", "/api/changes?wait=1&since=x.1", "/api/changes?wait=0"):
            st, data, headers = self.req("GET", ask, timeout=5)                                  # at once, not after waiting
            self.assertEqual((st, sorted(data), "X-Rev" in headers), (401, ["error", "ok"], False))
        self.assertNotIn("X-Rev", self.req("POST", "/api/tags", {"tag": "x"})[2])

    def test_the_list_above_is_complete(self):
        with open(os.path.join(ROOT, "proxy.py"), encoding="utf-8") as f:
            code = re.search(r"    def do_GET\(self\):\n(.*?)\n    def ", f.read(), re.S).group(1)
        known = set(OPEN + ADMIN_ONLY + WITH_ITS_KEY)
        for path in re.findall(r'"(/[\w/.]*)"', code):
            self.assertTrue(path in known or any(k.startswith(path) for k in known if path.endswith("/")) or path in ("/api/share", "/models/"), path)

    def test_every_change_needs_the_admin(self):
        for method, path in (("POST", "/api/machines"), ("DELETE", "/api/machines"), ("POST", "/api/machines/settings"), ("POST", "/api/machines/start"), ("POST", "/api/categories"), ("POST", "/api/keys/create"),
                             ("POST", "/api/keys/update"), ("DELETE", "/api/keys"), ("POST", "/api/queue/cancel"), ("POST", "/api/queue/next"), ("POST", "/api/overrides"), ("POST", "/api/alerts/test"), ("POST", "/api/check"),
                             ("POST", "/api/import"), ("POST", "/api/import/apply"), ("POST", "/api/restore/check"), ("POST", "/api/restore/apply"), ("POST", "/api/share/keys"), ("POST", "/api/cloud/enable"), ("POST", "/api/cloud/preview"), ("POST", "/api/models/facts"), ("POST", "/api/categories/trust"), ("POST", "/api/cloud/categories/trust"), ("POST", "/api/anything")):
            st, data, _ = self.req(method, path, {"id": "saras-macbook"})
            self.assertEqual(st, 401, path)
            self.clean(path, data)


class TestWhatIsLeft(SignedOutCase):
    def test_state_still_says_what_can_be_served(self):
        v = self.req("GET", "/api/state")[1]
        self.assertEqual([(m["id"], m["name"], m["online"], m["loaded"]) for m in v["machines"]], [("Machine 1", "Machine 1", True, Q8), ("Machine 2", "Machine 2", True, Q4)])
        self.assertEqual(v["effective_default"], [Q8, "Machine 1"])
        self.assertEqual(v["categories"]["best"]["now"], [[Q8, "Machine 1"]])
        self.assertEqual({x["id"] for m in v["models"] for x in m["machines"]}, {"Machine 1", "Machine 2"})
        self.assertEqual(v["name"], "")                                                # "Virtanen family AI" holds a name
        for gone in ("keys", "tags", "alerts", "overrides"):
            self.assertNotIn(gone, v)
        self.assertEqual(set(v["machines"][0]) & {"url", "error", "has_key", "concurrency", "trust"}, set())
        self.assertEqual(self.state()["machines"][0]["name"], "saras-macbook")         # the admin sees the real ones
        self.admin("/api/share/names", id="saras-macbook", name="Big Mac")
        self.assertEqual(self.req("GET", "/api/state")[1]["machines"][0]["name"], "Big Mac")

    def test_statistics_by_machine(self):
        self.assertEqual(self.chat(Q8)[0], 200)
        self.wait_for(lambda: self.req("GET", "/api/stats?group=backend", headers=ADMIN)[1]["kpis"]["ok"] == 1)
        s = self.req("GET", "/api/stats?group=machine")[1]
        self.assertEqual([m["name"] for m in s["by_backend"]], ["Machine 1"])
        self.assertEqual(list(s["series"]["groups"]), ["Machine 1"])
        self.assertEqual((s["events"], s["recent"], s["by_client"], s["by_tag"]), ([], [], [], []))
        self.assertEqual([m["name"] for m in self.req("GET", "/api/stats?group=machine", headers=ADMIN)[1]["by_backend"]], ["saras-macbook"])

    def test_metrics(self):
        self.fill()
        text = self.req("GET", "/metrics")[1].decode()
        self.assertIn('llmproxy_machine_up{machine="Machine 1"} 1', text)
        self.assertIn("\nllmproxy_queue_running 0", text)                              # what other programs read without a key
        self.assertNotIn("cloud", text)
        full = self.req("GET", "/metrics", headers=ADMIN)[1].decode()
        self.assertIn('llmproxy_machine_up{machine="saras-macbook"} 1', full)
        self.assertIn("llmproxy_budget_used_ratio{", full)
        self.assertEqual("llmproxy_cloud_account_healthy{" in full, bool(secretbox.AESGCM))


class TestRequests(SignedOutCase):
    def test_who_answered(self):
        self.assertEqual(self.chat(Q8)[3]["X-LocalLLM-Machine"], "Machine 1")
        self.assertEqual(self.chat(Q8, headers={"X-Client": "saras-macbook"})[3]["X-LocalLLM-Machine"], "Machine 1")
        key = self.admin("/api/keys/create", name="alice-phone")["key"]
        self.assertEqual(self.chat(Q8, headers={"Authorization": "Bearer " + key})[3]["X-LocalLLM-Machine"], "saras-macbook")
        self.assertEqual(self.chat(Q8, headers=ADMIN)[3]["X-LocalLLM-Machine"], "saras-macbook")
        # approved by name only: anybody can send a name
        self.chat(Q8, headers={"X-Client": "bob"})
        p = next(p for p in self.state()["keys"]["pending"] if p["name"] == "bob")
        self.admin("/api/keys/approve", id=p["id"])
        self.assertEqual(self.chat(Q8, headers={"X-Client": "bob"})[3]["X-LocalLLM-Machine"], "Machine 1")

    def test_errors_name_no_machine(self):
        for mode in ("broken", "bad_request"):
            self.mode("saras-macbook", mode=mode)
            st, _, data, headers = self.chat(Q8)
            self.assertIn(st, (400, 503))
            self.clean(mode, data, headers)
        self.stop_machine("saras-macbook")
        st, _, data, headers = self.chat(Q8)
        self.assertEqual(st, 503)
        self.clean("offline", data, headers)
        self.assertIn("Machine 1 unreachable", data["error"]["message"])
        self.wait_for(lambda: "saras-macbook unreachable" in str(self.req("GET", "/api/stats", headers=ADMIN)[1]["recent"][0]["error"]))    # the admin's log says it all

    def test_the_queue_shows_only_the_own_requests(self):
        self.fill()
        self.busy()
        mine = lambda **h: [j["id"] for j in self.req("GET", "/v1/queue", headers=h)[1]["requests"]]
        self.assertEqual(len(mine(**{"X-Client": "bob-laptop"})), 2)
        self.assertEqual(mine(**{"X-Client": "alice-phone"}), [])                      # the name of a key isn't the key
        self.assertEqual(len(mine(Authorization="Bearer " + self.key)), 1)
        self.assertEqual(len(mine(Authorization="Bearer " + self.key, **{"X-Client": "bob-laptop"})), 1)
        self.assertEqual(mine(), [])
        # what a client typed as the model is not repeated to others
        self.assertEqual({j["requested"] for j in self.req("GET", "/api/queue")[1]["jobs"]}, {Q8})
        self.assertEqual({j["machine"] for j in self.req("GET", "/api/queue")[1]["jobs"]} - {None}, {"Machine 1"})


class TestAnotherAddress(SignedOutCase):
    extra_env = dict(SignedOutCase.extra_env, LLM_PROXY_TRUSTED_PROXIES="127.0.0.1/32")

    def test_a_borrowed_name_shows_nothing(self):
        self.mode("saras-macbook", delay=5)
        self.run_bg(self.chat, Q8, headers={"X-Client": "bob-laptop", "X-Forwarded-For": "10.0.0.5"}, text="SLOW")
        self.wait_for(lambda: self.req("GET", "/api/queue", headers=ADMIN)[1]["jobs"])
        ask = lambda ip: self.req("GET", "/v1/queue", headers={"X-Client": "bob-laptop", "X-Forwarded-For": ip})[1]["requests"]
        self.assertEqual((len(ask("10.0.0.5")), len(ask("10.0.0.6"))), (1, 0))


class TestOpenInstall(ProxyCase):
    machines = {"saras-macbook": {"models": [Q8], "loaded": Q8}}
    config = {"default_chain": [Q8]}

    def test_without_an_admin_key_everything_is_as_it_was(self):
        self.assertEqual(self.state()["machines"][0]["name"], "saras-macbook")
        self.assertEqual(self.chat(Q8)[3]["X-LocalLLM-Machine"], "saras-macbook")
        self.assertIn('machine="saras-macbook"', self.req("GET", "/metrics")[1].decode())


if __name__ == "__main__":
    unittest.main()
