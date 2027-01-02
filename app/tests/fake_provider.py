#!/usr/bin/env python3
"""A fake cloud provider for the tests: speaks OpenAI-style chat completions and Anthropic's Messages API.

  fake = FakeProvider(); fake.start()       # in-process, 127.0.0.1, random port; fake.url, fake.stop()
  python3 tests/fake_provider.py --port 9100  # or as a separate process

Routes (any prefix, so base URLs like http://127.0.0.1:N/v1 or http://127.0.0.1:N work):
  POST .../chat/completions   OpenAI style. The model name picks the flavour: "deepseek-*" (prompt_cache_hit_tokens,
                              reasoning_content), "<vendor>/<model>" (OpenRouter: usage.cost), else OpenAI.
                              Streaming sends the usage chunk only if stream_options.include_usage is true.
  POST .../messages           Anthropic Messages API (SSE events incl. ping, thinking + signature_delta,
                              input_json_delta in pieces). Rejects what the real API rejects (2026-10-21):
                              missing x-api-key/anthropic-version, temperature/top_p/top_k, missing max_tokens,
                              budget_tokens or "disabled" thinking on current models, forced tool_choice on Opus 5.5 /
                              Sonnet 5.5 / Fable 5.1+, a trailing assistant message (prefill) on 4.6+ models,
                              tool_result blocks not first or not matching the previous tool_use ids.
  GET  .../user/balance       DeepSeek balance.   GET .../credits   OpenRouter credits.

Scripted behaviour by a keyword in the last user message text:
  FAIL_429 (Retry-After: 7)  FAIL_429_DATE (Retry-After as an HTTP date, +30 s)  FAIL_QUOTA (429 insufficient_quota)
  FAIL_402  FAIL_401  FAIL_403  FAIL_500  FAIL_400  FAIL_529 (Anthropic overloaded)  FAIL_CREDIT (400 "credit balance
  is too low")  STREAM_ERROR_FIRST (200, then an error event before any token)  MIDSTREAM_ERROR (error after some
  text)  ECHO (reply with the received user text)  ERROR_AFTER_START (opening events, then an error before any content)  TOOL (reply with a tool call)  THINK (reasoning / thinking blocks)  SLOW (fake.delay seconds per chunk)
or by fake.script: a list of HTTP statuses consumed one per request (overrides the keyword).
Every request is recorded in fake.requests: {"method", "path", "headers" (lower-case keys), "body"}.
"""
import argparse
import email.utils
import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NO_BUDGET = ("claude-opus-5", "claude-sonnet-5", "claude-haiku-5", "claude-fable-", "claude-mythos-",
             "claude-opus-4-7", "claude-opus-4-8")
NO_DISABLED = ("claude-opus-5-5", "claude-fable-", "claude-mythos-", "claude-sonnet-5-5")
NO_FORCED = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2", "claude-mythos-5-1",
             "claude-mythos-5-2")
PREFILL_OK = ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5", "claude-opus-4-1", "claude-3")


def _last_user_text(messages):
    for m in reversed(messages or []):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            return " ".join(p.get("text") or (p.get("content") if isinstance(p.get("content"), str) else "")
                            for p in c or [] if isinstance(p, dict))
    return ""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fake = None  # set per server

    def log_message(self, *a):
        pass

    # ---- plumbing
    def _send(self, code, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _start_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse(self, data, event=None):
        out = (f"event: {event}\n" if event else "") + "data: " + (data if isinstance(data, str) else
                                                                    json.dumps(data)) + "\n\n"
        self.wfile.write(out.encode())
        self.wfile.flush()
        if getattr(self, "_slow", False):
            time.sleep(self.fake.delay)

    def _record(self, body):
        with self.fake.lock:
            self.fake.requests.append({"method": self.command, "path": self.path,
                                       "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})

    # ---- routes
    def do_GET(self):
        self._record(None)
        if self.path.endswith("/user/balance"):
            return self._send(200, {"is_available": True, "balance_infos": [
                {"currency": "USD", "total_balance": "12.50", "granted_balance": "2.50",
                 "topped_up_balance": "10.00"}]})
        if self.path.endswith("/credits"):
            return self._send(200, {"data": {"total_credits": 20.0, "total_usage": 4.25}})
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        self._record(body)
        if body is None:
            return self._send(400, {"error": {"message": "invalid json"}})
        anthropic = self.path.endswith("/messages")
        text = _last_user_text(body.get("messages"))
        self._slow = "SLOW" in text
        status = None
        with self.fake.lock:
            if self.fake.script:
                status = self.fake.script.pop(0)
        if status is None:
            for kw, st in (("FAIL_429_DATE", 4290), ("FAIL_429", 429), ("FAIL_QUOTA", 4291), ("FAIL_402", 402),
                           ("FAIL_401", 401), ("FAIL_403", 403), ("FAIL_500", 500), ("FAIL_400", 400),
                           ("FAIL_529", 529), ("FAIL_CREDIT", 4001)):
                if kw in text:
                    status = st
                    break
        if status and status != 200:
            return self._fail(status, anthropic)
        if anthropic:
            return self._anthropic(body, text)
        if self.path.endswith("/chat/completions"):
            return self._openai(body, text)
        self._send(404, {"error": {"message": "not found"}})

    def _fail(self, status, anthropic):
        headers = {}
        code = {4290: 429, 4291: 429, 4001: 400}.get(status, status)
        if status == 429:
            headers["Retry-After"] = "7"
        if status == 4290:
            headers["Retry-After"] = email.utils.formatdate(time.time() + 30, usegmt=True)
        if anthropic:
            etype = {400: "invalid_request_error", 401: "authentication_error", 402: "billing_error",
                     403: "permission_error", 429: "rate_limit_error", 500: "api_error",
                     529: "overloaded_error"}.get(code, "api_error")
            msg = "Your credit balance is too low to access the Anthropic API." if status == 4001 else etype
            return self._send(code, {"type": "error", "error": {"type": etype, "message": msg}}, headers)
        err = {"message": f"fake error {code}", "type": "fake", "code": None}
        if status == 4291:
            err.update(type="insufficient_quota", code="insufficient_quota", message="You exceeded your quota")
        elif code == 429:
            err.update(type="requests", code="rate_limit_exceeded")
        elif code == 402:
            err.update(message="Insufficient Balance", code=402)
        elif code == 401:
            err.update(type="invalid_request_error", code="invalid_api_key")
        return self._send(code, {"error": err}, headers)

    # ---- OpenAI style
    def _openai(self, body, text):
        model = body.get("model") or ""
        flavour = "deepseek" if model.startswith("deepseek") else ("openrouter" if "/" in model else "openai")
        usage = {"prompt_tokens": 40, "completion_tokens": 9, "total_tokens": 49,
                 "prompt_tokens_details": {"cached_tokens": 16},
                 "completion_tokens_details": {"reasoning_tokens": 4 if "THINK" in text else 0}}
        if flavour == "deepseek":
            usage = {"prompt_tokens": 40, "completion_tokens": 9, "total_tokens": 49,
                     "prompt_cache_hit_tokens": 16, "prompt_cache_miss_tokens": 24,
                     "completion_tokens_details": {"reasoning_tokens": 4 if "THINK" in text else 0}}
        if flavour == "openrouter":
            usage["cost"] = 0.00123
        if self.fake.usage:
            usage = self.fake.usage
        tier = {"service_tier": self.fake.tier} if self.fake.tier else {}
        cid, created = "chatcmpl-fake", int(time.time())
        if "SILENT" in text:         # works on it without a word, and notices when the caller hangs up
            end = time.time() + 10
            while time.time() < end:
                if select.select([self.connection], [], [], 0.05)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    self.fake.cut_at = time.time()
                    self.close_connection = True
                    return None
        reply = f"Hello from {model}"
        if "ECHO" in text:  # repeat what it was sent (placeholders included): lets tests check restoring
            reply = text
        if self.fake.reply is not None:
            reply = self.fake.reply(text) if callable(self.fake.reply) else self.fake.reply
        tool = "TOOL" in text
        reasoning = "Thinking about it." if "THINK" in text else None

        def chunk(delta, finish=None):
            return {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **tier}

        if not body.get("stream"):
            msg = {"role": "assistant", "content": None if tool else reply}
            if reasoning:
                msg["reasoning_content"] = reasoning
            if tool:
                msg["tool_calls"] = [{"id": "call_1", "type": "function",
                                      "function": {"name": "get_weather", "arguments": "{\"city\": \"Oslo\"}"}}]
            return self._send(200, {"id": cid, "object": "chat.completion", "created": created, "model": model,
                                    "choices": [{"index": 0, "message": msg,
                                                 "finish_reason": "tool_calls" if tool else "stop"}],
                                    "usage": usage, **tier})
        self._start_sse()
        if "STREAM_ERROR_FIRST" in text:
            self.wfile.write(b": OPENROUTER PROCESSING\n\n")
            return self._sse({"error": {"code": 502, "message": "upstream overloaded"}})
        self._sse(chunk({"role": "assistant", "content": ""}))
        if "ERROR_AFTER_START" in text:
            return self._sse({"error": {"code": 502, "message": "provider returned error"}})
        if reasoning:
            self._sse(chunk({"reasoning_content": "Thinking "}))
            self._sse(chunk({"reasoning_content": "about it."}))
        if tool:
            self._sse(chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                             "function": {"name": "get_weather", "arguments": ""}}]}))
            self._sse(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{\"city\": "}}]}))
            self._sse(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "\"Oslo\"}"}}]}))
            self._sse(chunk({}, "tool_calls"))
        else:
            pieces = [reply[i:i + 7] for i in range(0, len(reply), 7)] if "ECHO" in text or self.fake.reply else ("Hello", " from ", model)
            for piece in pieces:
                try:
                    self._sse(chunk({"content": piece}))
                except OSError:
                    self.fake.cut_at = time.time()
                    self.close_connection = True
                    return None
                if "DROP" in text:           # the line breaks, without any goodbye
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return None
                if "MIDSTREAM_ERROR" in text:
                    return self._sse({"error": {"code": 500, "message": "boom mid-stream"}})
            self._sse(chunk({}, "stop"))
        if (body.get("stream_options") or {}).get("include_usage"):
            self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [], "usage": usage})
        self._sse("[DONE]")

    # ---- Anthropic
    def _anthropic_invalid(self, body):
        h = {k.lower(): v for k, v in self.headers.items()}
        if not h.get("x-api-key"):
            return 401, "authentication_error", "x-api-key header is required"
        if h.get("anthropic-version") != "2026-10-21":
            return 400, "invalid_request_error", "anthropic-version header is required"
        model = body.get("model") or ""
        for k in ("temperature", "top_p", "top_k"):
            if k in body:
                return 400, "invalid_request_error", f"{k}: not supported on this API version"
        if not isinstance(body.get("max_tokens"), int):
            return 400, "invalid_request_error", "max_tokens: Field required"
        th = body.get("thinking") or {}
        if th.get("type") == "enabled":
            if model.startswith(NO_BUDGET):
                return 400, "invalid_request_error", "thinking.type.enabled is not supported for this model"
            if not 1024 <= int(th.get("budget_tokens") or 0) < body["max_tokens"]:
                return 400, "invalid_request_error", "budget_tokens must be >= 1024 and < max_tokens"
        if th.get("type") == "disabled" and model.startswith(NO_DISABLED):
            return 400, "invalid_request_error", "thinking.type.disabled is not supported for this model"
        tc = body.get("tool_choice") or {}
        if tc.get("type") in ("any", "tool") and model.startswith(NO_FORCED):
            return 400, "invalid_request_error", 'tool_choice: type "tool" and "any" are not supported'
        msgs = body.get("messages") or []
        if not msgs or msgs[0].get("role") != "user":
            return 400, "invalid_request_error", "first message must use the user role"
        if msgs[-1].get("role") == "assistant" and not model.startswith(PREFILL_OK):
            return 400, "invalid_request_error", "This model does not support assistant message prefill."
        prev_ids = set()
        for m in msgs:
            content = m.get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
            if m.get("role") == "user":
                seen_other = False
                for b in blocks:
                    if b.get("type") == "tool_result":
                        if seen_other:
                            return 400, "invalid_request_error", "tool_result blocks must come first"
                        if b.get("tool_use_id") not in prev_ids:
                            return 400, "invalid_request_error", "tool_result without matching tool_use"
                    else:
                        seen_other = True
                    if b.get("type") == "text" and not (b.get("text") or "").strip():
                        return 400, "invalid_request_error", "text content blocks must be non-empty"
                prev_ids = set()
            else:
                prev_ids = {b.get("id") for b in blocks if b.get("type") == "tool_use"}
        return None

    def _anthropic(self, body, text):
        bad = self._anthropic_invalid(body)
        if bad:
            code, etype, msg = bad
            return self._send(code, {"type": "error", "error": {"type": etype, "message": msg}})
        model = body["model"]
        tool, think = "TOOL" in text, "THINK" in text
        usage = {"input_tokens": 20, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 30,
                 "output_tokens": 15}
        content = []
        if think:
            content.append({"type": "thinking", "thinking": "Let me think.", "signature": "SIG-abc123"})
            content.append({"type": "redacted_thinking", "data": "REDACTED-xyz"})
        content.append({"type": "text", "text": f"Hello from {model}"})
        if tool:
            content.append({"type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {"city": "Oslo"}})
        stop = "tool_use" if tool else "end_turn"
        if not body.get("stream"):
            return self._send(200, {"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                                    "content": content, "stop_reason": stop, "stop_sequence": None,
                                    "usage": usage})
        self._start_sse()
        if "STREAM_ERROR_FIRST" in text:
            return self._sse({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
                             "error")
        self._sse({"type": "message_start", "message": {
            "id": "msg_fake", "type": "message", "role": "assistant", "content": [], "model": model,
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 20, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 30,
                      "output_tokens": 1}}}, "message_start")
        self._sse({"type": "ping"}, "ping")
        if "ERROR_AFTER_START" in text:
            return self._sse({"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
                             "error")
        for i, b in enumerate(content):
            t = b["type"]
            if t == "thinking":
                self._sse({"type": "content_block_start", "index": i,
                           "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                          "content_block_start")
                for piece in ("Let me ", "think."):
                    self._sse({"type": "content_block_delta", "index": i,
                               "delta": {"type": "thinking_delta", "thinking": piece}}, "content_block_delta")
                self._sse({"type": "content_block_delta", "index": i,
                           "delta": {"type": "signature_delta", "signature": "SIG-abc123"}}, "content_block_delta")
            elif t == "redacted_thinking":
                self._sse({"type": "content_block_start", "index": i, "content_block": b}, "content_block_start")
            elif t == "text":
                self._sse({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
                          "content_block_start")
                for piece in ("Hello", " from ", model):
                    self._sse({"type": "content_block_delta", "index": i,
                               "delta": {"type": "text_delta", "text": piece}}, "content_block_delta")
                    if "MIDSTREAM_ERROR" in text:
                        return self._sse({"type": "error", "error": {"type": "api_error", "message": "boom"}},
                                         "error")
            elif t == "tool_use":
                self._sse({"type": "content_block_start", "index": i, "content_block": {
                    "type": "tool_use", "id": "toolu_01", "name": "get_weather", "input": {}}},
                          "content_block_start")
                for piece in ("", "{\"city\": ", "\"Oslo\"}"):
                    self._sse({"type": "content_block_delta", "index": i,
                               "delta": {"type": "input_json_delta", "partial_json": piece}}, "content_block_delta")
            self._sse({"type": "content_block_stop", "index": i}, "content_block_stop")
        self._sse({"type": "future_event_type", "x": 1}, "future_event_type")
        self._sse({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                   "usage": {"input_tokens": 20, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 30,
                             "output_tokens": 15}}, "message_delta")
        self._sse({"type": "message_stop"}, "message_stop")


class FakeProvider:
    """The fake as an in-process server on 127.0.0.1 (port 0 = any free port)."""

    def __init__(self, port=0):
        self.requests = []
        self.script = []
        self.reply = None      # a fixed text to answer with (OpenAI style), or a function of the text received
        self.delay = 0.3
        self.usage = self.tier = self.cut_at = None    # what it says it used; its service tier; when a caller hung up
        self.lock = threading.Lock()
        handler = type("H", (_Handler,), {"fake": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def last(self):
        with self.lock:
            return self.requests[-1] if self.requests else None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args()
    f = FakeProvider(a.port)
    print(f"fake provider on {f.url}", flush=True)
    f.server.serve_forever()
