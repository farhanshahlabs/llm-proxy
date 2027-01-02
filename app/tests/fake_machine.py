#!/usr/bin/env python3
"""A fake model machine for the proxy tests: speaks like LocalLLMServer (or a plain OpenAI server).

  fake_machine.py --port 9001 --name m5 --models a,b --loaded a [--plain]

Replies "<name>:<model>" so tests can see who answered. POST /_mode {"mode": ...} changes behaviour:
  ok (default) | busy (409) | overloaded (429) | broken (503) | bad_request (400) | no_images (400 images_not_supported)
  | slow (1 s before answering) | switch_loads (a request for another model makes it the loaded one)
  | no_thinking (400 if the request has thinking/reasoning fields) | no_thinking_422 (the same, as HTTP 422)
  | efforts (like Qwen3.8's template: reasoning_effort other than xhigh/medium/low -> HTTP 500 naming them)
  | efforts_advertised (the same, and /admin/info lists the levels per model)
"reads": what a seeing model says about a picture; it reads the proxy's test pictures too, unless "blind" is set.
A user message containing SLOW takes S["delay"] seconds (default 2).
"""
import argparse
import json
import os
import select
import socket
import ssl
import sys
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--name", required=True)
ap.add_argument("--models", default="")
ap.add_argument("--loaded", default=None)
ap.add_argument("--state", default="ready")
ap.add_argument("--plain", action="store_true", help="act like a generic OpenAI server (no /admin/info)")
ap.add_argument("--single", action="store_true", help="report single_stream (one request at a time)")
ap.add_argument("--resident", default="", help="comma-separated always-loaded small models")
ap.add_argument("--cert", default="", help="a file with certificate and key: speak https")
A = ap.parse_args()
MODELS = [m for m in A.models.split(",") if m]
RESIDENT = [m for m in A.resident.split(",") if m]
S = {"mode": "ok", "loaded": A.loaded, "state": A.state, "hits": 0, "delay": 2.0, "in_flight": 0, "seen": []}


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from privacykit import images  # noqa: E402


def read_number(url):
    """The digits in one of images.number_picture()'s pictures, read from its dots as an eye would."""
    chunks = dict(images.png_chunks(images.decode_data_url(url)[1]))
    width, dot = int.from_bytes(chunks[b"IHDR"][:4], "big"), images._DOT
    raw = zlib.decompress(chunks[b"IDAT"])
    rows = [raw[y * dot * (width + 1) + 1:][:width][dot // 2::dot] for y in range(2, 9)]
    bits = ["".join("1" if v < 128 else "0" for v in row) for row in rows]
    return "".join(str(images._DIGITS.index(" ".join(row[x:x + 5] for row in bits))) for x in range(2, len(bits[0]) - 2, 7))


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/admin/info" and not A.plain:
            if S.get("info_delay"):
                time.sleep(S["info_delay"])  # a busy machine answering its health check slowly
            return self._json({"server": "LocalLLMServer", "name": A.name, "state": S["state"], "loaded": S["loaded"], "resting": S.get("resting", False),
                               "in_flight": 0, "single_stream": A.single, "resident": RESIDENT,
                               "max_context_tokens": S.get("context"),
                               "models": [dict({"id": m, "vision": m.endswith("-vl")},
                                               **({"reasoning_efforts": ["xhigh", "medium", "low"]}
                                                  if S["mode"] == "efforts_advertised" else {}))
                                          for m in MODELS + RESIDENT]})
        if self.path == "/admin/info":  # plain servers answer unknown paths with an HTML error page
            body = b"<html><body>404 Not Found</body></html>"
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/v1/models":
            return self._json({"object": "list", "data": [{"id": m} for m in MODELS + RESIDENT]})
        if self.path == "/_hits":
            return self._json(S)
        self._json({"error": "not found"}, 404)

    def _work(self, data, model):
        """An answer that takes S["work"] seconds. S["ended"]: ["cut" or "done", when], as a server that notices when its caller hangs up."""
        def there():
            r, _, _ = select.select([self.connection], [], [], 0.1)
            return not r or socket.socket.recv(self.connection, 1, socket.MSG_PEEK) != b""     # also under TLS
        end, talk = time.time() + S["work"], time.time() + S.get("silent", 0)
        try:
            if data.get("stream") and not S.get("silent"):
                self._begin()
            while time.time() < end:
                if not there():
                    raise ConnectionResetError
                if data.get("stream") and time.time() > talk:
                    if not getattr(self, "begun", False):
                        self._begin()
                    self.wfile.write(b'data: {"choices": [{"delta": {"content": "word "}}]}\n\n')
                    self.wfile.flush()
            if not data.get("stream"):
                self._json({"choices": [{"message": {"role": "assistant", "content": "done"}}]})
            S["ended"] = ["done", time.time()]
        except OSError:
            S["ended"] = ["cut", time.time()]
        self.begun = False

    def _begin(self):
        self.begun = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/_mode":
            S.update(data)
            return self._json({"ok": True})
        if self.path == "/admin/load" and not A.plain:       # S["load"]: an HTTP status, or "slow": it takes S["delay"] seconds
            S["loads"] = S.get("loads", 0) + 1
            S["load_auth"] = self.headers.get("Authorization")
            how = S.get("load", 200)
            if how != "slow" and how != 200:
                return self._json({"ok": False, "error": "the model is too large for this Mac"} if how == 409 else {"error": {"message": "no"}}, how)
            if how == "slow":
                S["state"] = "starting"
                time.sleep(S["delay"])
            S.update(state="ready", loaded=S["loaded"] or MODELS[0])
            return self._json({"ok": True, "state": "ready"})
        S["hits"] += 1
        S["seen"].append({"model": data.get("model"), "client": self.headers.get("X-Client"),
                          "xff": self.headers.get("X-Forwarded-For"), "keys": sorted(data),
                          "auth": self.headers.get("Authorization"),
                          "images": sum(1 for m in data.get("messages") or [] if isinstance(m.get("content"), list)
                                        for p in m["content"] if isinstance(p, dict) and p.get("type") == "image_url")})
        model, mode = data.get("model"), S["mode"]
        last = (data.get("messages") or [{}])[-1].get("content") or ""
        if model not in MODELS + RESIDENT:
            return self._json({"error": {"message": f"{model} not here", "code": "model_not_downloaded"}}, 404)
        if mode == "busy":
            return self._json({"error": {"message": "busy", "code": None}}, 409)
        if mode == "overloaded":
            return self._json({"error": {"message": "no capacity", "code": "server_busy"}}, 429)
        if mode == "broken":
            return self._json({"error": {"message": "model unavailable"}}, 503)
        if mode == "bad_request":
            return self._json({"error": {"message": "prompt too long", "code": "context_length_exceeded"}}, 400)
        if mode == "no_images":
            return self._json({"error": {"message": "no vision here", "code": "images_not_supported"}}, 400)
        thinking = any(k in data for k in ("reasoning_effort", "enable_thinking", "thinking", "reasoning")) or \
            "enable_thinking" in (data.get("chat_template_kwargs") or {})
        effort = data.get("reasoning_effort") or (data.get("chat_template_kwargs") or {}).get("reasoning_effort")
        if mode in ("efforts", "efforts_advertised") and effort and effort not in ("xhigh", "medium", "low"):
            return self._json({"error": {"message": f"Unexpected reasoning effort {effort}. Supported types are "
                                                    "xhigh (default), medium, and low."}}, 500)
        if mode in ("efforts", "efforts_advertised") and effort and data.get("enable_thinking") is False:
            return self._json({"error": {"message": "Conflicting thinking settings: enable_thinking=false with "
                                                    f"reasoning_effort={effort}."}}, 500)
        S.setdefault("efforts_seen", []).append(effort)
        if mode == "no_thinking" and thinking:
            return self._json({"error": "enable_thinking is not supported by this model"}, 400)
        if mode == "no_thinking_422" and thinking:
            return self._json({"detail": [{"loc": ["body", "reasoning_effort"], "msg": "bad value"}]}, 422)
        if mode == "slow":
            time.sleep(1)
        if S.get("work"):                # a long answer: how much of it was made before the other side hung up
            return self._work(data, model)
        if S.get("first_byte"):
            time.sleep(S["first_byte"])  # reading a long prompt: nothing is sent for a while
        if "SLOW" in str(last):  # a long generation (the proxy may cut it off: preemption, cancel)
            time.sleep(S["delay"])
        if mode == "switch_loads":
            S["loaded"] = model
        text = S.get("reply") or f"{A.name}:{model}"   # "reply": a fixed answer (e.g. a gatekeeper's JSON)
        finish = "stop"
        if S["seen"][-1]["images"] and "reads" in S:       # "reads": what a seeing model says about a picture
            text, finish = S["reads"], S.get("reads_finish", "stop")
            if images.NUMBER_PROMPT in json.dumps(data["messages"][-1]):
                text, finish = "It is 123." if S.get("blind") else read_number(data["messages"][-1]["content"][1]["image_url"]["url"]), "stop"
        if data.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in (A.name, ":", model):
                self.wfile.write(f'data: {json.dumps({"choices": [{"delta": {"content": part}}]})}\n\n'.encode())
                self.wfile.flush()
                time.sleep(0.2)
            self.wfile.write(b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\ndata: [DONE]\n\n')
            return
        self._json({"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10,
                              "prompt_tokens_details": {"cached_tokens": S.get("cached", 0)}}})


ThreadingHTTPServer.daemon_threads = True
srv = ThreadingHTTPServer(("127.0.0.1", A.port), H)
if A.cert:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(A.cert)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
srv.serve_forever()
