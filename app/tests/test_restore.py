"""Tests for restore.py: fixed expectations, boundary rules, JSON escaping, and split invariance (random split points).

Run from app/:  python -m unittest tests.test_restore"""
import copy
import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from privacykit import restore  # noqa: E402
from privacykit import vault  # noqa: E402

MAPPINGS = {
    "__SECRET_1__": 'pa"ss\\w',
    "__SECRET_12__": "twelve-secret",
    "__PERSON_1__": "Sara",
    "person_1": "sara",
    "192.0.2.1": "10.0.0.1",
    "192.0.2.10": "10.0.0.10",
    "2001:db8::1": "fe80::1ff:fe23:4567:890a",
    "2001:db8::1a": "2a00:1450:4001:82b::200e",
    "02:00:00:00:00:01": "aa:bb:cc:11:22:33",
    "user1@example.com": "matti@gmail.com",
    "__URL_CREDENTIALS_1__": "homeuser:S3cret",
}

# Fragments for random texts: placeholders, near misses, prefixes, case changes, JSON-ish punctuation.
FRAGMENTS = list(MAPPINGS) + [
    "__SECRET_", "__SEC", "_", "__", "__SECRET_9__", "__SECRET_1_", "192.0.2.", "192.0.2.100", "192.0.2.1.5",
    "2001:DB8::1", "2001:db8::1:2", "02:00:00:00:00:0", "02:00:00:00:00:01".upper(), "user1@example.com.au",
    "xuser1@example.com", "person_12", "light.person_1_room", "Xperson_1", "person_1", " ", "\n", '"', "\\",
    "\\n", "hello", "é", "日本", ".", ":", "0", "1", "a", "light.", "_room", "{\"x\": \"", "\"}",
]


def random_text(rng, n=None):
    return "".join(rng.choice(FRAGMENTS) for _ in range(n or rng.randint(0, 25)))


def random_splits(rng, text):
    if not text:
        return [text]
    cuts = sorted(rng.sample(range(1, len(text) + 1), min(len(text), rng.randint(1, 8))))
    parts, last = [], 0
    for c in cuts:
        parts.append(text[last:c])
        last = c
    parts.append(text[last:])
    return parts


class FixedExpectationTests(unittest.TestCase):
    def test_basic(self):
        r = restore.restore_text
        self.assertEqual(r("pw __SECRET_1__ ok", MAPPINGS), 'pw pa"ss\\w ok')
        self.assertEqual(r("__SECRET_12__", MAPPINGS), "twelve-secret")
        self.assertEqual(r("ip 192.0.2.1, and 192.0.2.10.", MAPPINGS), "ip 10.0.0.1, and 10.0.0.10.")
        self.assertEqual(r("http://192.0.2.1:8123/x", MAPPINGS), "http://10.0.0.1:8123/x")

    def test_boundaries(self):
        r = restore.restore_text
        self.assertEqual(r("192.0.2.100", MAPPINGS), "192.0.2.100")          # not issued: left alone
        self.assertEqual(r("192.0.2.1.5", MAPPINGS), "192.0.2.1.5")          # part of a longer dotted number
        self.assertEqual(r("person_12 person_1", MAPPINGS), "person_12 sara")
        self.assertEqual(r("light.person_1_room", MAPPINGS), "light.sara_room")
        self.assertEqual(r("Xperson_1", MAPPINGS), "Xperson_1")
        self.assertEqual(r("xuser1@example.com", MAPPINGS), "xuser1@example.com")
        self.assertEqual(r("user1@example.com.au", MAPPINGS), "user1@example.com.au")
        self.assertEqual(r("mail user1@example.com.", MAPPINGS), "mail matti@gmail.com.")
        self.assertEqual(r("2001:db8::1:2", MAPPINGS), "2001:db8::1:2")
        self.assertEqual(r("[2001:db8::1]:8123", MAPPINGS), "[fe80::1ff:fe23:4567:890a]:8123")
        self.assertEqual(r("2001:db8::1a", MAPPINGS), "2a00:1450:4001:82b::200e")

    def test_case_insensitive_mac_and_ipv6(self):
        r = restore.restore_text
        self.assertEqual(r("02:00:00:00:00:01".upper(), MAPPINGS), "aa:bb:cc:11:22:33")
        self.assertEqual(r("2001:DB8::1A", MAPPINGS), "2a00:1450:4001:82b::200e")
        self.assertEqual(r("__secret_1__", MAPPINGS), "__secret_1__")         # generic ones keep their case

    def test_json_escape(self):
        args = '{"content": "password: __SECRET_1__\\nuser: __PERSON_1__"}'
        out = restore.restore_text(args, MAPPINGS, json_escape=True)
        self.assertEqual(json.loads(out)["content"], 'password: pa"ss\\w\nuser: Sara')
        # identifier form right after an escape is still restored
        out = restore.restore_text('{"a": "\\nperson_1"}', MAPPINGS, json_escape=True)
        self.assertEqual(json.loads(out)["a"], "\nsara")

    def test_unknown_placeholders_reported_and_left(self):
        r = restore.StreamRestorer(MAPPINGS)
        out = r.feed("a __SECRET_9") + r.feed("9__ b __PERSON_1__ __NAME_2__") + r.flush()
        self.assertEqual(out, "a __SECRET_99__ b Sara __NAME_2__")
        self.assertEqual(r.unknown_placeholders, {"__SECRET_99__", "__NAME_2__"})
        self.assertEqual(restore.find_unknown("x __PERSON_1__ __PERSON_7__", MAPPINGS), {"__PERSON_7__"})

    def test_holds_back_only_what_it_must(self):
        r = restore.StreamRestorer(MAPPINGS)
        self.assertEqual(r.feed("hello __SEC"), "hello ")
        self.assertEqual(r.feed("RET_1__ and"), 'pa"ss\\w and')
        self.assertEqual(r.feed(" 192.0.2.1"), " ")                  # could still be 192.0.2.10 / .100
        self.assertEqual(r.feed("0!"), "10.0.0.10!")
        self.assertEqual(r.feed(" __abcdefghijklmnopqrstuvwxyz"), " __abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(r.flush(), "")
        self.assertEqual(restore.StreamRestorer({}).feed("__SECRET_1__"), "__SECRET_1__")

    def test_end_to_end_yaml_password_through_tool_arguments(self):
        v = vault.Vault("/nonexistent-not-used", box=None)
        s = v.session("c")
        real = 'pa"ss\\w'
        ph = s.placeholder_for(real, "secret")
        model_args = json.dumps({"path": "secrets.yaml", "content": "wifi_password: " + ph + "\n"})
        sse = restore.SSERestorer(s.mappings())
        rng = random.Random(7)
        events = [{"id": "x", "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": part}}]}}]} for part in random_splits(rng, model_args)]
        args = ""
        for ev in events + [{"id": "x", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]:
            for out in sse.event(ev):
                for tc in out["choices"][0]["delta"].get("tool_calls", []):
                    args += tc["function"]["arguments"]
        self.assertEqual(json.loads(args)["content"], "wifi_password: " + real + "\n")

    def test_restore_obj(self):
        resp = {"id": "r", "choices": [{"index": 0, "message": {
            "role": "assistant", "content": "Set __SECRET_12__ on 192.0.2.1 (__SECRET_7__)",
            "reasoning_content": "user is __PERSON_1__",
            "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "write", "arguments": json.dumps({"text": "__SECRET_1__"})}}]}}]}
        before = copy.deepcopy(resp)
        unknown = set()
        out = restore.restore_obj(resp, MAPPINGS, unknown)
        self.assertEqual(resp, before)
        msg = out["choices"][0]["message"]
        self.assertEqual(msg["content"], "Set twelve-secret on 10.0.0.1 (__SECRET_7__)")
        self.assertEqual(msg["reasoning_content"], "user is Sara")
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"])["text"], 'pa"ss\\w')
        self.assertEqual(unknown, {"__SECRET_7__"})


class SplitInvarianceTests(unittest.TestCase):
    TRIALS = 300

    def check(self, json_escape):
        rng = random.Random(1234 + json_escape)
        for trial in range(self.TRIALS):
            text = random_text(rng)
            expected = restore.restore_text(text, MAPPINGS, json_escape=json_escape)
            for _ in range(3):
                r = restore.StreamRestorer(MAPPINGS, json_escape=json_escape)
                out = "".join(r.feed(p) for p in random_splits(rng, text)) + r.flush()
                self.assertEqual(out, expected, "trial %d: %r" % (trial, text))
                self.assertEqual(r.unknown_placeholders, restore.find_unknown(text, MAPPINGS), repr(text))

    def test_plain_text(self):
        self.check(False)

    def test_json_escaped(self):
        self.check(True)

    def test_char_by_char(self):
        rng = random.Random(99)
        for _ in range(100):
            text = random_text(rng, 30)
            r = restore.StreamRestorer(MAPPINGS)
            out = "".join(r.feed(c) for c in text) + r.flush()
            self.assertEqual(out, restore.restore_text(text, MAPPINGS))

    def test_sse_per_choice_and_field(self):
        """Two choices, each with reasoning, content and two tool calls, chunked at random and interleaved."""
        rng = random.Random(4321)
        for trial in range(250):
            streams = {}
            for choice in (0, 1):
                streams[(choice, "reasoning_content", None)] = random_text(rng)
                streams[(choice, "content", None)] = random_text(rng)
                for tool in (0, 1):
                    streams[(choice, "tool", tool)] = json.dumps({"s": random_text(rng, 8)})
            # per choice the fields come in order (reasoning, content, tool 0, tool 1), choices interleave
            queues = {c: [] for c in (0, 1)}
            for key in sorted(streams, key=lambda k: (k[0], ["reasoning_content", "content", "tool"].index(k[1]),
                                                       k[2] or 0)):
                for part in random_splits(rng, streams[key]):
                    if part:
                        queues[key[0]].append((key, part))
            events = []
            while queues[0] or queues[1]:
                c = rng.choice([c for c in (0, 1) if queues[c]])
                key, part = queues[c].pop(0)
                if key[1] == "tool":
                    delta = {"tool_calls": [{"index": key[2], "function": {"arguments": part}}]}
                else:
                    delta = {key[1]: part}
                events.append({"id": "chatcmpl-1", "created": 5, "model": "m", "object": "chat.completion.chunk",
                               "choices": [{"index": c, "delta": delta, "finish_reason": None}]})
            # finish_reason for choice 0 only; choice 1 is flushed by finish()
            events.append({"id": "chatcmpl-1", "created": 5, "model": "m",
                           "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            events.append({"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 1}})
            originals = copy.deepcopy(events)
            sse = restore.SSERestorer(MAPPINGS)
            got = {k: "" for k in streams}
            outs = []
            for ev in events:
                outs.extend(sse.event(ev))
            tail = sse.finish()
            self.assertEqual(events, originals, "input events must not be changed")
            if tail:
                self.assertEqual((tail[0]["id"], tail[0]["model"], tail[0]["created"]), ("chatcmpl-1", "m", 5))
            for out in outs + tail:
                for ch in out.get("choices", []):
                    d = ch.get("delta") or {}
                    for f in ("reasoning_content", "content"):
                        if f in d:
                            got[(ch["index"], f, None)] += d[f]
                    for tc in d.get("tool_calls", []):
                        got[(ch["index"], "tool", tc["index"])] += tc["function"].get("arguments", "")
            for key, text in streams.items():
                want = restore.restore_text(text, MAPPINGS, json_escape=(key[1] == "tool"))
                self.assertEqual(got[key], want, "trial %d %s" % (trial, key))
            self.assertEqual(outs[-1], originals[-1])                       # usage chunk passes through
            expected_unknown = set()
            for text in streams.values():
                expected_unknown |= restore.find_unknown(text, MAPPINGS)
            self.assertEqual(sse.unknown_placeholders, expected_unknown)


if __name__ == "__main__":
    unittest.main()
