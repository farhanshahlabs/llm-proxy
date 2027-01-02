"""What is booked for a cloud request when no usage comes back, and what is held for it before. Never less than the provider may charge:
an answer that broke off cost nothing in the books, so a limit could be passed without anybody noticing."""
import json
import os
import socket
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import budget  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402

IN, OUT = 0.1 / 1e6, 0.5 / 1e6          # gpt-6-luna, dollars per token
TOOL = {"type": "function", "function": {"name": "look_up", "description": "word " * 4000, "parameters": {"type": "object", "properties": {}}}}


class Estimates(unittest.TestCase):
    def test_tokens(self):
        text = "The quick brown fox jumps over the lazy dog. " * 100       # 1,000 tokens in the usual tokenizers
        self.assertTrue(1000 <= budget.tokens_about(text) <= 1600)
        self.assertGreater(budget.tokens_about("漢字" * 100), 150)
        self.assertEqual(budget.tokens_about("data:image/png;base64," + "A" * 9999), 0)
        self.assertEqual(budget.tokens_about({"type": "image_url", "image_url": {"url": "data:" + "A" * 9999}}), budget.IMAGE_TOKENS)
        self.assertGreater(budget.tokens_about([TOOL]), 4000)

    def test_at_least(self):
        f = budget.at_least
        self.assertEqual(f(None, 500, 8000)["completion_tokens"], 0)
        self.assertEqual(f(None, 500, 8000, seen=70)["prompt_tokens"], 500)
        self.assertEqual(f({"prompt_tokens": 20, "completion_tokens": 300}, 500, 8000, seen=70), {"prompt_tokens": 20, "completion_tokens": 300})
        self.assertEqual(f(None, 5, 8000, seen=70, thought=20, hidden_s=10)["completion_tokens"], 70 + 1500)     # a summary of the thinking
        self.assertEqual(f(None, 5, 8000, seen=70, thought=4000, hidden_s=10)["completion_tokens"], 4070)
        self.assertEqual(f(None, 5, 1000, hidden_s=600)["completion_tokens"], 1000)      # never more than it was allowed to write

    def test_scaled(self):
        p = {"in": 1, "out": 2, "reasoning": None, "above": {"tokens": 1000, "in": 2, "out": 3}}
        self.assertEqual(budget.scaled(p, 2.5), {"in": 2.5, "out": 5.0, "reasoning": None, "above": {"tokens": 1000, "in": 5.0, "out": 7.5}})
        self.assertIs(budget.scaled(p, 1), p)
        self.assertIsNone(budget.scaled(None, 2.5))


class Charges(CloudCase):
    def spent(self):
        return self.admin("GET", "cloud/budgets")[1]["spend"]["day"]

    def limit(self, usd):
        for b in self.admin("GET", "cloud/budgets")[1]["limits"]:
            self.admin("POST", "cloud/budgets/delete", {"id": b["id"]})
        self.assertEqual(self.admin("POST", "cloud/budgets", {"scope": "all", "unit": "usd", "period": "day", "limit": usd})[0], 200)

    def leave(self, text, wait_for=None, seconds=0.0, stream=True, **extra):
        body = json.dumps(dict({"model": "gpt-6-luna", "stream": stream, "messages": [{"role": "user", "content": text}]}, **extra)).encode()
        before = len(self.sent())
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        s.sendall(f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.key}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        got = b""
        while wait_for and wait_for not in got:
            got += s.recv(65536)
        self.wait_for(lambda: len(self.sent()) > before, msg="the provider gets it")
        time.sleep(seconds)
        s.close()
        return time.time()

    def last(self, status):
        self.wait_for(lambda: self.req("GET", "/api/stats?range=1h", headers=self.ADMIN)[1]["recent"][0]["status"] == status, msg=status)
        return self.req("GET", "/api/stats?range=1h", headers=self.ADMIN)[1]["recent"][0]

    ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}

    def test_a_whole_answer_costs_what_the_provider_says(self):
        self.fake.usage = {"prompt_tokens": 1000, "completion_tokens": 100}
        for stream in (False, True):
            before = self.spent()["usd"]
            self.assertEqual(self.ask("hello", stream=stream)[0], 200)
            self.wait_for(lambda: self.spent()["usd"] > before)
            self.assertAlmostEqual(self.spent()["usd"] - before, 1000 * IN + 100 * OUT, places=9)

    def test_a_client_that_leaves_mid_reply(self):
        self.fake.reply = "word " * 400
        self.fake.delay = 0.05
        left = self.leave("SLOW " + "please " * 1000, wait_for=b"rd word", seconds=0.5)
        self.wait_for(lambda: self.fake.cut_at, msg="the provider is told")
        self.assertLess(self.fake.cut_at - left, 2)
        self.last("client_gone")
        s = self.spent()
        self.assertGreater(s["usd"], 1000 * IN)
        self.assertLess(s["usd"], 8192 * OUT)
        self.assertEqual(self.admin("GET", "cloud/accounts")[1]["accounts"][0]["status"], "healthy")

    def test_a_client_that_leaves_before_the_first_word(self):
        """The model thinks and nothing of it is seen: its time counts."""
        left = self.leave("SILENT", seconds=2)
        self.wait_for(lambda: self.fake.cut_at, msg="the provider is told")
        self.assertLess(self.fake.cut_at - left, 2)
        self.last("client_gone")
        self.assertGreater(self.spent()["usd"], 1.9 * budget.HIDDEN_TPS * OUT)
        self.assertEqual(len(self.sent()), 1)

    def test_an_answer_in_one_piece_is_let_finish(self):
        """Then its real usage is known."""
        self.fake.usage = {"prompt_tokens": 1000, "completion_tokens": 100}
        self.fake.reply = lambda text: time.sleep(1.5) or "done"
        self.leave("hello", stream=False, seconds=0.1)
        self.wait_for(lambda: self.spent()["usd"], msg="the books")
        self.assertAlmostEqual(self.spent()["usd"], 1000 * IN + 100 * OUT, places=9)
        self.assertIsNone(self.fake.cut_at)

    def test_a_line_that_breaks(self):
        st, raw, _ = self.ask("DROP " + "please " * 1000, stream=True)
        self.assertEqual(st, 200)
        self.wait_for(lambda: self.spent()["usd"], msg="the books")
        self.assertGreater(self.spent()["usd"], 1000 * IN)

    def test_a_refusal_costs_nothing(self):
        self.assertEqual(self.ask("FAIL_500")[0], 503)
        self.assertEqual(self.ask("FAIL_400")[0], 400)
        self.assertEqual(self.spent()["usd"], 0)

    def test_the_hold_counts_answers_tools_and_tier(self):
        """Each of them alone passes a limit that the plain request stays under."""
        plain = dict(max_tokens=1000)
        self.limit(1000 * OUT * 1.5)
        self.assertEqual(self.ask("hello", **plain)[0], 200)
        for more in ({"n": 3}, {"tools": [dict(TOOL, function=dict(TOOL["function"], description="word " * 8000))]}, {"service_tier": "priority"}):
            st, data, _ = self.ask("hello", **dict(plain, **more))
            self.assertEqual((st, data["error"]["code"]), (429, "budget_exceeded"), list(more))
        self.assertEqual(self.ask("hello", **dict(plain, service_tier="flex"))[0], 200)

    def test_the_tier_that_was_used_is_booked(self):
        self.fake.usage = {"prompt_tokens": 1000, "completion_tokens": 100}
        usual = 1000 * IN + 100 * OUT
        for asked, used, factor in (("priority", None, 2.5), ("priority", "default", 1), ("auto", "priority", 2.5)):
            for stream in (False, True):
                self.fake.tier = used
                before = self.spent()["usd"]
                self.assertEqual(self.ask("hello", stream=stream, service_tier=asked)[0], 200)
                self.wait_for(lambda: self.spent()["usd"] > before)
                self.assertAlmostEqual(self.spent()["usd"] - before, usual * factor, places=9, msg=(asked, used, stream))


if __name__ == "__main__":
    unittest.main()
