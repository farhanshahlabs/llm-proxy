#!/usr/bin/env python3
"""Load test: the real proxy in front of many fake machines, hammered by many concurrent clients.

    python3 tools/loadtest.py                       # 30 machines, 300 clients, 20 s
    python3 tools/loadtest.py --machines 50 --clients 500 --seconds 30

Each fake machine is a tiny in-process server that acts like LocalLLMServer (/admin/info, 2 requests at a time)
and answers a chat request after --work seconds, streamed in 5 chunks. Clients pick a category at random
(chat / best / background / a model by name), stream or not, and send requests back to back. The report shows
throughput, latency percentiles, the proxy's own overhead (time beyond the machine's work and the wait for a
free slot is what matters), errors, and the proxy process's CPU time. Nothing leaves 127.0.0.1.

On macOS the listen queue is capped at 128 (sysctl kern.ipc.somaxconn), so very many simultaneous new connections
can be reset by the OS before the proxy sees them; Linux (and Docker) allow 4096. Raise it for big tests on a Mac:
sudo sysctl kern.ipc.somaxconn=4096
"""
import argparse
import http.client
import json
import os
import random
import resource
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fake_machine(name, models, work, slots):
    gate = threading.Semaphore(slots)
    stats = {"in_flight": 0}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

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
            if self.path == "/admin/info":
                return self._json({"server": "LocalLLMServer", "name": name, "state": "ready", "loaded": models[0],
                                   "in_flight": stats["in_flight"], "queued": 0, "single_stream": False, "resident": [],
                                   "max_context_tokens": 131072,
                                   "models": [{"id": m, "vision": False} for m in models]})
            self._json({"data": [{"id": m} for m in models]})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if not gate.acquire(blocking=False):
                return self._json({"error": {"message": "busy", "code": "server_busy"}}, 429)
            stats["in_flight"] += 1
            try:
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for i in range(5):
                        time.sleep(work / 5)
                        ev = {"choices": [{"index": 0, "delta": {"content": f"{name} part {i} "}}]}
                        data = f"data: {json.dumps(ev)}\n\n".encode()
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    tail = ('data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":5}}\n\n'
                            'data: [DONE]\n\n').encode()
                    self.wfile.write(f"{len(tail):x}\r\n".encode() + tail + b"\r\n0\r\n\r\n")
                else:
                    time.sleep(work)
                    self._json({"choices": [{"message": {"role": "assistant", "content": name}}],
                                "usage": {"prompt_tokens": 100, "completion_tokens": 5}})
            finally:
                stats["in_flight"] -= 1
                gate.release()

    srv = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--machines", type=int, default=30)
    ap.add_argument("--models", type=int, default=6, help="distinct models spread over the machines")
    ap.add_argument("--clients", type=int, default=300)
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--work", type=float, default=0.5, help="seconds a machine needs per request")
    ap.add_argument("--slots", type=int, default=2, help="requests each machine takes at once")
    ap.add_argument("--proxy", default=os.path.join(ROOT, "app", "proxy.py"))
    a = ap.parse_args()

    models = [f"org/model-{i}" for i in range(a.models)]
    backends = []
    for i in range(a.machines):
        ms = [models[i % a.models], models[(i + 1) % a.models]]
        backends.append({"id": f"mac{i}", "name": f"mac{i}",
                         "url": f"http://127.0.0.1:{fake_machine(f'mac{i}', ms, a.work, a.slots)}"})
    tmp = tempfile.mkdtemp(prefix="llmproxy-load-")
    cfg = {"backends": backends, "default_chain": [models[0], models[1]],
           "categories": {"chat": {"models": models[:3], "priority": "interactive"},
                          "best": {"models": models[1:4], "priority": "normal"},
                          "background": {"models": models[2:], "priority": "background"}},
           "background_idle_seconds": 0}
    with open(os.path.join(tmp, "config.json"), "w") as f:
        json.dump(cfg, f)
    port = free_port()
    env = dict(os.environ, LLM_PROXY_CONFIG=os.path.join(tmp, "config.json"), LLM_PROXY_DATA_DIR=os.path.join(tmp, "data"),
               LLM_PROXY_LISTEN_PORT=str(port), LLM_PROXY_LISTEN_HOST="127.0.0.1", LLM_PROXY_HEALTH_INTERVAL="2", LLM_PROXY_OPEN_ADMIN="1", LLM_PROXY_MACOS_ALERTS="0")
    proxy = subprocess.Popen([sys.executable, a.proxy], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/api/state")
                if c.getresponse().status == 200:
                    break
            except OSError:
                time.sleep(0.2)
        time.sleep(4)  # first health checks

        results, lock = [], threading.Lock()
        stop_at = time.time() + a.seconds

        def client(i):
            rnd = random.Random(i)
            while time.time() < stop_at:
                model = rnd.choice(["chat", "best", "best", "background", "default", rnd.choice(models)])
                stream = rnd.random() < 0.6
                body = json.dumps({"model": model, "stream": stream,
                                   "messages": [{"role": "user", "content": f"hello {i} " * rnd.randint(1, 50)}]})
                t0 = time.time()
                status, err = None, None
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
                    c.request("POST", "/v1/chat/completions", body=body,
                              headers={"Content-Type": "application/json", "Authorization": f"Bearer client{i}"})
                    r = c.getresponse()
                    data = r.read()
                    status = r.status
                    if status == 200 and stream and b"[DONE]" not in data:
                        err = "stream not finished"
                    queue_ms = int(r.getheader("X-LocalLLM-Queue-Ms") or 0)
                    c.close()
                except Exception as e:  # noqa: BLE001
                    err, queue_ms = repr(e), 0
                with lock:
                    results.append((model, stream, status, err, time.time() - t0, queue_ms / 1000.0, t0))
                if err or status != 200:
                    time.sleep(1.0)  # like a real client: don't retry in a tight loop

        threads = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(a.clients)]
        t_start = time.time()
        for t in threads:
            t.start()
        for t in threads:
            t.join(a.seconds + 600)
        wall = time.time() - t_start
        cpu = None
        try:
            out = subprocess.run(["ps", "-o", "time=", "-p", str(proxy.pid)], capture_output=True, text=True).stdout.strip()
            cpu = out
        except OSError:
            pass
    finally:
        proxy.terminate()
        try:
            proxy.wait(10)
        except subprocess.TimeoutExpired:
            proxy.kill()

    ok = [r for r in results if r[2] == 200 and not r[3]]
    bad = [r for r in results if r not in ok]
    lat = [r[4] for r in ok]
    over = [max(0.0, r[4] - r[5] - a.work) for r in ok]   # beyond waiting for a slot and the machine's own work
    errs = {}
    for r in bad:
        k = f"{r[2]} {(r[3] or '')[:60]}"
        errs[k] = errs.get(k, 0) + 1
    capacity = a.machines * a.slots / a.work
    print(json.dumps({
        "machines": a.machines, "clients": a.clients, "seconds": round(wall, 1),
        "requests": len(results), "ok": len(ok), "errors": errs,
        "throughput_rps": round(len(ok) / wall, 1), "ideal_rps": round(capacity, 1),
        "latency_s": {"p50": pct(lat, 50), "p95": pct(lat, 95), "max": max(lat) if lat else None},
        "proxy_overhead_s": {"p50": round(pct(over, 50) or 0, 3), "p95": round(pct(over, 95) or 0, 3)},
        "proxy_cpu_time": cpu,
    }, indent=2))


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(10240, resource.getrlimit(resource.RLIMIT_NOFILE)[1]),) * 2)
    main()
