"""How a page learns that a setting was changed, and how the proxy keeps two people from saving over each other."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import secretbox  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}


class ChangesCase(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"], "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789"}

    def state(self):
        return self.req("GET", "/api/state", headers=ADMIN)[1]

    def send(self, path, seen=None, method="POST", **body):
        st, data, headers = self.req(method, path, body, headers=dict(ADMIN, **({"X-Seen": seen} if seen else {})))
        return st, data, headers.get("X-Rev")

    def rev(self):
        return self.req("GET", "/api/queue", headers=ADMIN)[2]["X-Rev"]

    def changes(self, since, wait=0):
        st, data, headers = self.req("GET", f"/api/changes?wait={wait}&since={since}", headers=ADMIN, timeout=40)
        self.assertEqual(st, 200)
        return data["parts"], headers["X-Rev"]


class TestWhatChanged(ChangesCase):
    def test_every_change_names_its_part(self):
        rows = [("tags", "/api/tags", {"tag": "kitchen"}), ("backends", "/api/machines/enable", {"id": "m1", "enabled": False}), ("backends", "/api/machines/enable", {"id": "m1", "enabled": True}),
                ("routes", "/api/routes", {"model": Q4, "order": ["m1", "m5"]}), ("default_chain", "/api/default_chain", {"models": [Q4]}), ("disabled_models", "/api/models/enable", {"model": Q4, "enabled": False}),
                ("categories", "/api/categories", {"name": "nightly", "models": [Q8], "priority": "high"}), ("categories", "/api/categories/trust", {"name": "nightly", "min_trust": "limited"}),
                ("approved", "/api/keys/create", {"name": "tablet"}), ("overrides", "/api/overrides", {"tag": "kitchen", "mode": "boost"}), ("price_list", "/api/price_list", {"name": "x", "in": 1, "out": 2}),
                ("compare", "/api/compare", {"names": ["x"]}), ("pricing", "/api/pricing", {"model": Q8, "cloud": "x"}), ("alerts", "/api/alerts", {"queue_backlog": 9}), ("facts", "/api/models/facts", {"model": Q8, "note": "n"}),
                ("share", "/api/share/settings", {"enabled": True}), ("share", "/api/share/names", {"id": "m1", "name": "Cellar"}), ("cloud", "/api/cloud/gatekeeper", {"privacy": {"extra_words": ["Rosewood"]}}),
                ("cloud", "/api/cloud/models/enable", {"model": "gpt-6-luna", "enabled": False}), ("budgets", "/api/cloud/budgets", {"limit": 5})]
        if secretbox.AESGCM:
            rows.append(("cloud_accounts", "/api/cloud/accounts", {"provider": "openai", "label": "made up", "api_key": "sk-made-up-0001"}))
        for part, path, body in rows:
            before = self.rev()
            st, data, rev = self.send(path, **body)
            self.assertEqual(st, 200, (path, data))
            parts, now = self.changes(before)
            self.assertIn(part, parts, path)
            self.assertLessEqual(set(parts) - {part}, {"known_models"}, path)                   # and nothing else, so the page loads no more than it must
            self.assertEqual(self.changes(rev)[0], [], "the answer to a change brings the mark with that change")
            self.assertNotEqual(before, now)

    def test_a_question_that_waits_hears_it_at_once(self):
        got, since = [], self.rev()
        t = threading.Thread(target=lambda: got.extend((self.changes(since, wait=1), time.time())))
        t.start()
        time.sleep(1.5)
        self.assertEqual(got, [])
        begun = time.time()
        self.send("/api/tags", tag="kitchen")
        t.join(5)
        self.assertEqual(got[0][0], ["tags"])
        self.assertLess(got[1] - begun, 0.8)
        self.assertEqual(self.changes(since, wait=1)[0], ["tags"])                             # asked too late: the answer is there already

    def test_a_refused_change_is_no_change(self):
        since = self.rev()
        self.assertEqual(self.send("/api/price_list", name="", **{"in": 1, "out": 1})[0], 400)
        self.assertEqual(self.changes(since), ([], since))

    def test_marks_that_say_nothing(self):
        for since in ("", "x", "abcd.1", "a.b.c", "%F0%9F%98%80.1", self.rev().split(".")[0] + ".x", self.rev().split(".")[0] + ".-1"):
            self.assertIsNone(self.changes(since, wait=1)[0], since)                           # at once: load everything

    def test_many_pages_that_wait_hold_nobody_up(self):
        self.assertEqual(self.chat(Q8)[0], 200)      # a new client is a change too, so it is known before
        since, done = self.rev(), []
        for _ in range(60):
            threading.Thread(target=lambda: done.append(self.req("GET", f"/api/changes?since={since}", headers=ADMIN, timeout=60)[1]), daemon=True).start()
        self.wait_for(lambda: len(done) == 20, msg="those above the limit are answered")       # and told to come back later
        self.assertTrue(all(d["full"] and d["parts"] == [] for d in done))
        begun = time.time()
        self.assertEqual(self.chat(Q8)[0], 200)
        self.assertLess(time.time() - begun, 3)
        self.send("/api/tags", tag="kitchen")
        self.wait_for(lambda: len(done) == 60, msg="all of them hear it")
        self.assertEqual([d for d in done[20:] if "tags" not in d["parts"]], [])

    def test_a_page_that_is_closed_frees_its_place(self):
        import socket
        rev = self.rev()
        for _ in range(40):
            with socket.create_connection(("127.0.0.1", self.port)) as s:
                s.sendall(f"GET /api/changes?since={rev} HTTP/1.1\r\nHost: x\r\nX-Admin-Key: {ADMIN['X-Admin-Key']}\r\n\r\n".encode())
                time.sleep(0.02)
        time.sleep(2.5)
        t = time.time()
        threading.Timer(1, lambda: self.send("/api/tags", tag="kitchen")).start()
        st, data, _ = self.req("GET", f"/api/changes?since={rev}", headers=ADMIN)
        self.assertEqual((data["full"], time.time() - t > 0.8), (False, True))


class TestTwoPeople(ChangesCase):
    def test_what_was_changed_meanwhile_is_not_replaced(self):
        rows = [("/api/tags", {"tag": "kitchen", "max_in_flight": 1}, {"tag": "kitchen", "max_in_flight": 2}), ("/api/alerts", {"queue_backlog": 1}, {"queue_backlog": 2}),
                ("/api/categories", {"name": "Chat", "models": [Q8], "priority": 1}, {"name": "chat", "models": [Q4], "priority": 2}), ("/api/default_chain", {"models": [Q4]}, {"models": [Q8]}),
                ("/api/routes", {"model": Q4, "order": ["m1", "m5"]}, {"model": Q4, "order": ["m5", "m1"]}), ("/api/price_list", {"name": "x", "in": 1, "out": 1}, {"name": "x", "in": 2, "out": 2}),
                ("/api/models/facts", {"model": Q8, "note": "a"}, {"model": Q8, "note": "b"}), ("/api/share/names", {"id": "m1", "name": "Cellar"}, {"id": "m1", "name": "Attic"}),
                ("/api/share/mqtt", {"host": "a.lan"}, {"host": "b.lan"}), ("/api/cloud/gatekeeper", {"privacy": {"extra_words": ["one"]}}, {"privacy": {"extra_words": ["two"]}}),
                ("/api/cloud/categories", {"name": "best", "models": ["gpt-6-luna"]}, {"name": "best", "models": ["gpt-6.2-sol"]}), ("/api/cloud/models/price", {"model": "gpt-6-luna", "price": {"in": 1, "out": 1}}, {"model": "gpt-6-luna", "price": {"in": 2, "out": 2}})]
        for path, theirs, mine in rows:
            read = self.rev()
            self.assertEqual(self.send(path, **theirs)[0], 200, path)
            after = self.rev()
            st, data, _ = self.send(path, seen=read, **mine)
            self.assertEqual((st, data.get("changed_elsewhere")), (409, True), (path, data))
            self.assertEqual(self.rev(), after, path + ": nothing was changed")
            self.assertEqual(self.send(path, seen=after, **mine)[0], 200, path)                # it has read it now
            self.assertEqual(self.send(path, **theirs)[0], 200, path)                          # programs that don't say what they read: as before

    def test_other_things_may_have_changed(self):
        read = self.rev()
        self.send("/api/tags", tag="other")
        self.send("/api/alerts", queue_backlog=3)
        self.assertEqual(self.send("/api/tags", seen=read, tag="kitchen")[0], 200)

    def test_only_one_of_many_at_the_same_moment(self):
        read, got, go = self.rev(), [], threading.Barrier(12)

        def one(n):
            go.wait()
            got.append(self.send("/api/tags", seen=read, tag="kitchen", max_in_flight=n + 1)[0])
        ts = [threading.Thread(target=one, args=(n,)) for n in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(got), [200] + [409] * 11)

    def test_a_mark_from_before_a_restart(self):
        read = self.rev()
        self.proxy.terminate()
        self.proxy.wait(10)
        import subprocess
        self.proxy = subprocess.Popen([sys.executable, self.program], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/api/state"))
        self.assertIsNone(self.changes(read)[0])
        self.assertEqual(self.send("/api/tags", seen=read, tag="kitchen")[0], 409)               # the page looks again, and sends it once more
        self.assertEqual(self.send("/api/queue/cancel", seen=read, id=1)[0], 400)               # what replaces nothing isn't held up by it


class TestKept(unittest.TestCase):
    def test_the_list_of_changes_does_not_grow_with_strangers(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, LLM_PROXY_DATA_DIR=d, LLM_PROXY_CONFIG=os.path.join(d, "none.json")):
            import proxy
            st = proxy.State(os.path.join(d, "state.json"))
            for n in range(300):
                st.update(lambda x: x["pending"].__setitem__(f"key:{n}", {"name": str(n)}), defer=True)
            self.assertEqual(list(st.changed), [("pending",)])
            st.update(lambda x: x["tags"].__setitem__("a", {"weight": 2}))
            self.assertEqual({k for k in st.changed if k[0] == "tags"}, {("tags",), ("tags", "a")})
            with open(st.path) as f:
                self.assertEqual(json.load(f)["tags"], {"a": {"weight": 2}})                   # nothing of this is in the file


if __name__ == "__main__":
    unittest.main()
