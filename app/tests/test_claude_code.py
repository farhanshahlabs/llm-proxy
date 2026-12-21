"""Tests for claude_code.py with a fake `claude` program on PATH that prints recorded stream-json.
A real `claude` is never run.

Run from app/:  python3 -m unittest tests.test_claude_code -v"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

import claude_code  # noqa: E402
from cloud import CloudError  # noqa: E402

TOKEN = "sk-ant-oat01-fake-test-token"

# Recorded shape of `claude -p --output-format stream-json --verbose --include-partial-messages` output.
FAKE = r'''#!PYTHON
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
stdin = sys.stdin.read()
sp = sys.argv[sys.argv.index("--system-prompt-file") + 1] if "--system-prompt-file" in sys.argv else None
rec = {"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "cwd_files": os.listdir(os.getcwd()),
       "stdin": stdin, "system": open(sp).read() if sp else None}
with open(os.path.join(here, "record.json"), "w") as f:
    json.dump(rec, f)
def out(o):
    print(json.dumps(o), flush=True)
def ev(e):
    out({"type": "stream_event", "event": e, "session_id": "s1", "parent_tool_use_id": None})
if "CRASH" in stdin:
    sys.stderr.write("fatal: something broke " + os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "") + "\n")
    sys.exit(2)
out({"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-sonnet-5", "tools": [],
     "mcp_servers": []})
if "FAIL_AUTH" in stdin or "FAIL_LIMIT" in stdin:
    msg = "Invalid API key · Please run /login" if "FAIL_AUTH" in stdin else "You've hit your session limit"
    out({"type": "result", "subtype": "success", "is_error": True, "result": msg, "session_id": "s1"})
    sys.exit(1)
if "SLOW" in stdin:
    time.sleep(30)
if "NOPARTIAL" not in stdin:
    ev({"type": "message_start", "message": {"id": "msg_cc", "type": "message", "role": "assistant", "content": [],
        "model": "claude-sonnet-5", "usage": {"input_tokens": 3, "output_tokens": 1}}})
    ev({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    for piece in ("Hello", " from", " Claude Code"):
        ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}})
    if "MIDSTREAM" in stdin:
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "s1"})
        sys.exit(1)
    ev({"type": "content_block_stop", "index": 0})
    ev({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}})
    ev({"type": "message_stop"})
out({"type": "assistant", "message": {"id": "msg_cc", "role": "assistant", "model": "claude-sonnet-5",
     "content": [{"type": "text", "text": "Hello from Claude Code"}]}, "session_id": "s1",
     "parent_tool_use_id": None})
out({"type": "result", "subtype": "success", "is_error": False, "result": "Hello from Claude Code",
     "session_id": "s1", "num_turns": 1, "total_cost_usd": 0.0123, "duration_api_ms": 900,
     "usage": {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 9000,
               "output_tokens": 12}})
'''


class ClaudeCodeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bindir = tempfile.mkdtemp(prefix="fake-claude-")
        cls.binary = os.path.join(cls.bindir, "claude")
        with open(cls.binary, "w") as f:
            f.write(FAKE.replace("#!PYTHON", "#!" + sys.executable))
        os.chmod(cls.binary, 0o755)
        cls.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = cls.bindir + os.pathsep + cls.old_path
        cls.saved = {k: os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                                                     "CLAUDE_CODE_USE_BEDROCK")}
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-api-should-not-leak"
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "should-not-leak"
        os.environ["CLAUDE_CODE_USE_BEDROCK"] = "1"

    @classmethod
    def tearDownClass(cls):
        os.environ["PATH"] = cls.old_path
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.bindir, ignore_errors=True)

    def record(self):
        with open(os.path.join(self.bindir, "record.json")) as f:
            return json.load(f)

    def chat(self, *msgs, **extra):
        return dict({"model": "claude-sonnet-5", "messages": list(msgs)}, **extra)

    def test_available(self):
        ok, path = claude_code.available()
        self.assertTrue(ok)
        self.assertEqual(path, self.binary)
        self.assertFalse(claude_code.available(os.path.join(self.bindir, "nope"))[0])

    def test_stream_and_usage(self):
        r = claude_code.run(self.chat({"role": "system", "content": "Be brief."},
                                      {"role": "user", "content": "hello there"}), TOKEN, model="sonnet",
                            model_name="claude-sonnet-5")
        chunks = list(r)
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
        self.assertEqual(text, "Hello from Claude Code")   # not doubled by the repeated assistant line
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual([c["choices"][0]["finish_reason"] for c in chunks if c["choices"]
                          and c["choices"][0]["finish_reason"]], ["stop"])
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertEqual(chunks[-1]["model"], "claude-sonnet-5")
        self.assertEqual(r.usage["prompt_tokens"], 10003)
        self.assertEqual(r.usage["cached_tokens"], 9000)
        self.assertEqual(r.usage["completion_tokens"], 12)
        self.assertEqual(r.estimated_cost_usd, 0.0123)
        rec = self.record()
        self.assertEqual(rec["stdin"], "hello there")
        self.assertEqual(rec["system"], "Be brief.")

    def test_isolation_flags_env_and_cwd(self):
        r = claude_code.run(self.chat({"role": "user", "content": "secret-ish text"}), TOKEN)
        list(r)
        rec = self.record()
        argv = rec["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "*")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
        for flag in ("--verbose", "--include-partial-messages", "--strict-mcp-config", "--no-session-persistence",
                     "--disable-slash-commands"):
            self.assertIn(flag, argv)
        self.assertNotIn("--bare", argv)
        self.assertFalse(any("secret-ish" in a for a in argv), "conversation text must not be in argv")
        env = rec["env"]
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], TOKEN)
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"):
            self.assertNotIn(k, env)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(os.path.dirname(os.path.realpath(env["HOME"])), os.path.dirname(os.path.realpath(rec["cwd"])))
        self.assertEqual(rec["cwd_files"], [])
        self.assertFalse(os.path.exists(rec["cwd"]), "temporary folder must be deleted")
        self.assertEqual(rec["system"], claude_code.DEFAULT_SYSTEM)

    def test_multi_turn_transcript(self):
        list(claude_code.run(self.chat({"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
                                       {"role": "user", "content": [{"type": "text", "text": "q2"}]}), TOKEN))
        self.assertEqual(self.record()["stdin"],
                         "The conversation so far:\n\n[User]\nq1\n\n[Assistant]\na1\n\n[User]\nq2\n")

    def test_without_partial_messages(self):
        chunks = list(claude_code.run(self.chat({"role": "user", "content": "NOPARTIAL"}), TOKEN))
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
        self.assertEqual(text, "Hello from Claude Code")
        self.assertEqual(chunks[-1]["usage"]["completion_tokens"], 12)

    def test_refuses_tools_images_and_tool_messages(self):
        tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
        for b in (self.chat({"role": "user", "content": "x"}, tools=tools),
                  self.chat({"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:,"}}]}),
                  self.chat({"role": "user", "content": "x"}, {"role": "tool", "tool_call_id": "a", "content": "1"},
                            {"role": "user", "content": "y"}),
                  self.chat({"role": "user", "content": "x"}, {"role": "assistant", "content": "prefill"})):
            with self.assertRaises(CloudError) as cm:
                claude_code.run(b, TOKEN)
            self.assertEqual(cm.exception.kind, "bad_request")

    def test_errors_before_streaming(self):
        for kw, kind in (("FAIL_AUTH", "auth"), ("FAIL_LIMIT", "rate_limit"), ("CRASH", "server")):
            with self.subTest(kw=kw):
                with self.assertRaises(CloudError) as cm:
                    claude_code.run(self.chat({"role": "user", "content": kw}), TOKEN)
                self.assertEqual(cm.exception.kind, kind)
                self.assertFalse(cm.exception.mid_stream)
                self.assertNotIn(TOKEN, str(cm.exception))
        with self.assertRaises(CloudError) as cm:
            claude_code.run(self.chat({"role": "user", "content": "x"}), "")
        self.assertEqual(cm.exception.kind, "auth")

    def test_error_mid_stream(self):
        r = claude_code.run(self.chat({"role": "user", "content": "MIDSTREAM"}), TOKEN)
        got = []
        with self.assertRaises(CloudError) as cm:
            for c in r:
                got.append(c)
        self.assertTrue(cm.exception.mid_stream)
        self.assertTrue(got)

    def test_timeout_kills(self):
        t = time.time()
        with self.assertRaises(CloudError) as cm:
            claude_code.run(self.chat({"role": "user", "content": "SLOW"}), TOKEN, timeout=1)
        self.assertLess(time.time() - t, 10)
        self.assertEqual(cm.exception.kind, "server")


if __name__ == "__main__":
    unittest.main()
