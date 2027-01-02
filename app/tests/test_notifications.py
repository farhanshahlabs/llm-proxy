"""Nothing a test makes up appears on the screen of the Mac it runs on, and the owner gets one message per program, not one per request.

A stand-in for `osascript` comes first in PATH and writes down what it is called with. The real one is never reached here, whatever goes wrong."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_ask_first import AskCase  # noqa: E402
from test_cloud_e2e import ADMIN  # noqa: E402


class StandIn(AskCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls = os.path.join(tmp.name, "calls")
        program = os.path.join(tmp.name, "osascript")
        with open(program, "w") as f:
            f.write(f"#!/bin/sh\necho \"$*\" >> '{self.calls}'\n")
        os.chmod(program, 0o755)
        self.extra_env = dict(self.extra_env, PATH=tmp.name + os.pathsep + os.environ.get("PATH", ""))
        super().setUp()

    def shown(self):
        try:
            with open(self.calls) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def sent(self):
        return [a["text"] for a in self.req("GET", "/api/state", headers=ADMIN)[1]["alerts_sent"] if "asks to use the cloud" in a["title"]]

    def three_at_once(self):
        ends = [self.go(f"hello number {i}") for i in range(3)]
        self.waiting(3)
        return ends


class TestNothingOnTheScreen(StandIn):
    def test_ask_first_and_every_other_alert(self):
        self.three_at_once()
        self.admin("POST", "alerts", {"macos": True})                          # also when a test, or a backup it restores, switches it on
        self.assertEqual(self.admin("POST", "alerts/test")[0], 200)
        self.stop_machine("m1")
        self.wait_for(lambda: len(self.req("GET", "/api/state", headers=ADMIN)[1]["alerts_sent"]) >= 3, timeout=30, msg="three alerts that would be shown")
        time.sleep(1)
        self.assertEqual(self.shown(), [])


@unittest.skipUnless(sys.platform == "darwin", "notifications of this kind are only on a Mac")
class TestOnTheOwnersScreen(StandIn):
    extra_env = dict(StandIn.extra_env, LLM_PROXY_MACOS_ALERTS="1")

    def test_one_message_for_several_requests(self):
        ends = self.three_at_once()
        self.wait_for(self.shown, msg="the message")
        time.sleep(1)
        self.assertEqual(len(self.shown()), 1, self.shown())
        self.assertIn("alice wants to send a request to gpt-6-luna", self.shown()[0])
        self.assertNotIn("hello", self.shown()[0])
        self.assertEqual(len(self.sent()), 1)
        first, second, third = (w["id"] for w in self.waiting(3))
        self.admin("POST", "cloud/ask", {"id": first, "answer": "send"})         # the owner was there: news is news again
        self.waiting(2)
        end = self.go("hello once more")
        self.waiting(3)
        self.wait_for(lambda: len(self.shown()) == 2, msg="the second message")
        for w in self.waiting(3):
            self.admin("POST", "cloud/ask", {"id": w["id"], "answer": "local"})
        for e in ends + [end]:
            self.assertEqual(e()[0], 200)
        self.assertEqual(len(self.shown()), 2)


if __name__ == "__main__":
    unittest.main()
