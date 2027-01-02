"""Requests that can't be worked with get one clear 400, reach nobody and cost nothing. And the formats that the cloud part doesn't speak."""
import json
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import ProxyCase, Q8  # noqa: E402

M = [{"role": "user", "content": "hi"}]
ODD = {"a list as the whole body": [M], "a list as model": {"model": ["a"], "messages": M}, "tools: 5": {"tools": 5, "messages": M}, "tools: x": {"tools": "x", "messages": M},
       "no messages": {}, "messages: null": {"messages": None}, "messages: [null]": {"messages": [None]}, "a text as messages": {"messages": "hi"}, "a number as body": 7, "a text as body": "hi",
       "tools: [1]": {"tools": [1], "messages": M}, "model: 5": {"model": 5, "messages": M}}


class Local(ProxyCase):
    def test_each_gets_a_400_that_says_why_and_reaches_no_machine(self):
        for name, body in ODD.items():
            with self.subTest(name):
                st, data, _ = self.req("POST", "/v1/chat/completions", body)
                self.assertEqual((st, data["error"]["code"]), (400, "invalid_request"), data)
                self.assertRegex(data["error"]["message"], "must be|missing")
        self.assertEqual((self.hits("m5"), self.hits("m1")), (0, 0))
        self.assertEqual(self.chat(Q8)[0], 200)

    def test_what_a_machine_may_understand_still_goes_to_it(self):
        for path, body in (("/v1/completions", {"model": Q8, "prompt": "hi"}), ("/v1/embeddings", {"model": Q8, "input": ["hi"]}), ("/v1/responses", {"model": Q8, "input": "hi"}),
                           ("/v1/messages", {"model": Q8, "messages": M, "tools": []}), ("/v1/chat/completions", {"messages": M, "tools": None, "model": None}), ("/v1/chat/completions", {"model": Q8, "messages": []})):
            before = self.hits("m5")
            st, data, _ = self.req("POST", path, body)
            self.assertEqual((st, self.hits("m5")), (200, before + 1), (path, data))

    def test_odd_values_deep_inside_never_end_in_500(self):
        bad = []
        for msg in ({"role": 5, "content": 5}, {"content": {"a": 1}}, {"role": "user", "content": [5, None, {"type": 7}]}, {"role": "user", "content": [{"type": "image_url", "image_url": 5}]}, {"role": "user", "content": [{"type": "file", "file": 5}]}, {}):
            for more in ({}, {"stream": "yes"}, {"reasoning": 5}, {"reasoning_effort": 7}, {"user": 5}, {"tools": [{"function": 5}]}, {"max_tokens": "x"}):
                st, data, _ = self.req("POST", "/v1/chat/completions", dict({"model": Q8, "messages": [msg]}, **more))
                if st not in (200, 400):
                    bad.append((st, msg, more, data))
        self.assertEqual(bad, [])

    def test_an_error_in_anthropic_s_form(self):
        st, data, _ = self.req("POST", "/v1/messages", {"model": "nobody-has-this", "messages": M})
        self.assertEqual((st, data["type"], data["error"]["code"]), (404, "error", "model_not_found"))

    def test_head(self):
        """The same as GET without the body, on a connection that goes on."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        f = s.makefile("rb")
        for path, status in (("/health", 200), ("/api/export", 405), ("/dashboard", 200), ("/v1/models", 200), ("/api/state", 200), ("/metrics", 200), ("/nothing", 404), ("/api/changes", 405), ("/v1/stats/stream", 405), ("/", 302)):
            s.sendall(f"HEAD {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            self.assertEqual(int(f.readline().split()[1]), status, path)
            length = None
            while (line := f.readline().strip()):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            self.assertIsNotNone(length)
            if path in ("/dashboard", "/health"):
                self.assertGreater(length, 5)
        s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")           # nothing of a body was left behind
        self.assertTrue(f.readline().startswith(b"HTTP/1.1 200"))
        self.assertIn(b'"ok": true', f.read())
        s.close()


class Cloud(CloudCase):
    def post(self, path, body):
        return self.req("POST", path, body, headers={"Authorization": "Bearer " + self.key})

    def spent(self):
        return json.dumps(self.admin("GET", "cloud/budgets")[1].get("spend") or self.admin("GET", "cloud/budgets")[1])

    def test_other_formats_get_a_400_that_names_the_right_one(self):
        self.assertEqual(self.ask("hi")[0], 200)
        spent, sent = self.spent(), len(self.fake.requests)
        for path, body in (("/v1/messages/count_tokens", {"messages": M}), ("/v1/embeddings", {"input": "hi"}), ("/v1/completions", {"prompt": "hi"}), ("/v1/audio/speech", {"input": "hi"})):
            for model in ("gpt-6-luna", "claude-sonnet-5-5"):
                st, data, _ = self.post(path, dict(body, model=model))
                self.assertEqual((st, data["error"]["code"]), (400, "format_not_supported"), data)
                self.assertIn("/v1/chat/completions", data["error"]["message"])
        self.assertEqual((self.spent(), len(self.fake.requests)), (spent, sent))
        self.assertEqual(self.post("/v1/chat/completions/", {"model": "gpt-6-luna", "messages": M})[0], 200)

    def test_nothing_odd_is_sent_or_paid(self):
        spent = self.spent()
        for name, body in dict(ODD, **{"messages: []": {"messages": []}, "max_tokens: x": {"messages": M, "max_tokens": "x"}, "n: 0": {"messages": M, "n": 0}, "n: true": {"messages": M, "n": True}, "content: 5": {"messages": [{"role": "user", "content": 5}]},
                                       "no role": {"messages": [{"content": "hi"}]}, "a number as part": {"messages": [{"role": "user", "content": [5]}]}}).items():
            with self.subTest(name):
                st, data, _ = self.post("/v1/chat/completions", dict({"model": "gpt-6-luna"}, **body) if isinstance(body, dict) else body)
                self.assertEqual((st, data["error"]["code"]), (400, "invalid_request"), data)
        self.assertEqual((self.fake.requests, self.spent()), ([], spent))


if __name__ == "__main__":
    unittest.main()
