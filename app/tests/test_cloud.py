"""Tests for cloud.py against the in-process fake provider (tests/fake_provider.py). No real network.

Run from app/:  python3 -m unittest tests.test_cloud -v"""
import email.utils
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

import cloud  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402

KEY = "sk-test-provider-key-123"
CLIENT_BODY_EXTRAS = {"user": "alice@example.com", "metadata": {"device": "alice-laptop"}, "x_client": "pi",
                      "X-Forwarded-For": "10.0.0.5", "safety_identifier": "alice", "chat_template_kwargs": {}}


def body(text, **extra):
    b = {"model": "client-name", "messages": [{"role": "system", "content": "Be brief."},
                                              {"role": "user", "content": text}]}
    b.update(CLIENT_BODY_EXTRAS)
    b.update(extra)
    return b


class FakeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = FakeProvider().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def setUp(self):
        self.fake.requests.clear()
        self.fake.script.clear()

    def url(self, provider):
        return self.fake.url + ("" if provider == "deepseek" else "/v1")

    def assert_clean(self, req, provider):
        """No client header or identifying body field reached the provider."""
        h = req["headers"]
        if provider == "anthropic":
            self.assertNotIn("authorization", h)
            self.assertEqual(h["x-api-key"], KEY)
            self.assertEqual(h["anthropic-version"], "2026-10-21")
        else:
            self.assertEqual(h["authorization"], "Bearer " + KEY)
            self.assertNotIn("x-api-key", h)
        for bad in ("x-client", "x-forwarded-for", "cookie", "http-referer", "x-title", "x-real-ip"):
            self.assertNotIn(bad, h)
        allowed = {"content-type", "accept", "authorization", "x-api-key", "anthropic-version", "host",
                   "content-length", "accept-encoding"}
        self.assertEqual(set(h) - allowed, set(), "unexpected headers sent upstream")
        b = req["body"] or {}
        for bad in ("user", "metadata", "x_client", "X-Forwarded-For", "safety_identifier", "chat_template_kwargs"):
            self.assertNotIn(bad, b)


class TestOpenAIStyle(FakeCase):
    def test_openai_stream_usage_and_headers(self):
        src = body("hi", max_tokens=100)
        before = repr(src)
        r = cloud.call("openai", KEY, "gpt-5-mini", src, stream=True, base_url=self.url("openai"))
        chunks = list(r.events())
        self.assertEqual(repr(src), before, "caller's body must not be mutated")
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
        self.assertEqual(text, "Hello from gpt-5-mini")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertEqual(r.usage, {"prompt_tokens": 40, "completion_tokens": 9, "cached_tokens": 16,
                                   "cache_write_tokens": 0, "reasoning_tokens": 0, "cost_usd": None})
        req = self.fake.last()
        self.assert_clean(req, "openai")
        self.assertTrue(req["body"]["stream_options"]["include_usage"])
        self.assertEqual(req["body"]["model"], "gpt-5-mini")
        self.assertEqual(req["body"]["max_completion_tokens"], 100)
        self.assertNotIn("max_tokens", req["body"])
        self.assertTrue(req["path"].endswith("/v1/chat/completions"))

    def test_openai_non_stream(self):
        r = cloud.call("openai", KEY, "gpt-5", body("hi THINK"), stream=False, base_url=self.url("openai"))
        j = r.json()
        self.assertEqual(j["choices"][0]["message"]["content"], "Hello from gpt-5")
        self.assertEqual(r.usage["reasoning_tokens"], 4)
        self.assertNotIn("stream", self.fake.last()["body"])
        self.assert_clean(self.fake.last(), "openai")

    def test_deepseek_reasoning_and_cache(self):
        r = cloud.call("deepseek", KEY, "deepseek-reasoner", body("THINK please"), stream=True,
                       base_url=self.url("deepseek"))
        chunks = list(r.events())
        reasoning = "".join(c["choices"][0]["delta"].get("reasoning_content") or "" for c in chunks if c["choices"])
        self.assertEqual(reasoning, "Thinking about it.")
        self.assertEqual(r.usage["cached_tokens"], 16)
        self.assertEqual(r.usage["reasoning_tokens"], 4)
        self.assertTrue(self.fake.last()["path"].endswith("/chat/completions"))
        self.assert_clean(self.fake.last(), "deepseek")

    def test_deepseek_reasoning_content_only_in_current_turn(self):
        msgs = [{"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1", "reasoning_content": "old thoughts"},
                {"role": "user", "content": "q2"},
                {"role": "assistant", "content": None, "reasoning_content": "current thoughts",
                 "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "42"}]
        cloud.call("deepseek", KEY, "deepseek-chat", {"messages": msgs}, stream=False,
                   base_url=self.url("deepseek")).json()
        sent = self.fake.last()["body"]["messages"]
        self.assertNotIn("reasoning_content", sent[1])
        self.assertEqual(sent[3]["reasoning_content"], "current thoughts")

    def test_openrouter_cost_and_usage_accounting(self):
        r = cloud.call("openrouter", KEY, "anthropic/claude-sonnet-5", body("hi", reasoning_effort="high"),
                       stream=True, base_url=self.url("openrouter"))
        list(r.events())
        self.assertAlmostEqual(r.usage["cost_usd"], 0.00123)
        b = self.fake.last()["body"]
        self.assertEqual(b["usage"], {"include": True})
        self.assertEqual(b["reasoning"], {"effort": "high"})
        self.assertNotIn("reasoning_effort", b)
        self.assert_clean(self.fake.last(), "openrouter")

    def test_tool_call_stream(self):
        r = cloud.call("openai", KEY, "gpt-5", body("TOOL"), stream=True, base_url=self.url("openai"))
        chunks = list(r.events())
        args = "".join(tc["function"].get("arguments") or "" for c in chunks if c["choices"]
                       for tc in c["choices"][0]["delta"].get("tool_calls") or [])
        self.assertEqual(args, '{"city": "Oslo"}')

    def test_vendor_message_fields_dropped(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "a", "thinking_blocks": [{"type": "thinking"}],
                 "reasoning_content": "x"},
                {"role": "user", "content": "q2", "x_private": 1, "name": "alice"}]
        cloud.call("openai", KEY, "gpt-5", {"messages": msgs}, stream=False, base_url=self.url("openai")).json()
        sent = self.fake.last()["body"]["messages"]
        self.assertEqual(sent[1], {"role": "assistant", "content": "a"})
        self.assertEqual(sent[2], {"role": "user", "content": "q2"})


class TestErrors(FakeCase):
    def err(self, provider, text, model=None, stream=False):
        model = model or {"openai": "gpt-5", "deepseek": "deepseek-chat", "openrouter": "openai/gpt-5",
                          "anthropic": "claude-sonnet-5"}[provider]
        with self.assertRaises(cloud.CloudError) as cm:
            r = cloud.call(provider, KEY, model, body(text), stream=stream, base_url=self.url(provider))
            if stream:
                list(r.events())
            else:
                r.json()
        return cm.exception

    def test_classification_table(self):
        cases = [("openai", "FAIL_429", "rate_limit", 429), ("openai", "FAIL_QUOTA", "quota", 429),
                 ("deepseek", "FAIL_402", "quota", 402), ("openrouter", "FAIL_402", "quota", 402),
                 ("openai", "FAIL_401", "auth", 401), ("openai", "FAIL_403", "auth", 403),
                 ("openai", "FAIL_500", "server", 500), ("openai", "FAIL_400", "bad_request", 400),
                 ("anthropic", "FAIL_529", "server", 529), ("anthropic", "FAIL_402", "quota", 402),
                 ("anthropic", "FAIL_CREDIT", "quota", 400), ("anthropic", "FAIL_429", "rate_limit", 429),
                 ("anthropic", "FAIL_401", "auth", 401), ("anthropic", "FAIL_400", "bad_request", 400)]
        for provider, kw, kind, status in cases:
            for stream in (False, True):
                with self.subTest(provider=provider, kw=kw, stream=stream):
                    e = self.err(provider, kw, stream=stream)
                    self.assertEqual(e.kind, kind)
                    self.assertEqual(e.status, status)
                    self.assertFalse(e.mid_stream)

    def test_retry_after_seconds_and_date(self):
        self.assertEqual(self.err("openai", "FAIL_429").retry_after, 7.0)
        ra = self.err("anthropic", "FAIL_429_DATE").retry_after
        self.assertTrue(25 <= ra <= 31, ra)
        self.assertIsNone(self.err("openai", "FAIL_500").retry_after)

    def test_parse_retry_after(self):
        self.assertEqual(cloud.parse_retry_after("12"), 12.0)
        self.assertEqual(cloud.parse_retry_after("1.5"), 1.5)
        now = time.time()
        self.assertAlmostEqual(cloud.parse_retry_after(email.utils.formatdate(now + 60, usegmt=True), now=now),
                               60, delta=1.5)
        self.assertEqual(cloud.parse_retry_after(email.utils.formatdate(now - 60, usegmt=True), now=now), 0.0)
        self.assertIsNone(cloud.parse_retry_after("soon"))
        self.assertIsNone(cloud.parse_retry_after(None))

    def test_script_overrides_keyword(self):
        self.fake.script.append(503)
        e = self.err("openai", "hello")
        self.assertEqual((e.kind, e.status), ("server", 503))

    def test_error_event_before_first_token_raises_from_call(self):
        for provider in ("anthropic", "openrouter"):
            with self.subTest(provider=provider):
                with self.assertRaises(cloud.CloudError) as cm:
                    cloud.call(provider, KEY, "claude-sonnet-5" if provider == "anthropic" else "x/y",
                               body("STREAM_ERROR_FIRST"), stream=True, base_url=self.url(provider))
                self.assertEqual(cm.exception.kind, "server")
                self.assertFalse(cm.exception.mid_stream)

    def test_error_after_opening_events_still_raises_from_call(self):
        for provider, kind in (("anthropic", "rate_limit"), ("openrouter", "server")):
            with self.subTest(provider=provider):
                with self.assertRaises(cloud.CloudError) as cm:
                    cloud.call(provider, KEY, "claude-sonnet-5" if provider == "anthropic" else "x/y",
                               body("ERROR_AFTER_START"), stream=True, base_url=self.url(provider))
                self.assertEqual(cm.exception.kind, kind)
                self.assertFalse(cm.exception.mid_stream)

    def test_mid_stream_error(self):
        for provider in ("anthropic", "openai"):
            with self.subTest(provider=provider):
                r = cloud.call(provider, KEY, "claude-sonnet-5" if provider == "anthropic" else "gpt-5",
                               body("MIDSTREAM_ERROR"), stream=True, base_url=self.url(provider))
                got = []
                with self.assertRaises(cloud.CloudError) as cm:
                    for c in r.events():
                        got.append(c)
                self.assertTrue(cm.exception.mid_stream)
                self.assertTrue(got)

    def test_network_error(self):
        dead = FakeProvider()
        url = dead.url
        dead.server.server_close()
        with self.assertRaises(cloud.CloudError) as cm:
            cloud.call("openai", KEY, "gpt-5", body("x"), stream=False, base_url=url + "/v1", timeout=3)
        self.assertEqual(cm.exception.kind, "network")

    def test_plain_http_only_for_localhost(self):
        with self.assertRaises(cloud.CloudError) as cm:
            cloud.call("openai", KEY, "gpt-5", body("x"), stream=False, base_url="http://example.com/v1")
        self.assertEqual(cm.exception.kind, "bad_request")
        with self.assertRaises(cloud.CloudError):
            cloud.check_balance("deepseek", KEY, base_url="http://192.0.2.10:8333")
        self.assertEqual(self.fake.requests, [])

    def test_untranslatable_request_is_bad_request(self):
        b = {"messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {}}]}]}
        with self.assertRaises(cloud.CloudError) as cm:
            cloud.call("anthropic", KEY, "claude-sonnet-5", b, stream=False, base_url=self.url("anthropic"))
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertEqual(self.fake.requests, [])

    def test_missing_key(self):
        with self.assertRaises(cloud.CloudError) as cm:
            cloud.call("openai", "", "gpt-5", body("x"), stream=False, base_url=self.url("openai"))
        self.assertEqual(cm.exception.kind, "auth")


class TestAnthropicViaCall(FakeCase):
    def test_stream_translated_with_usage(self):
        tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
        r = cloud.call("anthropic", KEY, "claude-opus-5-5", body("THINK TOOL", tools=tools, temperature=0.2),
                       stream=True, base_url=self.url("anthropic"), model_name="claude-opus-5.5")
        chunks = list(r.events())
        self.assertTrue(all(c["model"] == "claude-opus-5.5" for c in chunks))
        delta = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
        self.assertEqual("".join(d.get("content") or "" for d in delta), "Hello from claude-opus-5-5")
        self.assertEqual("".join(d.get("reasoning_content") or "" for d in delta), "Let me think.")
        args = "".join(tc["function"].get("arguments") or "" for d in delta for tc in d.get("tool_calls") or [])
        self.assertEqual(args, '{"city": "Oslo"}')
        self.assertEqual([c["choices"][0]["finish_reason"] for c in chunks if c["choices"] and
                          c["choices"][0]["finish_reason"]], ["tool_calls"])
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertEqual(r.usage, {"prompt_tokens": 150, "completion_tokens": 15, "cached_tokens": 100,
                                   "cache_write_tokens": 30, "reasoning_tokens": None, "cost_usd": None})
        req = self.fake.last()
        self.assert_clean(req, "anthropic")
        self.assertTrue(req["path"].endswith("/v1/messages"))
        self.assertNotIn("temperature", req["body"])

    def test_non_stream(self):
        r = cloud.call("anthropic", KEY, "claude-haiku-4-5", body("hello"), stream=False,
                       base_url=self.url("anthropic"))
        j = r.json()
        self.assertEqual(j["choices"][0]["message"]["content"], "Hello from claude-haiku-4-5")
        self.assertEqual(r.usage["prompt_tokens"], 150)
        self.assert_clean(self.fake.last(), "anthropic")

    def test_multi_turn_tool_loop_round_trip(self):
        """Reply -> OpenAI message -> next request: the fake accepts the rebuilt history (ids, order, thinking)."""
        tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
        first = body("THINK TOOL weather?", tools=tools)
        msg = cloud.call("anthropic", KEY, "claude-opus-5-5", first, stream=False,
                         base_url=self.url("anthropic")).json()["choices"][0]["message"]
        second = dict(first, messages=first["messages"] + [msg, {"role": "tool", "tool_call_id": "toolu_01",
                                                                 "content": "sunny"}])
        cloud.call("anthropic", KEY, "claude-opus-5-5", second, stream=False, base_url=self.url("anthropic")).json()
        sent = self.fake.last()["body"]["messages"]
        self.assertEqual([b["type"] for b in sent[1]["content"]],
                         ["thinking", "redacted_thinking", "text", "tool_use"])
        self.assertEqual(sent[1]["content"][0]["signature"], "SIG-abc123")
        self.assertEqual(sent[2]["content"][0]["type"], "tool_result")


class TestBalance(FakeCase):
    def test_deepseek(self):
        b = cloud.check_balance("deepseek", KEY, base_url=self.url("deepseek"))
        self.assertEqual((b["balance"], b["currency"], b["available"]), (12.5, "USD", True))
        self.assertEqual(self.fake.last()["headers"]["authorization"], "Bearer " + KEY)

    def test_openrouter(self):
        b = cloud.check_balance("openrouter", KEY, base_url=self.url("openrouter"))
        self.assertEqual(b["balance"], 15.75)

    def test_others_none(self):
        self.assertIsNone(cloud.check_balance("openai", KEY))
        self.assertIsNone(cloud.check_balance("anthropic", KEY))


class TestClassify(unittest.TestCase):
    def test_table(self):
        self.assertEqual(cloud.classify(429, "insufficient_quota", "insufficient_quota", ""), "quota")
        self.assertEqual(cloud.classify(429, "rate_limit_error"), "rate_limit")
        self.assertEqual(cloud.classify(402), "quota")
        self.assertEqual(cloud.classify(529, "overloaded_error"), "server")
        self.assertEqual(cloud.classify(503), "server")
        self.assertEqual(cloud.classify(404, "not_found_error"), "bad_request")
        self.assertEqual(cloud.classify(413, "request_too_large"), "bad_request")
        self.assertEqual(cloud.classify(None, "overloaded_error"), "server")


if __name__ == "__main__":
    unittest.main()
