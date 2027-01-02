"""Cloud models for programs that speak /v1/messages (Anthropic) or /v1/responses (OpenAI): formats.py.

The readers below put a streamed answer together as strictly as the official client libraries do: every piece begins and ends
once, nothing comes for a piece that isn't open, numbers go up by one. End to end it goes through the real proxy, against
stand-ins for an OpenAI and an Anthropic account that note every request."""
import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import formats  # noqa: E402
from privacykit import links  # noqa: E402
from privacykit import outgoing  # noqa: E402
from privacykit import restore  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import Q8  # noqa: E402

GPT, CLAUDE = "gpt-6-luna", "claude-sonnet-5-5"
PEM = "-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----"
WEATHER = {"type": "object", "properties": {"city": {"type": "string"}}}


def events(raw):
    """[(name, data)] of a stream; comments are left out."""
    out = []
    for block in (raw.decode() if isinstance(raw, bytes) else raw).split("\n\n"):
        lines = [x for x in block.split("\n") if x and not x.startswith(":")]
        if lines:
            assert len(lines) == 2 and lines[0].startswith("event: ") and lines[1].startswith("data: "), block
            data = json.loads(lines[1][6:])
            assert data["type"] == lines[0][7:], block
            out.append((data["type"], data))
    return out


def read_messages(raw):
    """The message a stream of Anthropic's format makes."""
    evs = events(raw)
    assert evs[0][0] == "message_start" and evs[-1][0] == "message_stop" and evs[-2][0] == "message_delta", [n for n, _ in evs]
    msg, open_at = evs[0][1]["message"], None
    for name, d in evs[1:-2]:
        if name == "content_block_start":
            assert open_at is None and d["index"] == len(msg["content"]), d
            open_at = d["index"]
            msg["content"].append(dict(d["content_block"], **({"input": ""} if d["content_block"]["type"] == "tool_use" else {})))
            continue
        assert d["index"] == open_at, (open_at, d)
        block = msg["content"][open_at]
        if name == "content_block_stop":
            open_at = None
            if block["type"] == "tool_use":
                block["input"] = json.loads(block["input"] or "{}")
            continue
        assert name == "content_block_delta", name
        field, of = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking"), "signature_delta": ("signature", "thinking"),
                     "input_json_delta": ("partial_json", "tool_use")}[d["delta"]["type"]]
        assert block["type"] == of, d
        block["input" if of == "tool_use" else field] += d["delta"][field]
    assert open_at is None
    msg.update(evs[-2][1]["delta"], usage=evs[-2][1]["usage"])
    return msg


def read_response(raw):
    """The response a stream of the Responses format makes, and checks that its last event says the same."""
    evs = events(raw)
    assert [d["sequence_number"] for _, d in evs] == list(range(len(evs))), evs
    assert [n for n, _ in evs[:2]] == ["response.created", "response.in_progress"]
    items, text, open_item = [], "", None
    for name, d in evs[2:-1]:
        if name == "response.output_item.added":
            assert open_item is None and d["output_index"] == len(items), d
            open_item, text = d["item"], ""
            continue
        assert d["output_index"] == len(items) and d.get("item_id", open_item["id"]) == open_item["id"], d
        if name == "response.output_item.done":
            item = d["item"]
            assert (item["id"], item["type"]) == (open_item["id"], open_item["type"])
            whole = {"message": lambda: item["content"][0]["text"], "reasoning": lambda: "".join(s["text"] for s in item["summary"]),
                     "custom_tool_call": lambda: item["input"], "function_call": lambda: item["arguments"]}[item["type"]]()
            assert text == whole or (item["type"], text, whole) == ("function_call", "", "{}"), (text, item)
            items.append(item)
            open_item = None
        elif name.endswith(".delta"):
            text += d["delta"]
    assert open_item is None
    assert evs[-1][0] in ("response.completed", "response.incomplete"), evs[-1]
    assert evs[-1][1]["response"]["output"] == items
    return evs[-1][1]["response"]


READ = {formats.MESSAGES: read_messages, formats.RESPONSES: read_response}


class TestRequests(unittest.TestCase):
    """A request in another format, as a chat request."""

    def test_a_conversation_with_tools_in_anthropics_format(self):
        got = formats.to_chat("/v1/messages", {
            "model": CLAUDE, "max_tokens": 50, "stop_sequences": ["END"], "metadata": {"user_id": "u-1"}, "stream": True,
            "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=9; cch=1;"}, {"type": "text", "text": "Be kind.", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": "Weather?"},
                         {"role": "assistant", "content": [{"type": "thinking", "thinking": "Hm.", "signature": "of somebody else"}, {"type": "text", "text": "I look."},
                                                           {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Oslo"}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": [{"type": "text", "text": "no net"}]},
                                                      {"type": "text", "text": "Try again."}]}],
            "tools": [{"name": "get_weather", "description": "d", "input_schema": WEATHER}, {"type": "web_search_20250305", "name": "web_search"}],
            "tool_choice": {"type": "any", "disable_parallel_tool_use": True}, "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}})
        self.assertEqual(got, {
            "model": CLAUDE, "max_tokens": 50, "stop": ["END"], "stream": True, "reasoning_effort": "high", "tool_choice": "required", "parallel_tool_calls": False,
            "messages": [{"role": "system", "content": "Be kind."}, {"role": "user", "content": "Weather?"},
                         {"role": "assistant", "content": "I look.", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Oslo"}'}}]},
                         {"role": "tool", "tool_call_id": "t1", "content": "no net", "is_error": True}, {"role": "user", "content": "Try again."}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "description": "d", "parameters": WEATHER}}]})

    def test_a_conversation_with_tools_in_the_responses_format(self):
        got = formats.to_chat("/v1/responses", {
            "model": GPT, "instructions": "Be kind.", "max_output_tokens": 50, "store": True, "user": "u-1", "reasoning": {"effort": "low", "summary": "auto"},
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Weather?"}]}, {"type": "reasoning", "summary": [], "encrypted_content": "of somebody else"},
                      {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "I look."}]},
                      {"type": "function_call", "call_id": "c1", "name": "get_weather", "arguments": '{"city": "Oslo"}'},
                      {"type": "function_call", "call_id": "c2", "name": "get_weather", "arguments": '{"city": "Rome"}'},
                      {"type": "function_call_output", "call_id": "c1", "output": "rain"}, {"type": "function_call_output", "call_id": "c2", "output": "sun"}],
            "tools": [{"type": "function", "name": "get_weather", "parameters": WEATHER, "strict": True}, {"type": "web_search"}],
            "tool_choice": {"type": "function", "name": "get_weather"}, "text": {"format": {"type": "json_schema", "name": "n", "schema": WEATHER}, "verbosity": "low"}})
        calls = [{"id": c, "type": "function", "function": {"name": "get_weather", "arguments": json.dumps({"city": city})}} for c, city in (("c1", "Oslo"), ("c2", "Rome"))]
        self.assertEqual(got, {
            "model": GPT, "max_tokens": 50, "reasoning_effort": "low", "verbosity": "low", "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
            "response_format": {"type": "json_schema", "json_schema": {"name": "n", "schema": WEATHER}},
            "messages": [{"role": "system", "content": "Be kind."}, {"role": "user", "content": "Weather?"}, {"role": "assistant", "content": "I look.", "tool_calls": calls},
                         {"role": "tool", "tool_call_id": "c1", "content": "rain"}, {"role": "tool", "tool_call_id": "c2", "content": "sun"}],
            "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": WEATHER, "strict": True}}]})

    def test_what_nobody_knows_makes_the_request_stay_local(self):
        for path, body in (("/v1/messages", {"messages": [{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "new_kind", "x": "secret"}]}]}),
                           ("/v1/messages", {"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": [{"type": "server_tool_use", "input": {}}]}]}),
                           ("/v1/messages", {"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "file", "file_id": "f"}}]}]}),
                           ("/v1/messages", {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [{"type": "new_kind"}]}]}]}),
                           ("/v1/responses", {"input": [{"type": "computer_call", "action": {}}]}),
                           ("/v1/responses", {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "f"}]}]}),
                           ("/v1/responses", {"input": [{"role": "user", "content": [{"type": "input_audio", "x": 1}]}]})):
            with self.subTest(json.dumps(body)[:90]), self.assertRaises(outgoing.Unknown):
                outgoing.build(formats.to_chat(path, body))

    def test_broken_requests_are_refused_in_words(self):
        for path, body in (("/v1/messages", {}), ("/v1/messages", {"messages": [{"role": "user", "content": [5]}]}), ("/v1/messages", {"messages": [{"role": "user", "content": 5}]}),
                           ("/v1/messages", {"system": 5, "messages": []}), ("/v1/messages", {"messages": [{"role": "assistant", "content": [{"type": "text", "text": 5}]}]}),
                           ("/v1/messages", {"messages": [], "tools": 5}), ("/v1/responses", {}), ("/v1/responses", {"input": 5}), ("/v1/responses", {"input": ["x"]}),
                           ("/v1/responses", {"input": [{"role": "user", "content": [5]}]}), ("/v1/responses", {"input": [{"type": "item_reference", "id": "x"}]}),
                           ("/v1/responses", {"input": "x", "previous_response_id": "resp_1"}), ("/v1/responses", {"input": "x", "background": True})):
            with self.subTest(json.dumps(body)), self.assertRaises(formats.Refused):
                formats.to_chat(path, body)

    def test_a_seal_is_only_opened_if_it_is_whole(self):
        good = formats._pack("thinking_blocks", [{"type": "thinking", "thinking": "é", "signature": "S"}])
        self.assertEqual(formats._unpack(good), ("thinking_blocks", [{"type": "thinking", "thinking": "é", "signature": "S"}]))
        for bad in (None, 5, "", "abc", good[:-3], good + "é", formats._pack("messages", [{}]), formats._pack("thinking_blocks", ["x"]), formats._MARK, formats._MARK + "NQ=="):
            self.assertIsNone(formats._unpack(bad), bad)


def chunk(finish=None, **delta):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def tool(n, name=None, args=""):
    return {"index": n, **({"id": f"c{n}"} if name else {}), "function": dict({"arguments": args}, **({"name": name} if name else {}))}


class TestStreams(unittest.TestCase):
    """The pieces of a streamed answer, however it was cut and whatever restore.py held back."""
    REAL = {"__SECRET_1__": 'Sun"flower-77', "person_1": "Maria Virtanen"}

    def answer(self, rnd):
        """The chunks of an answer with thinking, text and two calls, cut at random places."""
        def cut(text):
            while text:
                n = rnd.randint(1, 9)
                yield text[:n]
                text = text[n:]
        block = {"type": "thinking", "thinking": "I greet person_1", "signature": "SIG", "position": 0}
        out = [chunk(role="assistant", content="")] + [chunk(reasoning_content=t) for t in cut("I greet person_1")] + [chunk(thinking_blocks=[block])]
        out += [chunk(content=t) for t in cut("Hello person_1, take __SECRET_1__")]
        for n, args in enumerate(('{"who": "person_1"}', '{"key": "__SECRET_1__"}')):
            out += [chunk(tool_calls=[tool(n, "do" + str(n))])] + [chunk(tool_calls=[tool(n, args=t)]) for t in cut(args)]
        return out + [chunk("tool_calls"), {"choices": [], "usage": {}}], block

    def send(self, path, chunks, body=None):
        # With the guard for web addresses, as in real use: it holds a call's arguments back until the next call begins.
        guard = links.Links({}, self.REAL, lambda t: restore.restore_text(t, self.REAL))
        r, reply = restore.SSERestorer(restore._Table(self.REAL, guard)), formats.reply_for(path, body or {}, "m")
        raw = b"".join(reply.chunk(out) for ev in chunks for out in r.event(ev))
        raw += b"".join(reply.chunk(out) for out in r.finish())
        return READ[path](raw + reply.end({"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 4, "cache_write_tokens": 1}))

    def test_every_way_to_cut_it_gives_the_same_answer(self):
        for seed in range(150):
            chunks, block = self.answer(random.Random(seed))
            with self.subTest(seed=seed):
                m = self.send("/v1/messages", chunks)
                self.assertEqual([b["type"] for b in m["content"]], ["thinking", "text", "tool_use", "tool_use"])
                self.assertEqual(m["content"][0]["thinking"], "I greet Maria Virtanen")
                self.assertEqual(formats._unpack(m["content"][0]["signature"]), ("thinking_blocks", [block]))
                self.assertEqual(m["content"][1]["text"], 'Hello Maria Virtanen, take Sun"flower-77')
                self.assertEqual([(b["id"], b["name"], b["input"]) for b in m["content"][2:]],
                                 [("c0", "do0", {"who": "Maria Virtanen"}), ("c1", "do1", {"key": 'Sun"flower-77'})])
                self.assertEqual((m["stop_reason"], m["usage"]), ("tool_use", {"input_tokens": 5, "cache_creation_input_tokens": 1, "cache_read_input_tokens": 4, "output_tokens": 5}))
                r = self.send("/v1/responses", chunks)
                self.assertEqual([i["type"] for i in r["output"]], ["reasoning", "message", "function_call", "function_call"])
                self.assertEqual(r["output"][0]["summary"][0]["text"], "I greet Maria Virtanen")
                self.assertEqual(formats._unpack(r["output"][0]["encrypted_content"]), ("thinking_blocks", [block]))
                self.assertEqual(r["output"][1]["content"][0]["text"], 'Hello Maria Virtanen, take Sun"flower-77')
                self.assertEqual([json.loads(i["arguments"]) for i in r["output"][2:]], [{"who": "Maria Virtanen"}, {"key": 'Sun"flower-77'}])
                self.assertEqual((r["status"], r["usage"]["total_tokens"]), ("completed", 15))

    def test_hidden_thinking_and_several_blocks(self):
        one, two = ({"type": "thinking", "thinking": t, "signature": t, "position": n} for n, t in ((0, "one"), (2, "two")))
        hidden = {"type": "redacted_thinking", "data": "D", "position": 1}
        chunks = [chunk(reasoning_content="one"), chunk(thinking_blocks=[one]), chunk(thinking_blocks=[hidden]), chunk(reasoning_content="two"), chunk(thinking_blocks=[two]),
                  chunk(content="ok"), chunk("stop")]
        for path, field in (("/v1/messages", "content"), ("/v1/responses", "output")):
            got = self.send(path, chunks)[field]
            seals = [b.get("signature") or b.get("data") or b.get("encrypted_content") for b in got[:-1]]
            self.assertEqual([formats._unpack(s)[1][0] for s in seals], [one, hidden, two], path)
            back = formats.to_chat(path, {"messages": [{"role": "assistant", "content": got}], "input": got})
            self.assertEqual((back["messages"][0]["thinking_blocks"], back["messages"][0]["content"]), ([one, hidden, two], "ok"))

    def test_calls_without_arguments_and_answers_without_anything(self):
        m = self.send("/v1/messages", [chunk(tool_calls=[tool(0, "a")]), chunk(tool_calls=[tool(1, "b")]), chunk("tool_calls")])
        self.assertEqual([(b["name"], b["input"]) for b in m["content"]], [("a", {}), ("b", {})])
        r = self.send("/v1/responses", [chunk(tool_calls=[tool(0, "a")]), chunk("tool_calls")])
        self.assertEqual([(i["name"], i["arguments"]) for i in r["output"]], [("a", "{}")])
        self.assertEqual(self.send("/v1/messages", [])["content"], [])
        r = self.send("/v1/responses", [chunk(content="cut o"), chunk("length")])
        self.assertEqual((r["status"], r["incomplete_details"]), ("incomplete", {"reason": "max_output_tokens"}))

    def test_a_tool_that_takes_plain_text(self):
        body = {"input": "x", "tools": [{"type": "custom", "name": "apply_patch", "description": "Edits files.", "format": {"type": "grammar", "syntax": "lark", "definition": "start: X"}}]}
        fn = formats.to_chat("/v1/responses", body)["tools"][0]["function"]
        self.assertIn("start: X", fn["description"])
        self.assertEqual(fn["parameters"]["required"], ["input"])
        args = json.dumps({"input": "*** Begin\n+a"})
        r = self.send("/v1/responses", [chunk(tool_calls=[tool(0, "apply_patch")]), chunk(tool_calls=[tool(0, args=args[:9])]), chunk(tool_calls=[tool(0, args=args[9:])]), chunk("tool_calls")], body)
        self.assertEqual([(i["type"], i["call_id"], i["input"]) for i in r["output"]], [("custom_tool_call", "c0", "*** Begin\n+a")])
        whole = formats.reply_for("/v1/responses", body, "m").whole({"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "c0", "function": {"name": "apply_patch", "arguments": args}}]}}]})
        self.assertEqual(whole["output"][0]["input"], "*** Begin\n+a")
        back = formats.to_chat("/v1/responses", {"input": whole["output"] + [{"type": "custom_tool_call_output", "call_id": "c0", "output": "done"}]})
        self.assertEqual([m["role"] for m in back["messages"]], ["assistant", "tool"])
        self.assertEqual(json.loads(back["messages"][0]["tool_calls"][0]["function"]["arguments"]), {"input": "*** Begin\n+a"})


class FormatCase(CloudCase):
    def setUp(self):
        super().setUp()
        r = self.admin("POST", "cloud/accounts", {"provider": "anthropic", "label": "fake-anthropic", "api_key": "sk-fake-provider-key-3", "base_url": self.fake.url})
        self.assertEqual(r[0], 200, r)

    def post(self, path, body, key=None):
        return self.req("POST", path, body, headers={"Authorization": "Bearer " + (key or self.key)})

    def say(self, path, model, text, stream=False, **extra):
        """(the answer as this format's client reads it, headers)"""
        body = {"model": model, "stream": stream, "max_tokens": 200, "messages": [{"role": "user", "content": text}]} if path == formats.MESSAGES else \
            {"model": model, "stream": stream, "input": text}
        st, data, headers = self.post(path, dict(body, **extra))
        self.assertEqual(st, 200, data)
        return READ[path](data) if stream else data, headers

    @staticmethod
    def text_of(answer):
        return "".join(b["text"] for b in answer["content"] if b["type"] == "text") if "content" in answer else \
            "".join(i["content"][0]["text"] for i in answer["output"] if i["type"] == "message")


class TestThroughTheProxy(FormatCase):
    def test_both_formats_with_both_providers(self):
        for path in (formats.MESSAGES, formats.RESPONSES):
            for model in (GPT, CLAUDE):
                for stream in (False, True):
                    with self.subTest(path=path, model=model, stream=stream):
                        a, headers = self.say(path, model, "hello", stream)
                        self.assertEqual(self.text_of(a), "Hello from " + self.fake.last()["body"]["model"])
                        self.assertEqual(headers["X-LocalLLM-Model"], model)
                        u, read = a["usage"], 40 if model == GPT else 150
                        got = u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"] if path == formats.MESSAGES else u["input_tokens"]
                        self.assertEqual((got, u["output_tokens"]), (read, 9 if model == GPT else 15))
                        self.assertEqual(a["stop_reason"] if path == formats.MESSAGES else a["status"], "end_turn" if path == formats.MESSAGES else "completed")

    def test_a_tool_is_called_and_its_result_comes_back_with_the_thinking(self):
        """Two turns. Claude refuses a result whose call it doesn't find, and thinking that was changed."""
        tools = {formats.MESSAGES: [{"name": "get_weather", "input_schema": WEATHER}], formats.RESPONSES: [{"type": "function", "name": "get_weather", "parameters": WEATHER}]}
        for path in (formats.MESSAGES, formats.RESPONSES):
            for stream in (False, True):
                for model in (GPT, CLAUDE):
                    with self.subTest(path=path, stream=stream, model=model):
                        ask = "TOOL THINK weather in Oslo"
                        a, _ = self.say(path, model, ask, stream, tools=tools[path])
                        if path == formats.MESSAGES:
                            call = a["content"][-1]
                            self.assertEqual((call["type"], call["name"], call["input"], a["stop_reason"]), ("tool_use", "get_weather", {"city": "Oslo"}, "tool_use"))
                            turn = {"model": model, "max_tokens": 200, "tools": tools[path], "messages": [
                                {"role": "user", "content": ask}, {"role": "assistant", "content": a["content"]},
                                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "rain"}]}]}
                        else:
                            call = a["output"][-1]
                            self.assertEqual((call["type"], call["name"], json.loads(call["arguments"])), ("function_call", "get_weather", {"city": "Oslo"}))
                            turn = {"model": model, "tools": tools[path], "input": [{"role": "user", "content": ask}] + a["output"] + [
                                {"type": "function_call_output", "call_id": call["call_id"], "output": "rain"}]}
                        st, data, _ = self.post(path, turn)
                        self.assertEqual(st, 200, data)
                        sent = self.fake.last()["body"]["messages"]
                        self.assertIn("rain", json.dumps(sent[-1]))
                        if model == CLAUDE:
                            self.assertEqual(sent[-2]["content"][:2], [{"type": "thinking", "thinking": "Let me think.", "signature": "SIG-abc123"},
                                                                       {"type": "redacted_thinking", "data": "REDACTED-xyz"}])
                            self.assertEqual(sent[-2]["content"][-1]["type"], "tool_use")

    def test_thinking_that_somebody_made_up_never_leaves(self):
        seal = formats._pack("thinking_blocks", [{"type": "thinking", "thinking": "hunter2-in-a-seal", "signature": "SIG"}])
        for path, body in ((formats.MESSAGES, {"max_tokens": 9, "messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "hunter2-in-a-seal", "signature": seal}, {"type": "redacted_thinking", "data": seal}, {"type": "text", "text": "b"}]}, {"role": "user", "content": "c"}]}),
                           (formats.RESPONSES, {"input": [{"role": "user", "content": "a"}, {"type": "reasoning", "summary": [{"type": "summary_text", "text": "hunter2-in-a-seal"}], "encrypted_content": seal},
                                                          {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]})):
            for model in (GPT, CLAUDE):
                before = len(self.fake.requests)
                self.assertEqual(self.post(path, dict(body, model=model))[0], 200)
                self.assertEqual(len(self.fake.requests), before + 1)
                sent = json.dumps(self.fake.last()["body"])
                self.assertNotIn("hunter2", sent)
                self.assertNotIn(seal[:40], sent)

    def test_errors_look_like_this_formats_errors(self):
        for path, kind in ((formats.MESSAGES, "error"), (formats.RESPONSES, None)):
            body = {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "input": "hi", "max_tokens": 5}
            st, data, _ = self.post(path, body, self.key_no_cloud)
            self.assertEqual((st, data["error"]["code"], data.get("type")), (403, "cloud_not_allowed", kind))
            st, data, _ = self.post(path, dict(body, max_tokens=-1, max_output_tokens=-1))
            self.assertEqual((st, data["error"]["code"]), (400, "invalid_request"), data)
        st, data, _ = self.post(formats.RESPONSES, {"model": GPT, "input": "hi", "previous_response_id": "resp_1"})
        self.assertEqual((st, data["error"]["code"]), (400, "invalid_request"))
        self.assertIn("previous_response_id", data["error"]["message"])
        self.assertEqual(self.fake.requests, [])

    def test_an_answer_that_breaks_off(self):
        for model in (GPT, CLAUDE):
            st, raw, _ = self.post(formats.MESSAGES, {"model": model, "stream": True, "max_tokens": 9, "messages": [{"role": "user", "content": "MIDSTREAM_ERROR"}]})
            evs = events(raw)
            self.assertEqual((evs[0][0], evs[-1][0], evs[-1][1]["error"]["type"]), ("message_start", "error", "api_error"))
            st, raw, _ = self.post(formats.RESPONSES, {"model": model, "stream": True, "input": "MIDSTREAM_ERROR"})
            evs = events(raw)
            self.assertEqual((evs[0][0], evs[-1][0], evs[-1][1]["response"]["status"]), ("response.created", "response.failed", "failed"))
            self.assertIn("stopped mid-reply", evs[-1][1]["response"]["error"]["message"])
            self.assertNotIn(b"[DONE]", raw)

    def test_the_count_in_the_books_is_the_same_as_for_chat(self):
        def spent():
            return self.admin("GET", "cloud/budgets")[1]["spend"]["day"]
        costs = []
        for go in (lambda: self.ask("hello"), lambda: self.say(formats.MESSAGES, GPT, "hello", max_tokens=None), lambda: self.say(formats.RESPONSES, GPT, "hello", True)):
            before = spent()
            go()
            after = spent()
            costs.append(json.dumps({k: round(after[k] - before[k], 9) for k in after if isinstance(after[k], (int, float))}))
        self.assertEqual(costs[0], costs[1])
        self.assertEqual(costs[0], costs[2])
        self.assertNotEqual(json.loads(costs[0]), {})


class TestPrivacyInEveryField(FormatCase):
    """The same made-up values in every place of a request where a program can put a text."""
    IP, WIFI = "192.168.1.20", "Sunflower-77-xyz"
    TEXT = f"the router is at {IP} and the wifi password: {WIFI} for all of the guests"

    def bodies(self):
        t = self.TEXT
        schema = {"type": "object", "description": t, "properties": {"a": {"type": "string", "default": t, "enum": [t]}}}
        yield formats.MESSAGES, {
            "max_tokens": 200, "system": [{"type": "text", "text": t}], "stop_sequences": [self.WIFI], "metadata": {"user_id": t}, "unknown_field": t,
            "messages": [{"role": "user", "content": [{"type": "text", "text": t}, {"type": "document", "title": t, "context": t, "source": {"type": "text", "media_type": "text/plain", "data": t}}]},
                         {"role": "assistant", "content": [{"type": "thinking", "thinking": t, "signature": ""}, {"type": "text", "text": t}, {"type": "tool_use", "id": self.WIFI, "name": "f", "input": {"a": t}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": self.WIFI, "content": [{"type": "text", "text": t}]}, {"type": "text", "text": "ECHO " + t}]}],
            "tools": [{"name": "f", "description": t, "input_schema": schema}], "output_config": {"format": {"type": "json_schema", "schema": schema}}}
        yield formats.RESPONSES, {
            "instructions": t, "metadata": {"a": t}, "user": t, "unknown_field": t, "prompt_cache_key": t,
            "input": [{"role": "developer", "content": t}, {"role": "user", "content": [{"type": "input_text", "text": t}]}, {"type": "reasoning", "summary": [{"type": "summary_text", "text": t}]},
                      {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": t}, {"type": "refusal", "refusal": t}]},
                      {"type": "function_call", "call_id": self.WIFI, "name": "f", "arguments": json.dumps({"a": t})}, {"type": "function_call_output", "call_id": self.WIFI, "output": t},
                      {"type": "custom_tool_call", "call_id": t, "name": "g", "input": t}, {"type": "custom_tool_call_output", "call_id": t, "output": [{"type": "input_text", "text": t}]},
                      {"role": "user", "content": "ECHO " + t}],
            "tools": [{"type": "function", "name": "f", "description": t, "parameters": schema}, {"type": "custom", "name": "g", "description": t, "format": {"type": "grammar", "definition": t}}],
            "text": {"format": {"type": "json_schema", "name": "n", "description": t, "schema": schema}}}

    def test_nothing_private_leaves_from_any_field(self):
        for path, body in self.bodies():
            for model in (GPT, CLAUDE):
                for stream in (False, True):
                    with self.subTest(path=path, model=model, stream=stream):
                        before = len(self.fake.requests)
                        st, data, headers = self.post(path, dict(body, model=model, stream=stream))
                        self.assertEqual(st, 200, data)
                        self.assertEqual(len(self.fake.requests), before + 1, headers)
                        self.assertTrue(headers["X-LocalLLM-Privacy"].startswith("anonymised"), headers)
                        sent = json.dumps(self.fake.last()["body"]) + json.dumps(self.fake.last()["headers"])
                        for value in (self.IP, self.WIFI):
                            self.assertNotIn(value, sent)
                        self.assertIn("the router is at", sent)
                        if model == GPT:                          # it repeats what it got: with the real values again
                            text = self.text_of(READ[path](data) if stream else data)
                            self.assertIn(self.IP, text)
                            self.assertIn(self.WIFI, text)

    def test_a_private_key_in_any_place_keeps_it_local(self):
        """The local machine gets the request as the client sent it, at the same address."""
        for path, body in ((formats.MESSAGES, {"system": PEM, "messages": [{"role": "user", "content": "hi"}]}),
                           (formats.MESSAGES, {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": PEM}]}]}),
                           (formats.MESSAGES, {"messages": [{"role": "user", "content": [{"type": "new_kind", "text": "x"}]}]}),
                           (formats.RESPONSES, {"instructions": PEM, "input": "hi"}), (formats.RESPONSES, {"input": [{"type": "custom_tool_call_output", "call_id": "c", "output": PEM}]})):
            with self.subTest(json.dumps(body)[:80]):
                st, data, headers = self.post(path, dict(body, model=GPT))
                self.assertEqual(st, 200, data)
                self.assertIn("kept local", headers.get("X-LocalLLM-Note", ""))
                seen = [s for m in ("m1", "m5") for s in self._req(self.ports[m], "GET", "/_hits")[1]["seen"]]
                self.assertIn(sorted(dict(body, model=1)), [s["keys"] for s in seen])
        self.assertEqual(self.fake.requests, [])

    def test_trial_mode_sees_these_formats_too(self):
        self.assertEqual(self.admin("POST", "cloud/trial", {"on": True, "local": True})[0], 200)
        self.say_local(formats.MESSAGES, {"model": GPT, "messages": [{"role": "user", "content": self.TEXT}]})
        self.shown(1)
        self.say_local(formats.RESPONSES, {"model": Q8, "input": self.TEXT})
        d = self.shown(2)
        self.assertEqual([(e["source"], e["verdict"]) for e in d["entries"]], [("local", "anonymised"), ("cloud", "anonymised")])
        self.assertEqual(self.fake.requests, [])

    def say_local(self, path, body):
        st, data, _ = self.post(path, body)
        self.assertEqual(st, 200, data)

    def shown(self, n):
        self.wait_for(lambda: self.admin("GET", "cloud/trial")[1]["summary"]["checked"] >= n, msg="the trial's check")
        return self.admin("GET", "cloud/trial")[1]


if __name__ == "__main__":
    unittest.main()
