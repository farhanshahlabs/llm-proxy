"""Start: the admin has a stopped LocalLLMServer load its usual model. Against stand-ins, without a browser."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

KEY = "admin-key-for-tests-123"
ADMIN = {"X-Admin-Key": KEY}


class TestStart(ProxyCase):
    machines = {"studio": {"models": [Q8], "loaded": Q8}, "laptop": {"models": [Q4], "loaded": Q4, "plain": True}}
    config = {"default_chain": [Q8]}
    extra_env = {"LLM_PROXY_ADMIN_KEY": KEY}

    def machine(self, name="studio"):
        return [m for m in self.req("GET", "/api/state", headers=ADMIN)[1]["machines"] if m["id"] == name][0]

    def start(self, name="studio", headers=ADMIN):
        return self.req("POST", "/api/machines/start", {"id": name}, headers=headers)[:2]

    def loads(self):
        return self._req(self.ports["studio"], "GET", "/_hits")[1].get("loads", 0)

    def stop(self, **more):
        self.mode("studio", state="stopped", loaded=None, **more)
        self.wait_for(lambda: self.machine()["state"] == "stopped", msg="studio stopped")

    def events(self):
        return str(self.req("GET", "/api/stats?range=24h", headers=ADMIN)[1]["events"])

    def test_who_may_and_what_can_be_started(self):
        self.stop()
        self.assertEqual(self.start(headers=None)[0], 401)
        self.assertEqual(self.start("nobody")[0], 400)
        self.assertEqual(self.loads(), 0)
        for prepare, name, says in ((lambda: None, "laptop", "isn't a LocalLLMServer"),
                                    (lambda: self.req("POST", "/api/machines/enable", {"id": "studio", "enabled": False}, headers=ADMIN), "studio", "is paused")):
            prepare()
            st, d = self.start(name)
            self.assertEqual((st, says in d["error"]), (409, True), d)
        self.req("POST", "/api/machines/enable", {"id": "studio", "enabled": True}, headers=ADMIN)
        self.assertEqual(self.loads(), 0)
        self.assertEqual(self.start(), (200, {"ok": True, "ready": True}))
        self.assertEqual(self.machine()["state"], "ready")
        self.assertEqual(self.start(), (200, {"ok": True, "ready": True}))                # it runs already: nobody is asked
        self.assertEqual(self.loads(), 1)
        self.stop_machine("studio")
        self.wait_for(lambda: self.machine()["online"] is False, msg="studio gone")
        st, d = self.start()
        self.assertEqual((st, "does not answer" in d["error"]), (409, True), d)

    def test_it_takes_long_and_is_asked_once(self):
        self.stop(load="slow", delay=7)
        st, d = self.start()
        self.assertEqual((st, d), (200, {"ok": True, "ready": False}))
        self.assertEqual(self.start()[0], 200)
        self.assertEqual(self.loads(), 1)
        self.wait_for(lambda: self.machine()["state"] == "ready", timeout=20, msg="ready by itself")
        self.assertNotIn("could not start", self.events())

    def test_it_refuses(self):
        for status, says in ((409, "the model is too large for this Mac"), (401, "did not accept the proxy's key"), (404, "too old"), (500, "could not start")):
            self.stop(load=status)
            st, d = self.start()
            self.assertEqual((st, says in d["error"]), (502, True), d)
            self.mode("studio", state="ready")
            self.wait_for(lambda: self.machine()["state"] == "ready", msg="ready again")

    def test_rest_is_no_event(self):
        self.stop(resting=True)
        self.assertTrue(self.machine()["resting"])
        self.assertNotIn("is stopped", self.events())
        self.mode("studio", state="ready", resting=False)
        self.wait_for(lambda: self.machine()["state"] == "ready", msg="ready again")
        self.stop()
        self.assertIn("studio is stopped", self.events())


if __name__ == "__main__":
    unittest.main()
