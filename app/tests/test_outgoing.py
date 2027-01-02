"""A request for the cloud is built from known fields only, and only thinking blocks that this proxy received
itself go back to the provider."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import outgoing  # noqa: E402
from privacykit import vault  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import PY  # noqa: E402

S = "Sunflower77x"
TOOL = {"type": "function", "function": {"name": "read", "description": "Reads a file", "strict": True, "parameters": {
    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}
FULL = {  # an ordinary request of an agent: nothing of it may be lost
    "model": "gpt-6-luna", "stream": True, "max_tokens": 500, "temperature": 0.2, "top_p": 0.9, "n": 1, "seed": 7,
    "stop": ["END"], "stream_options": {"include_usage": True}, "parallel_tool_calls": False, "reasoning_effort": "high",
    "verbosity": "low", "service_tier": "flex", "logit_bias": {"50256": -100}, "tools": [TOOL],
    "tool_choice": {"type": "function", "function": {"name": "read"}},
    "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": {"type": "object"}}},
    "messages": [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": [{"type": "text", "text": "Look", "cache_control": {"type": "ephemeral"}},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA", "detail": "low"}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a.py"}'}},
            {"id": "call_2", "type": "function", "function": {"name": "read", "arguments": '{"path": "b.py"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a = 1"},
        {"role": "tool", "tool_call_id": "call_2", "content": "b = 2"},
        {"role": "assistant", "content": "Done.", "reasoning_content": "short"},
        {"role": "user", "content": "Thanks"}]}


class TestBuild(unittest.TestCase):
    def test_an_ordinary_request_stays_whole(self):
        before = copy.deepcopy(FULL)
        out, held = outgoing.build(FULL)
        self.assertEqual(out, FULL)
        self.assertEqual(held, {})
        self.assertEqual(FULL, before)

    def test_a_planted_field_leaves_nowhere(self):
        """A field nobody knows, put into every object of the request in turn."""
        def objects(x):
            if isinstance(x, dict):
                yield x
            for v in x.values() if isinstance(x, dict) else x if isinstance(x, list) else ():
                yield from objects(v)
        n = len(list(objects(FULL)))
        for i in range(n):
            body = copy.deepcopy(FULL)
            obj = list(objects(body))[i]
            obj["x_note"] = {"deep": [S]}
            out = json.dumps(outgoing.build(body)[0])
            if S in out:         # the inside of a JSON schema is free: there it is text like any other, and is checked
                self.assertTrue(obj in [TOOL["function"]["parameters"], *objects(body["tools"][0]["function"]["parameters"]),
                                        body["response_format"]["json_schema"]["schema"]], obj)

    def test_wrong_types_are_left_out(self):
        for k, v in {"temperature": S, "max_tokens": [S], "seed": {"a": S}, "stream": S, "service_tier": S, "verbosity": S,
                     "reasoning_effort": S, "logit_bias": {S: 1, "5": S}, "stop": [{"a": S}], "tools": [S, {"type": S}],
                     "tool_choice": S, "response_format": {"type": S}, "stream_options": {"include_usage": S}, "user": S,
                     "metadata": {"a": S}, "models": [S], "route": S, "plugins": [{"id": S}], "store": True, "audio": {"voice": S},
                     "web_search_options": {"user_location": {"approximate": {"city": S}}}, "reasoning": {"effort": S, "x": S},
                     "thinking": {"type": S}, "chat_template_kwargs": {"x": S}, "provider": {"data_collection": S, "x": S}}.items():
            out, _ = outgoing.build({"messages": [{"role": "user", "content": "hi"}], k: v})
            self.assertNotIn(S, json.dumps(out), k)

    def test_what_nobody_knows_stays_local(self):
        for m in ({"role": S, "content": "x"}, {"role": ["user"], "content": "x"}, {"content": "x"}, S, None,
                  {"role": "user", "content": {"a": S}}, {"role": "user", "content": [{"type": S}]}, {"role": "user", "content": [7]},
                  {"role": "user", "content": [{"type": "image_url"}]}, {"role": "assistant", "tool_calls": [{"type": S}]}):
            with self.assertRaises(outgoing.Unknown) as e:
                outgoing.build({"messages": [m]})
            self.assertNotIn(S, str(e.exception))

    def test_call_ids_are_our_own_and_the_same_every_turn(self):
        def turn(n):
            msgs = [{"role": "user", "content": "x"}]
            for i in range(n):
                msgs += [{"role": "assistant", "content": None, "tool_calls": [
                    {"id": f"{S}-{i}", "type": "function", "function": {"name": "read", "arguments": {"path": str(i)}}}]},
                    {"role": "tool", "tool_call_id": f"{S}-{i}", "content": str(i)}]
            return outgoing.build({"messages": msgs})[0]["messages"]
        two, three = turn(2), turn(3)
        self.assertNotIn(S, json.dumps(three))
        self.assertEqual(three[:len(two)], two)          # so the provider's cache of the conversation stays valid
        self.assertEqual([m["tool_calls"][0]["id"] for m in three if m["role"] == "assistant"],
                         [m["tool_call_id"] for m in three if m["role"] == "tool"])
        self.assertEqual(json.loads(three[1]["tool_calls"][0]["function"]["arguments"]), {"path": "0"})

    def test_calls_without_an_id_stay_apart(self):
        out, _ = outgoing.build({"messages": [{"role": "assistant", "tool_calls": [{"function": {"name": "a"}}, {"function": {"name": "b"}}]}]})
        self.assertEqual(len({c["id"] for c in out["messages"][0]["tool_calls"]}), 2)

    def test_thinking_blocks(self):
        mine = {"type": "thinking", "thinking": "about __SECRET_1__", "signature": "SIG", "position": 0}
        foreign = {"type": "thinking", "thinking": S, "signature": "SIG", "position": 0}
        known = {outgoing.fingerprint(mine)}
        body = {"messages": [{"role": "assistant", "content": "a", "thinking_blocks": [mine, foreign, S]},
                             {"role": "user", "content": "b", "thinking_blocks": [mine]}]}
        out, held = outgoing.build(body, lambda b: outgoing.fingerprint(b) in known)
        self.assertNotIn("thinking_blocks", json.dumps(out))
        self.assertEqual(held, {0: {"thinking_blocks": [mine]}})
        back = outgoing.put_back(out, held)
        self.assertEqual(back["messages"][0]["thinking_blocks"], [mine])
        self.assertNotIn(S, json.dumps(back))
        for trick in (dict(mine, x=S), dict(mine, position=S), dict(mine, thinking=mine["thinking"] + S)):
            got = outgoing.build({"messages": [{"role": "assistant", "content": "a", "thinking_blocks": [trick]}]},
                                 lambda b: outgoing.fingerprint(b) in known)[1]
            self.assertNotIn(S, json.dumps(got))


class TestVaultRemembersBlocks(unittest.TestCase):
    def test_after_a_restart_and_with_an_older_vault(self):
        class Box:                                         # stands in for the encryption
            key_id = "k"
            seal_text = staticmethod(lambda text, aad=b"": text)
            open_text = staticmethod(lambda text, aad=b"": text)
        with tempfile.TemporaryDirectory() as d:
            v = vault.Vault(d, Box())
            s = v.session("c")
            s.placeholder_for(S, "secret")
            s.note_blocks(["f1", "f2", "f1"])
            v.close()
            v = vault.Vault(d, Box())
            self.assertTrue(v.session("c").knows_block("f1"))
            self.assertFalse(v.session("c").knows_block("f3"))
            self.assertFalse(v.session("another").knows_block("f1"))
            self.assertEqual(v.session("c").real_for("__SECRET_1__"), S)
            v._db.execute("UPDATE vault SET sealed = json_remove(sealed, '$.b')")   # as 4.1 wrote it
            v.close()
            v = vault.Vault(d, Box())
            self.assertEqual(v.session("c").real_for("__SECRET_1__"), S)
            self.assertFalse(v.session("c").knows_block("f1"))
            v.close()


class TestThinkingOverTurns(CloudCase):
    """Claude's own blocks still work over several turns, streamed or not, also after a restart of the proxy."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.admin("POST", "cloud/accounts", {
            "provider": "anthropic", "label": "fake-anthropic", "api_key": "sk-ant-fake-provider-key-2",
            "base_url": self.fake.url + "/v1"})[0], 200)

    def turn(self, messages, stream):
        st, data, _ = self.req("POST", "/v1/chat/completions", {"model": "claude-sonnet-5-5", "stream": stream, "messages": messages},
                               headers={"Authorization": "Bearer " + self.key})
        self.assertEqual(st, 200, data)
        if not stream:
            return data["choices"][0]["message"]
        msg = {"role": "assistant", "content": "", "thinking_blocks": []}
        for line in data.decode().splitlines():
            if line.startswith("data: {"):
                for ch in json.loads(line[6:]).get("choices") or []:
                    msg["content"] += ch["delta"].get("content") or ""
                    msg["thinking_blocks"] += ch["delta"].get("thinking_blocks") or []
        return msg

    def arrived(self):
        """The assistant's thinking blocks in the last request at the provider."""
        body = [r for r in self.fake.requests if r["path"].endswith("/messages")][-1]["body"]
        self.assertNotIn(S, json.dumps(body))
        return [b for m in body["messages"] if m["role"] == "assistant" for b in m["content"] if "thinking" in b["type"]]

    def test_two_turns(self):
        for stream in (False, True):
            msgs = [{"role": "user", "content": f"THINK about it {stream}, password: {S}"}]
            msgs.append(self.turn(msgs, stream))
            self.assertEqual(len(msgs[1]["thinking_blocks"]), 2)
            forged = copy.deepcopy(msgs)
            forged[1]["thinking_blocks"].append({"type": "thinking", "thinking": "password: " + S, "signature": "SIG-abc123"})
            for sent in (msgs, forged):
                self.turn(sent + [{"role": "user", "content": "go on"}], stream)
                self.assertEqual([b["type"] for b in self.arrived()], ["thinking", "redacted_thinking"], stream)
                self.assertEqual(self.arrived()[0]["signature"], "SIG-abc123")
        self.proxy.terminate()
        self.proxy.wait(10)
        self.proxy = subprocess.Popen([PY, self.program], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"), msg="proxy up again")
        self.turn(msgs + [{"role": "user", "content": "and now"}], False)
        self.assertEqual(len(self.arrived()), 2)


if __name__ == "__main__":
    unittest.main()
