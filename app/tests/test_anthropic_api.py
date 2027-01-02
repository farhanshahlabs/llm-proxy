"""Tests for anthropic_api.py: OpenAI chat <-> Anthropic Messages translation (pure functions, no network).

Run from app/:  python3 -m unittest tests.test_anthropic_api -v"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

import anthropic_api as A  # noqa: E402

PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "Weather",
                                           "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]


def req(messages, model="claude-sonnet-5", stream=False, **extra):
    return A.to_messages_request(dict({"messages": messages}, **extra), model, stream=stream)


def breakpoints(r):
    n = 0

    def walk(o):
        nonlocal n
        if isinstance(o, dict):
            if "cache_control" in o:
                n += 1
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(r)
    return n


class TestRequest(unittest.TestCase):
    def test_system_prompts(self):
        r = req([{"role": "system", "content": "A"},
                 {"role": "developer", "content": [{"type": "text", "text": "B"}]},
                 {"role": "user", "content": "hi"},
                 {"role": "assistant", "content": "hello"},
                 {"role": "system", "content": "C"},
                 {"role": "user", "content": "again"}])
        self.assertEqual([b["text"] for b in r["system"]], ["A", "B"])
        self.assertEqual(r["system"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", r["system"][0])
        self.assertEqual([m["role"] for m in r["messages"]], ["user", "assistant", "user"])
        self.assertEqual([b["text"] for b in r["messages"][2]["content"]], ["System note: C", "again"])

    def test_images_and_pdf(self):
        r = req([{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": PNG}},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}},
            {"type": "file", "file": {"file_data": "data:application/pdf;base64,JVBERi0xLjQK"}}]}])
        c = r["messages"][0]["content"]
        self.assertEqual(c[1]["source"]["type"], "base64")
        self.assertEqual(c[1]["source"]["media_type"], "image/png")
        self.assertEqual(c[1]["source"]["data"], PNG.split(",", 1)[1])
        self.assertEqual(c[2]["source"], {"type": "url", "url": "https://example.com/a.jpg"})
        self.assertEqual(c[3]["type"], "document")
        with self.assertRaises(ValueError):
            req([{"role": "user", "content": [{"type": "image_url",
                                                "image_url": {"url": "data:image/bmp;base64,Qk0="}}]}])
        with self.assertRaises(ValueError):
            req([{"role": "user", "content": [{"type": "input_audio", "input_audio": {}}]}])

    def test_tool_calls_and_merged_results(self):
        r = req([{"role": "user", "content": "weather in Oslo and Bergen?"},
                 {"role": "assistant", "content": "Checking.", "tool_calls": [
                     {"id": "call_a", "type": "function", "function": {"name": "get_weather",
                                                                       "arguments": '{"city": "Oslo"}'}},
                     {"id": "call.b", "type": "function", "function": {"name": "get_weather",
                                                                       "arguments": "not json"}}]},
                 {"role": "tool", "tool_call_id": "call_a", "content": "sunny"},
                 {"role": "tool", "tool_call_id": "call.b", "content": [{"type": "text", "text": "rain"}]},
                 {"role": "user", "content": "thanks, and tomorrow?"}], tools=TOOLS)
        a = r["messages"][1]["content"]
        self.assertEqual([b["type"] for b in a], ["text", "tool_use", "tool_use"])
        self.assertEqual(a[1]["input"], {"city": "Oslo"})
        self.assertEqual(a[2]["input"], {"arguments": "not json"})
        self.assertEqual(a[2]["id"], "call_b")
        u = r["messages"][2]
        self.assertEqual(u["role"], "user")
        self.assertEqual([b["type"] for b in u["content"]], ["tool_result", "tool_result", "text"])
        self.assertEqual(u["content"][1]["tool_use_id"], "call_b")
        self.assertEqual(u["content"][0]["content"], "sunny")
        self.assertEqual(u["content"][1]["content"], [{"type": "text", "text": "rain"}])
        self.assertEqual(r["tools"][0], {"name": "get_weather", "description": "Weather",
                                         "input_schema": TOOLS[0]["function"]["parameters"]})
        self.assertEqual(len(r["messages"]), 3)

    def test_tool_choice(self):
        m = [{"role": "user", "content": "x"}]
        self.assertEqual(req(m, tools=TOOLS, tool_choice="required")["tool_choice"], {"type": "any"})
        self.assertEqual(req(m, tools=TOOLS, tool_choice={"type": "function", "function": {"name": "get_weather"}})
                         ["tool_choice"], {"type": "tool", "name": "get_weather"})
        self.assertEqual(req(m, tools=TOOLS, tool_choice="none")["tool_choice"], {"type": "none"})
        self.assertNotIn("tool_choice", req(m, tools=TOOLS))
        self.assertEqual(req(m, tools=TOOLS, parallel_tool_calls=False)["tool_choice"],
                         {"type": "auto", "disable_parallel_tool_use": True})
        # Opus 5.5 / Sonnet 5.5 reject forced tool use: downgraded to auto
        for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-fable-5-2"):
            self.assertEqual(req(m, model=model, tools=TOOLS, tool_choice="required")["tool_choice"],
                             {"type": "auto"})
        self.assertNotIn("tool_choice", req(m, tool_choice="required"))  # no tools, no choice

    def test_prefill(self):
        m = [{"role": "user", "content": "Give JSON"}, {"role": "assistant", "content": "{ "}]
        r = req(m, model="claude-haiku-4-5")
        self.assertEqual(r["messages"][-1], {"role": "assistant", "content": [{"type": "text", "text": "{"}]})
        for model in ("claude-sonnet-4-6", "claude-opus-5-5", "claude-sonnet-5"):
            with self.assertRaises(ValueError):
                req(m, model=model)

    def test_stop_tokens_and_dropped_fields(self):
        m = [{"role": "user", "content": "x"}]
        r = req(m, stop=["END", " ", "\n\n###"], temperature=0.1, top_p=0.9, top_k=5, user="alice",
                metadata={"a": 1}, max_completion_tokens=500, seed=3)
        self.assertEqual(r["stop_sequences"], ["END", "\n\n###"])
        self.assertEqual(r["max_tokens"], 500)
        for k in ("temperature", "top_p", "top_k", "user", "metadata", "seed", "max_completion_tokens"):
            self.assertNotIn(k, r)
        self.assertEqual(req(m, stop="STOP")["stop_sequences"], ["STOP"])
        self.assertEqual(req(m)["max_tokens"], A.DEFAULT_MAX_TOKENS)
        self.assertEqual(req(m, stream=True)["max_tokens"], A.DEFAULT_MAX_TOKENS_STREAM)
        self.assertTrue(req(m, stream=True)["stream"])
        self.assertEqual(req(m, max_tokens=10 ** 6)["max_tokens"], 128000)
        self.assertEqual(req(m, model="claude-haiku-4-5", max_tokens=10 ** 6)["max_tokens"], 64000)

    def test_cache_control_placement(self):
        m = [{"role": "system", "content": "sys"},
             {"role": "user", "content": [{"type": "text", "text": "q1", "cache_control": {"type": "ephemeral"}}]},
             {"role": "assistant", "content": "a1"},
             {"role": "user", "content": "q2"}]
        r = req(m)
        self.assertEqual(r["cache_control"], {"type": "ephemeral"})
        self.assertEqual(r["messages"][1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", r["messages"][0]["content"][0])   # client marker dropped
        self.assertNotIn("cache_control", r["messages"][2]["content"][0])
        self.assertLessEqual(breakpoints(r), 4)
        # tool loop: newest user turn is the tool result; the assistant tool_use before it gets the marker
        r = req([{"role": "user", "content": "q"},
                 {"role": "assistant", "content": None, "tool_calls": [
                     {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": "c1", "content": "ok"}], tools=TOOLS)
        self.assertEqual(r["messages"][1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(breakpoints(r), 2)

    def test_does_not_mutate_input(self):
        b = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "x"}], "tools": TOOLS}
        before = json.dumps(b, sort_keys=True)
        A.to_messages_request(b, "claude-opus-5-5")
        self.assertEqual(json.dumps(b, sort_keys=True), before)

    def test_first_message_must_be_user(self):
        with self.assertRaises(ValueError):
            req([{"role": "assistant", "content": "hi"}, {"role": "user", "content": "x"}])
        with self.assertRaises(ValueError):
            req([{"role": "system", "content": "only system"}])


class TestThinking(unittest.TestCase):
    M = [{"role": "user", "content": "think"}]

    def test_current_models_use_adaptive_and_effort(self):
        r = req(self.M, model="claude-opus-5-5", reasoning_effort="high")
        self.assertEqual(r["thinking"], {"type": "adaptive", "display": "summarized"})
        self.assertEqual(r["output_config"], {"effort": "high"})
        r = req(self.M, model="claude-sonnet-5-5", reasoning={"effort": "minimal"})
        self.assertEqual(r["output_config"]["effort"], "low")
        r = req(self.M, model="claude-opus-4-6", reasoning_effort="xhigh")   # 4.6 has no xhigh
        self.assertIn(r["output_config"]["effort"], ("high", "max"))
        r = req(self.M, model="claude-opus-4-7", chat_template_kwargs={"reasoning_effort": "xhigh"})
        self.assertEqual(r["output_config"]["effort"], "xhigh")

    def test_default_display_summarized_where_thinking_is_on_by_default(self):
        self.assertEqual(req(self.M, model="claude-opus-5-5")["thinking"]["display"], "summarized")
        self.assertNotIn("output_config", req(self.M, model="claude-opus-5-5"))
        self.assertNotIn("thinking", req(self.M, model="claude-opus-4-8"))  # off by default there
        self.assertEqual(req(self.M, model="claude-opus-4-8", enable_thinking=True)["thinking"]["type"], "adaptive")

    def test_turning_thinking_off(self):
        r = req(self.M, model="claude-opus-5-5", reasoning_effort="none")
        self.assertNotIn("thinking", r)                      # disabled is a 400 there
        self.assertEqual(r["output_config"], {"effort": "low"})
        r = req(self.M, model="claude-sonnet-5-6", enable_thinking=False)
        self.assertNotIn("thinking", r)                      # "between_tools" is a 400 there too
        self.assertEqual(r["output_config"], {"effort": "low"})
        self.assertEqual(req(self.M, model="claude-sonnet-5-5", enable_thinking=False)["thinking"],
                         {"type": "between_tools"})
        self.assertEqual(req(self.M, model="claude-sonnet-5", chat_template_kwargs={"enable_thinking": False})
                         ["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", req(self.M, model="claude-opus-4-6", reasoning_effort="off"))

    def test_budget_models(self):
        r = req(self.M, model="claude-haiku-4-5", reasoning_effort="low", max_tokens=20000)
        self.assertEqual(r["thinking"], {"type": "enabled", "budget_tokens": 2048})
        self.assertNotIn("output_config", r)
        r = req(self.M, model="claude-haiku-4-5", reasoning_effort="high")      # clamped below max_tokens
        self.assertEqual(r["thinking"]["budget_tokens"], A.DEFAULT_MAX_TOKENS - 1024)
        self.assertNotIn("thinking", req(self.M, model="claude-haiku-4-5", reasoning_effort="high", max_tokens=1500))
        r = req(self.M, model="claude-haiku-4-5", reasoning={"max_tokens": 3000}, max_tokens=8000)
        self.assertEqual(r["thinking"]["budget_tokens"], 3000)
        r = req(self.M, model="claude-opus-4-5", reasoning_effort="medium", max_tokens=20000)
        self.assertEqual(r["output_config"], {"effort": "medium"})
        # forced tool use with extended thinking is an error: thinking left off
        r = req(self.M, model="claude-haiku-4-5", reasoning_effort="low", tools=TOOLS, tool_choice="required")
        self.assertNotIn("thinking", r)

    def test_budget_model_tool_turn_without_thinking_blocks(self):
        m = [{"role": "user", "content": "q"},
             {"role": "assistant", "content": None, "tool_calls": [
                 {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}]},
             {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
        self.assertNotIn("thinking", req(m, model="claude-haiku-4-5", reasoning_effort="low", tools=TOOLS))
        m[1]["thinking_blocks"] = [{"type": "thinking", "thinking": "t", "signature": "S", "position": 0}]
        r = req(m, model="claude-haiku-4-5", reasoning_effort="low", tools=TOOLS)
        self.assertEqual(r["thinking"]["type"], "enabled")
        self.assertEqual(r["messages"][1]["content"][0], {"type": "thinking", "thinking": "t", "signature": "S"})

    def test_thinking_blocks_rebuilt_in_place(self):
        m = [{"role": "user", "content": "q"},
             {"role": "assistant", "content": None, "reasoning_content": "REAL VALUES (restored)",
              "tool_calls": [
                  {"id": "t1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}},
                  {"id": "t2", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}],
              "thinking_blocks": [{"type": "thinking", "thinking": "a", "signature": "S1", "position": 0},
                                  {"type": "redacted_thinking", "data": "D", "position": 2},
                                  {"type": "thinking", "thinking": "no signature"}]},
             {"role": "tool", "tool_call_id": "t1", "content": "1"},
             {"role": "tool", "tool_call_id": "t2", "content": "2"}]
        c = req(m, model="claude-opus-5-5", tools=TOOLS)["messages"][1]["content"]
        self.assertEqual([b["type"] for b in c], ["thinking", "tool_use", "redacted_thinking", "tool_use"])
        self.assertNotIn("REAL VALUES", json.dumps(c))
        self.assertNotIn("position", json.dumps(c))


class TestModelCaps(unittest.TestCase):
    def test_table(self):
        c = A.model_caps("claude-opus-5-5")
        self.assertEqual((c["thinking"], c["off"], c["forced_tool"], c["prefill"]), ("adaptive", "low_effort",
                                                                                    False, False))
        self.assertTrue(A.model_caps("claude-fable-5")["forced_tool"])
        self.assertFalse(A.model_caps("claude-fable-5-1")["forced_tool"])
        self.assertTrue(A.model_caps("claude-opus-5")["forced_tool"])
        self.assertEqual(A.model_caps("claude-haiku-4-5-20251001")["thinking"], "budget")
        self.assertTrue(A.model_caps("claude-haiku-4-5-20251001")["prefill"])
        self.assertEqual(A.model_caps("claude-sonnet-4-6")["efforts"], ["low", "medium", "high", "max"])
        self.assertEqual(A.model_caps("claude-haiku-5-5")["off"], "disabled_le_high")
        self.assertEqual(A.model_caps("something-else")["thinking"], "budget")


class TestResponse(unittest.TestCase):
    def test_from_messages_response(self):
        r = A.from_messages_response({
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "thinking", "thinking": "hmm", "signature": "S"},
                        {"type": "redacted_thinking", "data": "R"},
                        {"type": "text", "text": "Hi "}, {"type": "text", "text": "there"},
                        {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {"a": "ø"}}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 50, "cache_creation_input_tokens": 5,
                      "output_tokens": 7}}, "claude-opus-5.5")
        ch = r["choices"][0]
        self.assertEqual(r["model"], "claude-opus-5.5")
        self.assertEqual(ch["finish_reason"], "tool_calls")
        msg = ch["message"]
        self.assertEqual(msg["content"], "Hi there")
        self.assertEqual(msg["reasoning_content"], "hmm")
        self.assertEqual(msg["thinking_blocks"], [
            {"type": "thinking", "thinking": "hmm", "signature": "S", "position": 0},
            {"type": "redacted_thinking", "data": "R", "position": 1}])
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]), {"a": "ø"})
        self.assertEqual(r["usage"]["prompt_tokens"], 65)
        self.assertEqual(r["usage"]["prompt_tokens_details"]["cached_tokens"], 50)
        self.assertEqual(r["usage"]["total_tokens"], 72)

    def test_finish_reasons(self):
        for sr, fr in (("end_turn", "stop"), ("stop_sequence", "stop"), ("max_tokens", "length"),
                       ("tool_use", "tool_calls"), ("refusal", "content_filter"), ("pause_turn", "stop")):
            self.assertEqual(A.finish_reason(sr), fr)
        only_tool = A.from_messages_response({"content": [{"type": "tool_use", "id": "t", "name": "f", "input": {}}],
                                              "stop_reason": "tool_use"}, "m")
        self.assertIsNone(only_tool["choices"][0]["message"]["content"])


def sse(events):
    """(type, data) pairs as the cloud module hands them to the translator."""
    return [(e["type"], e) for e in events]


class TestStreamTranslator(unittest.TestCase):
    EVENTS = [
        {"type": "message_start", "message": {"id": "msg_9", "usage": {"input_tokens": 12,
                                                                       "cache_read_input_tokens": 3,
                                                                       "output_tokens": 1}}},
        {"type": "ping"},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "",
                                                                      "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Plan"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "SIG"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_a",
                                                                      "name": "f", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"x\":"}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": " 1}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3, "content_block": {"type": "redacted_thinking", "data": "RD"}},
        {"type": "content_block_stop", "index": 3},
        {"type": "content_block_start", "index": 4, "content_block": {"type": "tool_use", "id": "toolu_b",
                                                                      "name": "g", "input": {}}},
        {"type": "content_block_delta", "index": 4, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": 4},
        {"type": "brand_new_event", "foo": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
        {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 30}},
        {"type": "message_stop"}]

    def run_events(self, events, **kw):
        t = A.StreamTranslator("claude-x", **kw)
        out = []
        for name, data in sse(events):
            out.extend(t.event(name, data))
        return t, out

    def test_full_stream(self):
        t, out = self.run_events(self.EVENTS)
        self.assertTrue(all(c["object"] == "chat.completion.chunk" and c["model"] == "claude-x" for c in out))
        self.assertTrue(all(c["id"] == "chatcmpl-msg_9" for c in out))
        self.assertEqual(out[0]["choices"][0]["delta"], {"role": "assistant", "content": ""})
        deltas = [c["choices"][0]["delta"] for c in out if c["choices"]]
        self.assertEqual("".join(d.get("content") or "" for d in deltas), "Hi")
        self.assertEqual("".join(d.get("reasoning_content") or "" for d in deltas), "Plan")
        calls = [tc for d in deltas for tc in d.get("tool_calls") or []]
        self.assertEqual([(c["index"], c.get("id")) for c in calls if c.get("id")], [(0, "toolu_a"), (1, "toolu_b")])
        self.assertEqual("".join(c["function"].get("arguments") or "" for c in calls if c["index"] == 0), '{"x": 1}')
        self.assertEqual("".join(c["function"].get("arguments") or "" for c in calls if c["index"] == 1), "{}")
        self.assertFalse(any(c["function"].get("arguments") == "" and not c.get("id") for c in calls))
        tb = [b for d in deltas for b in d.get("thinking_blocks") or []]
        self.assertEqual(tb, [{"type": "thinking", "thinking": "Plan", "signature": "SIG", "position": 0},
                              {"type": "redacted_thinking", "data": "RD", "position": 3}])
        self.assertEqual(t.thinking_blocks, tb)
        finishes = [c["choices"][0]["finish_reason"] for c in out if c["choices"] and c["choices"][0]["finish_reason"]]
        self.assertEqual(finishes, ["tool_calls"])
        self.assertEqual(out[-1]["choices"], [])
        self.assertEqual(out[-1]["usage"]["completion_tokens"], 30)       # cumulative: last value wins
        self.assertEqual(out[-1]["usage"]["prompt_tokens"], 15)
        self.assertEqual(t.usage["cached_tokens"], 3)

    def test_no_usage_chunk_when_disabled(self):
        _, out = self.run_events(self.EVENTS, emit_usage=False)
        self.assertTrue(all(c["choices"] for c in out))

    def test_error_event(self):
        t = A.StreamTranslator("m")
        with self.assertRaises(A.UpstreamError) as cm:
            t.event("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
        self.assertEqual(cm.exception.error_type, "overloaded_error")

    def test_stream_round_trip_through_request(self):
        """Accumulate the streamed reply the way an OpenAI client would, plus thinking_blocks, and resend it."""
        _, out = self.run_events(self.EVENTS)
        msg = {"role": "assistant", "content": "", "tool_calls": [], "thinking_blocks": []}
        for c in out:
            for ch in c["choices"]:
                d = ch["delta"]
                msg["content"] += d.get("content") or ""
                msg["thinking_blocks"] += d.get("thinking_blocks") or []
                for tc in d.get("tool_calls") or []:
                    while len(msg["tool_calls"]) <= tc["index"]:
                        msg["tool_calls"].append({"id": None, "type": "function",
                                                  "function": {"name": None, "arguments": ""}})
                    slot = msg["tool_calls"][tc["index"]]
                    slot["id"] = tc.get("id") or slot["id"]
                    slot["function"]["name"] = tc["function"].get("name") or slot["function"]["name"]
                    slot["function"]["arguments"] += tc["function"].get("arguments") or ""
        r = req([{"role": "user", "content": "go"}, msg,
                 {"role": "tool", "tool_call_id": "toolu_a", "content": "1"},
                 {"role": "tool", "tool_call_id": "toolu_b", "content": "2"}],
                model="claude-opus-5-5", tools=TOOLS)
        c = r["messages"][1]["content"]
        self.assertEqual([b["type"] for b in c], ["thinking", "text", "tool_use", "redacted_thinking", "tool_use"])
        self.assertEqual(c[2]["input"], {"x": 1})


if __name__ == "__main__":
    unittest.main()
