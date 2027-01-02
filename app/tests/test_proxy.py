"""End-to-end tests: the real proxy.py routing between fake machines (tests/fake_machine.py).

Run:  python3 -m unittest discover -s tests -v      (from the LocalLLMProxy folder)"""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FAKE = os.path.join(HERE, "fake_machine.py")
PY = sys.executable
# The one place for it: every proxy that a test starts, or loads, has this from here. Otherwise a Mac shows its owner what the tests make up.
os.environ["LLM_PROXY_MACOS_ALERTS"] = "0"

Q8, Q4 = "mlx-community/Qwen3.8-27B-8bit", "mlx-community/Qwen3.8-27B-4bit"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProxyCase(unittest.TestCase):
    # m5 has the 8-bit (loaded) and the 4-bit; m1 has only the 4-bit (loaded)
    machines = {"m5": {"models": [Q8, Q4], "loaded": Q8}, "m1": {"models": [Q4], "loaded": Q4}}
    config = {"routes": {Q4: ["m5", "m1"]}, "default_chain": [Q8, Q4]}
    program = os.path.join(ROOT, "proxy.py")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ports = {name: free_port() for name in self.machines}
        self.procs = {}
        for name in self.machines:
            self.start_machine(name)
        cfg = dict(self.config, backends=[{"id": n, "name": n, "url": f"http://127.0.0.1:{p}"} for n, p in self.ports.items()])
        cfg_path = os.path.join(self.tmp.name, "config.json")
        json.dump(cfg, open(cfg_path, "w"))
        self.port = free_port()
        self.env = dict(os.environ, LLM_PROXY_CONFIG=cfg_path, LLM_PROXY_DATA_DIR=os.path.join(self.tmp.name, "data"),
                        LLM_PROXY_LISTEN_PORT=str(self.port), LLM_PROXY_LISTEN_HOST="127.0.0.1",
                        LLM_PROXY_HEALTH_INTERVAL="0.5", LLM_PROXY_CONNECT_TIMEOUT="1",
                        **dict({"LLM_PROXY_OPEN_ADMIN": "1", "LLM_PROXY_STATS_SECONDS": "0"}, **self.extra_env))
        self.proxy = subprocess.Popen([PY, self.program], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"), msg="proxy up")
        self.wait_for(lambda: all(m["online"] for m in self.state()["machines"]), msg="machines seen")

    def tearDown(self):
        self.proxy.terminate()
        self.proxy.wait(10)
        for p in self.procs.values():
            if p.poll() is None:
                p.kill()
                p.wait()
        self.tmp.cleanup()

    # ---- helpers
    def start_machine(self, name, plain=False):
        spec = self.machines[name]
        cmd = [PY, FAKE, "--port", str(self.ports[name]), "--name", name, "--models", ",".join(spec["models"])]
        if spec.get("loaded"):
            cmd += ["--loaded", spec["loaded"]]
        if spec.get("plain") or plain:
            cmd.append("--plain")
        if spec.get("single"):
            cmd.append("--single")
        if spec.get("resident"):
            cmd += ["--resident", ",".join(spec["resident"])]
        self.procs[name] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self._port_open(self.ports[name]), msg=f"{name} up")

    def stop_machine(self, name):
        self.procs[name].kill()
        self.procs[name].wait()

    def mode(self, name, **kw):
        self._req(self.ports[name], "POST", "/_mode", kw)

    def hits(self, name):
        return self._req(self.ports[name], "GET", "/_hits")[1]["hits"]

    def _port_open(self, port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            return False

    extra_env = {}

    def _req(self, port, method, path, body=None, timeout=30, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request(method, path, body=json.dumps(body) if body is not None else None,
                     headers=dict({"Content-Type": "application/json"}, **(headers or {})))
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return r.status, data, dict(r.getheaders())

    def req(self, method, path, body=None, headers=None, timeout=30):
        return self._req(self.port, method, path, body, headers=headers, timeout=timeout)

    def ok_get(self, path):
        try:
            return self.req("GET", path)[0] == 200
        except OSError:
            return False

    def state(self):
        return self.req("GET", "/api/state")[1]

    def chat(self, model=None, headers=None, text="hi", timeout=30, **extra):
        body = {"messages": [{"role": "user", "content": text}]}
        if model:
            body["model"] = model
        body.update(extra)
        status, data, headers = self.req("POST", "/v1/chat/completions", body, headers=headers, timeout=timeout)
        text = data["choices"][0]["message"]["content"] if status == 200 else None
        return status, text, data, headers

    def wait_for(self, cond, timeout=15, msg="condition"):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if cond():
                    return
            except Exception:
                pass
            time.sleep(0.1)
        self.fail(f"timed out waiting for {msg}")

    def online(self, name):
        return next(m for m in self.state()["machines"] if m["id"] == name)["online"]


class TestFailover(ProxyCase):
    def test_default_model_goes_to_its_machine_and_falls_back_to_the_second_default(self):
        status, text, _, headers = self.chat()
        self.assertEqual((status, text), (200, f"m5:{Q8}"))
        self.assertEqual(headers["X-LocalLLM-Machine"], "m5")
        self.stop_machine("m5")
        status, text, _, _ = self.chat()          # m5 offline: second default model, on m1
        self.assertEqual((status, text), (200, f"m1:{Q4}"))
        self.wait_for(lambda: self.online("m5") is False, msg="m5 marked offline")
        self.start_machine("m5")
        self.wait_for(lambda: self.online("m5") is True, msg="m5 back")
        self.assertEqual(self.chat()[1], f"m5:{Q8}")  # back to the first default

    def test_primary_machine_serves_a_model_and_secondary_takes_over_when_it_is_offline(self):
        self.mode("m5", loaded=Q4)  # m5 has the 4-bit loaded too: it is the primary for it
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        self.assertEqual(self.chat(Q4)[1], f"m5:{Q4}")
        self.stop_machine("m5")
        status, text, _, headers = self.chat(Q4)   # same request retried on m1, client never sees an error
        self.assertEqual((status, text), (200, f"m1:{Q4}"))

    def test_machine_that_already_runs_the_model_goes_first_unless_strict_order(self):
        # m5 is first for the 4-bit but has the 8-bit loaded: m1 (4-bit loaded) answers without a model switch
        self.assertEqual(self.chat(Q4)[1], f"m1:{Q4}")

    def test_busy_or_overloaded_machine_hands_the_request_to_the_next(self):
        self.mode("m5", loaded=Q4)
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        for mode in ("busy", "overloaded", "broken"):
            self.mode("m5", mode=mode)
            status, text, _, headers = self.chat(Q4)
            self.assertEqual((status, text, headers["X-LocalLLM-Failovers"]), (200, f"m1:{Q4}", "1"), mode)

    def test_image_request_moves_on_from_a_machine_without_image_support(self):
        self.mode("m5", loaded=Q4, mode="no_images")
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        self.assertEqual(self.chat(Q4)[1], f"m1:{Q4}")

    def test_client_errors_are_returned_not_retried_elsewhere(self):
        self.mode("m5", loaded=Q4, mode="bad_request")
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        before = self.hits("m1")
        status, _, data, _ = self.chat(Q4)
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "context_length_exceeded")
        self.assertEqual(self.hits("m1"), before)

    def test_everything_offline_gives_a_clear_error_and_unknown_models_too(self):
        status, _, data, _ = self.chat("no/such-model")
        self.assertEqual((status, data["error"]["code"]), (404, "model_not_found"))
        self.stop_machine("m5")
        self.stop_machine("m1")
        status, _, data, _ = self.chat(Q4)
        self.assertEqual((status, data["error"]["code"]), (503, "no_machine_available"))
        self.assertIn("m1", data["error"]["message"])

    def test_offline_machine_is_remembered_with_its_models(self):
        self.stop_machine("m5")
        self.wait_for(lambda: self.online("m5") is False, msg="m5 offline")
        st = self.state()
        q8 = next(m for m in st["models"] if m["id"] == Q8)
        self.assertEqual([(x["id"], x["online"]) for x in q8["machines"]], [("m5", False)])
        ids = [m["id"] for m in self.req("GET", "/v1/models")[1]["data"]]
        self.assertIn(Q8, ids)
        self.assertIn("default", ids)


class TestStreamingAndStats(ProxyCase):
    def test_stream_passes_through_and_is_logged_with_machine_and_timing(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(
            {"model": Q4, "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
            headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        self.assertEqual(r.getheader("X-LocalLLM-Machine"), "m1")
        t0, first, raw = time.time(), None, b""
        while True:
            chunk = r.read1(4096)
            if not chunk:
                break
            if first is None:
                first = time.time() - t0
            raw += chunk
        self.assertIn(b"[DONE]", raw)
        self.assertLess(first, 0.5)  # arrives incrementally, not buffered
        self.wait_for(lambda: self.req("GET", "/api/stats")[1]["recent"], msg="request logged")
        stats = self.req("GET", "/api/stats")[1]
        row = stats["recent"][0]
        self.assertEqual((row["backend"], row["model"], row["status"], row["completion_tokens"]), ("m1", Q4, "ok", 3))
        self.assertIsNotNone(row["ttft_ms"])
        self.assertEqual(stats["by_backend"][0]["name"], "m1")

    def test_failovers_are_counted(self):
        self.mode("m5", loaded=Q4, mode="busy")
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        self.chat(Q4)
        self.wait_for(lambda: self.req("GET", "/api/stats")[1]["kpis"]["requests"] == 1, msg="request logged")
        k = self.req("GET", "/api/stats")[1]["kpis"]
        self.assertEqual((k["failed_over"], k["failovers"]), (1, 1))


class TestAdmin(ProxyCase):
    def test_machine_order_default_chain_and_models_are_editable_and_saved(self):
        self.mode("m5", loaded=Q4)
        self.wait_for(lambda: next(m for m in self.state()["machines"] if m["id"] == "m5")["loaded"] == Q4, msg="m5 info")
        self.assertEqual(self.req("POST", "/api/routes", {"model": Q4, "order": ["m1", "m5"]})[0], 200)
        self.assertEqual(self.chat(Q4)[1], f"m1:{Q4}")
        self.assertEqual(self.req("POST", "/api/default_chain", {"models": [Q4]})[0], 200)
        self.assertEqual(self.chat()[1], f"m1:{Q4}")
        self.req("POST", "/api/models/enable", {"model": Q8, "enabled": False})
        self.assertEqual(self.chat(Q8)[0], 404)
        self.assertNotIn(Q8, [m["id"] for m in self.req("GET", "/v1/models")[1]["data"]])
        saved = json.load(open(os.path.join(self.tmp.name, "data", "state.json")))
        self.assertEqual((saved["routes"][Q4], saved["default_chain"], saved["disabled_models"]), (["m1", "m5"], [Q4], [Q8]))
        self.req("POST", "/api/aliases", {"alias": "fast", "model": Q4})
        self.assertEqual(self.chat("fast")[1], f"m1:{Q4}")

    def test_a_category_never_makes_a_machine_unload_its_model(self):
        # m5 has the 8-bit loaded; a category for a model only m5 has (not loaded) must not evict it
        self.req("POST", "/api/categories", {"name": "fourbit", "models": [Q4], "priority": "high"})
        self.req("POST", "/api/machines/enable", {"id": "m1", "enabled": False})
        status, _, data, _ = self.chat("fourbit")
        self.assertEqual(status, 404, data)
        self.assertIn("may not make them switch", json.dumps(data))
        self.assertEqual(self.hits("m5"), 0)
        self.assertEqual(self.chat(Q4)[1], f"m5:{Q4}")  # asking for the model by name may still switch

    def test_allow_switch_can_be_limited_to_some_machines(self):
        self.req("POST", "/api/machines/enable", {"id": "m1", "enabled": False})
        self.req("POST", "/api/categories", {"name": "onm1", "models": [Q4], "priority": "high", "allow_switch": True})
        self.state()  # a True from the dashboard on a new category is plain True
        self.req("POST", "/api/categories", {"name": "onlym1", "models": [Q4], "priority": "high", "allow_switch": ["m1"]})
        self.assertEqual(self.chat("onlym1")[0], 404)       # m5 would have to switch, and only m1 may
        self.req("POST", "/api/categories", {"name": "onlym1", "models": [Q4], "priority": "high", "allow_switch": True})
        self.assertEqual(self.state()["categories"]["onlym1"]["allow_switch"], ["m1"])  # checkbox keeps the list
        self.assertEqual(self.chat("onm1")[1], f"m5:{Q4}")  # allowed anywhere: m5 switches

    def test_machines_can_be_added_paused_and_removed(self):
        self.req("POST", "/api/machines/enable", {"id": "m1", "enabled": False})
        self.assertEqual(self.chat(Q4)[1], f"m5:{Q4}")  # m1 paused: m5 has to switch models but still answers
        port = free_port()
        self.machines = dict(self.machines, mini={"models": ["acme/Tiny"], "loaded": "acme/Tiny", "plain": True})
        self.ports["mini"] = port
        self.start_machine("mini")
        status, data, _ = self.req("POST", "/api/machines", {"name": "Mac mini", "url": f"http://127.0.0.1:{port}"})
        self.assertEqual((status, data["online"]), (200, True))
        self.assertEqual(self.chat("acme/Tiny")[1], "mini:acme/Tiny")  # a generic OpenAI server works too
        self.assertEqual(self.req("POST", "/api/machines", {"url": "not a url"})[0], 400)
        self.assertEqual(self.req("DELETE", "/api/machines", {"id": "mac-mini"})[0], 200)
        self.assertEqual(self.chat("acme/Tiny")[0], 404)

    def test_pages(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/")
        r = conn.getresponse()
        r.read()
        self.assertEqual((r.status, r.getheader("Location")), (302, "/chat"))
        for page in ("/chat", "/dashboard"):
            status, body, _ = self.req("GET", page)
            self.assertEqual(status, 200)

    def test_page_scripts_are_valid_javascript(self):
        import re
        import shutil
        node = shutil.which("node") or next((p for p in ("/opt/homebrew/opt/node@24/bin/node", "/opt/homebrew/bin/node")
                                              if os.path.exists(p)), None)
        if not node:
            self.skipTest("node not installed")
        for page in ("dashboard.html", "chat.html"):
            html = open(os.path.join(ROOT, page), encoding="utf-8").read()
            script = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
            path = os.path.join(self.tmp.name, page + ".js")
            open(path, "w").write(script)
            r = subprocess.run([node, "--check", path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, page + ": " + r.stderr)


TINY = "mlx-community/Qwen2.5-0.5B-Instruct-4bit"


class SchedCase(ProxyCase):
    # m5: the 8-bit with a drafter (one request at a time) + an always-loaded tiny model; m1: the 4-bit
    machines = {"m5": {"models": [Q8], "loaded": Q8, "single": True, "resident": [TINY]},
                "m1": {"models": [Q4], "loaded": Q4}}
    config = {"default_chain": [Q8, Q4], "categories": {
        "chat": {"models": [Q8, Q4], "priority": "interactive"},
        "quick": {"models": [TINY], "priority": "high"},
        "best": {"models": [Q8], "priority": "normal"},
        "background": {"models": [Q8], "priority": "background"}}}
    extra_env = {"LLM_PROXY_BACKGROUND_IDLE_SECONDS": "1.5", "LLM_PROXY_KEEPALIVE_SECONDS": "1",
                 "LLM_PROXY_BACKGROUND_BUSY_REQUESTS": "1"}

    def run_bg(self, fn, *a, **kw):
        out = {}

        def go():
            out["t_start"] = time.time()
            try:
                out["r"] = fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                out["r"] = e
            out["t_end"] = time.time()
        t = threading.Thread(target=go, daemon=True)
        t.start()
        return t, out

    def queue(self):
        return self.req("GET", "/api/queue")[1]

    def stats(self, **q):
        qs = "&".join(f"{k}={v}" for k, v in q.items())
        return self.req("GET", "/api/stats" + ("?" + qs if qs else ""))[1]


class TestScheduling(SchedCase):
    def test_categories_are_listed_and_route_to_their_models(self):
        ids = [m["id"] for m in self.req("GET", "/v1/models")[1]["data"]]
        for c in ("chat", "quick", "best", "background"):
            self.assertIn(c, ids)
        self.assertEqual(self.chat("quick")[1], f"m5:{TINY}")
        status, text, _, headers = self.chat("chat")
        self.assertEqual((text, headers["X-LocalLLM-Priority"]), (f"m5:{Q8}", "interactive"))

    def test_chat_goes_to_the_next_machine_while_the_single_stream_one_is_busy(self):
        t, out = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        t0 = time.time()
        self.assertEqual(self.chat("chat")[1], f"m1:{Q4}")
        self.assertLess(time.time() - t0, 1.5)
        # the tiny resident model answers at once too, beside the busy main model
        self.assertEqual(self.chat("quick")[1], f"m5:{TINY}")
        t.join(10)
        self.assertEqual(out["r"][1], f"m5:{Q8}")

    def test_second_request_for_a_single_stream_machine_waits_its_turn_instead_of_failing(self):
        t, out = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        status, text, _, headers = self.chat("best")
        t.join(10)
        self.assertEqual((status, text), (200, f"m5:{Q8}"))
        self.assertGreater(int(headers["X-LocalLLM-Queue-Ms"]), 500)

    def test_background_waits_until_the_machine_has_been_idle(self):
        t1, best = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        t2, bg = self.run_bg(self.chat, "background")
        self.wait_for(lambda: any(j["priority"] == "background" and j["state"] == "waiting"
                                  for j in self.queue()["jobs"]), msg="background queued")
        t1.join(10)
        t2.join(15)
        self.assertEqual(bg["r"][1], f"m5:{Q8}")
        self.assertGreaterEqual(bg["t_end"] - best["t_end"], 1.4)  # waited for 1.5 s of idle

    def test_urgent_request_pauses_background_work_only_when_nothing_else_can_take_it(self):
        self.stop_machine("m1")
        self.wait_for(lambda: self.online("m1") is False, msg="m1 offline")
        t, bg = self.run_bg(self.chat, "background", text="SLOW", timeout=60)
        self.wait_for(lambda: any(j["priority"] == "background" and j["state"] == "running"
                                  for j in self.queue()["jobs"]), msg="background running")
        t0 = time.time()
        status, text, _, _ = self.chat("chat")
        self.assertEqual((status, text), (200, f"m5:{Q8}"))
        self.assertLess(time.time() - t0, 1.5)  # did not wait for the 2 s background reply
        t.join(30)
        self.assertEqual(bg["r"][0], 200)
        self.assertEqual(bg["r"][1], f"m5:{Q8}")  # started over later and finished
        self.wait_for(lambda: self.stats()["kpis"]["preempted"] == 1, msg="preemption logged")

    def test_waiting_stream_gets_keepalives_and_then_the_reply(self):
        self.mode("m5", delay=4)
        t, _ = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(
            {"model": "background", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
            headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        self.assertEqual(r.status, 200)
        raw = r.read()
        self.assertIn(b": queued", raw)
        self.assertIn(b"[DONE]", raw)
        self.assertIn(b"m5", raw)
        t.join(10)


class TestTagsLimitsAndQueue(SchedCase):
    def seen(self, name):
        return self._req(self.ports[name], "GET", "/_hits")[1]["seen"]

    def test_tags_from_header_api_key_or_user_field_and_real_ip_from_forwarded_for(self):
        self.chat(Q8, headers={"Authorization": "Bearer LaptopAgent"})
        self.chat(Q8, headers={"Authorization": "Bearer LaptopAgent", "X-Client": "OpenWebUI"})
        self.chat(Q8, user="nightly-cron")
        self.chat(Q8, headers={"Authorization": "Bearer sk-abcdefghijklmnopqrstuvwxyz123456"})
        self.chat(Q8, headers={"Authorization": "Bearer none", "X-Forwarded-For": "192.168.1.50, 172.17.0.1"})
        self.wait_for(lambda: self.stats()["kpis"]["requests"] == 5, msg="logged")
        st = self.stats(group="tag")
        tags = {r["name"]: r["requests"] for r in st["by_tag"]}
        # no tag at all: named by the caller's IP instead of "untagged"
        self.assertEqual(tags, {"LaptopAgent": 1, "OpenWebUI": 1, "nightly-cron": 1, "key-3456": 1, "192.168.1.50": 1})
        self.assertIn("192.168.1.50", [r["name"] for r in st["by_client"]])
        self.assertIn("LaptopAgent", st["series"]["groups"])
        self.assertEqual(self.seen("m5")[0]["client"], "LaptopAgent")  # passed on to the machine

    def test_a_key_that_looks_like_a_secret_is_never_a_name(self):
        """Put together here, so that no scanner for keys finds them in this file."""
        small, big, uid = "0f8e" * 8, "K7Q2" * 5, "-".join(("0f8e1d2c", "3b4a", "4c5d", "8e9f", "0a1b2c3d4e5f"))
        names = ["home-assistant-living-room-2", "StudioMac2026", "MacBookPro16M3Max", "kitchen.tablet_2", "nightly-backup-2026-12-31", "livingroomtablet2024"]
        for k in (small, big, uid, *names):
            self.chat(Q8, headers={"Authorization": "Bearer " + k})
        self.wait_for(lambda: self.stats()["kpis"]["requests"] == 3 + len(names), msg="logged")
        tags = {r["name"] for r in self.stats(group="tag")["by_tag"]}
        self.assertEqual(tags, {"key-" + k[-4:] for k in (small, big, uid)} | set(names))
        everything = json.dumps([self.state(), self.stats(group="tag")])
        for k in (small, big, uid):
            self.assertNotIn(k, everything)

    def test_tag_limits(self):
        self.req("POST", "/api/tags", {"tag": "cron", "max_in_flight": 1, "max_per_hour": 3})
        t, _ = self.run_bg(self.chat, "best", text="SLOW", headers={"X-Client": "cron"})
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="running")
        status, _, data, _ = self.chat("best", headers={"X-Client": "cron"})
        self.assertEqual((status, data["error"]["code"]), (429, "tag_limit"))
        t.join(10)
        self.assertEqual(self.chat("best", headers={"X-Client": "cron"})[0], 200)
        self.assertEqual(self.chat("best", headers={"X-Client": "cron"})[0], 200)
        status, _, data, _ = self.chat("best", headers={"X-Client": "cron"})
        self.assertEqual((status, data["error"]["code"]), (429, "tag_hourly_limit"))  # 3 per hour used up

    def test_tag_default_priority_and_x_priority_header(self):
        self.req("POST", "/api/tags", {"tag": "batch", "priority": "background"})
        _, _, _, h = self.chat(Q8, headers={"X-Client": "batch"})
        self.assertEqual(h["X-LocalLLM-Priority"], "background")
        _, _, _, h = self.chat(Q8, headers={"X-Client": "batch", "X-Priority": "high"})
        self.assertEqual(h["X-LocalLLM-Priority"], "high")

    def test_queue_view_and_cancel(self):
        t, _ = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="running")
        t2, waiting = self.run_bg(self.chat, "background")
        self.wait_for(lambda: self.queue()["counts"]["waiting"] == 1, msg="waiting")
        job = next(j for j in self.queue()["jobs"] if j["state"] == "waiting")
        self.assertEqual(job["priority"], "background")
        self.assertEqual(self.req("POST", "/api/queue/cancel", {"id": job["id"]})[0], 200)
        t2.join(5)
        self.assertEqual(waiting["r"][0], 503)
        self.assertEqual(waiting["r"][2]["error"]["code"], "cancelled")
        t.join(10)

    def test_circuit_breaker_skips_a_failing_machine(self):
        self.mode("m5", mode="broken")
        for _ in range(3):
            self.chat(Q8)
        m5 = next(m for m in self.state()["machines"] if m["id"] == "m5")
        self.assertGreater(m5["circuit_open_s"], 0)
        self.assertEqual(self.chat("chat")[1], f"m1:{Q4}")  # chat skips m5 straight away

    def test_cost_equivalent_and_load_series(self):
        self.assertEqual(self.req("POST", "/api/price_list", {"name": "Cloud X", "in": 1000000, "out": 2000000})[0], 200)
        self.assertEqual(self.req("POST", "/api/pricing", {"model": Q8, "cloud": "Cloud X"})[0], 200)
        self.req("POST", "/api/compare", {"names": ["Cloud X"]})
        self.chat(Q8)  # fake reports 7 prompt + 3 completion tokens
        self.wait_for(lambda: self.stats()["kpis"]["requests"] == 1, msg="logged")
        st = self.stats(range="1h", group="model")
        self.assertAlmostEqual(st["kpis"]["cost"], 7 * 1 + 3 * 2, places=3)
        self.assertEqual(st["cost"]["compare"][0]["name"], "Cloud X")
        self.assertEqual(sum(st["series"]["tokens_out"]), 3)
        self.assertEqual(len(st["series"]["t"]), 60)

    def test_categories_are_editable(self):
        r = self.req("POST", "/api/categories", {"name": "nightly", "models": [Q4], "priority": "background"})
        self.assertEqual(r[0], 200)
        self.assertEqual(self.chat("nightly")[1], f"m1:{Q4}")
        self.assertEqual(self.state()["categories"]["nightly"]["priority"], 3)
        self.assertEqual(self.req("POST", "/api/categories", {"name": "bad", "models": [], "priority": "high"})[0], 400)
        self.req("DELETE", "/api/categories", {"name": "nightly"})
        self.assertEqual(self.chat("nightly")[0], 404)


class TestConfigCategoriesLater(ProxyCase):
    def restart_with(self, cfg_update):
        self.proxy.terminate()
        self.proxy.wait(10)
        path = self.env["LLM_PROXY_CONFIG"]
        cfg = json.load(open(path))
        cfg.update(cfg_update)
        with open(path, "w") as f:
            json.dump(cfg, f)
        self.proxy = subprocess.Popen([PY, self.program], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"), msg="proxy up again")

    def test_a_category_added_to_config_later_appears_once_and_stays_deleted(self):
        self.req("POST", "/api/categories", {"name": "best", "models": [Q4], "priority": "normal"})  # dashboard edit
        self.restart_with({"categories": {"translate": {"models": [Q4], "priority": "high"},
                                          "best": {"models": [Q8], "priority": "normal"}}})
        cats = self.state()["categories"]
        self.assertEqual(cats["translate"]["priority"], 1)
        self.assertEqual(cats["best"]["models"], [Q4])  # the dashboard's edit is kept
        self.req("DELETE", "/api/categories", {"name": "translate"})
        self.restart_with({})
        self.assertNotIn("translate", self.state()["categories"])  # deleted on the dashboard: stays deleted


class TestSchedulerWeightsAndEstimates(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, ROOT)
        import scheduler
        self.S = scheduler
        self.sched = scheduler.Scheduler(lambda slot: 1, bg_idle=0)
        self.slot = ("m5", "main")

    def job(self, priority, waited, weight=1.0):
        j = self.sched.new_job(priority, weight=weight)
        j.created = time.time() - waited
        j.candidates = [self.slot]
        return j

    def test_double_weight_client_goes_first_after_half_the_wait(self):
        normal = self.job(self.S.NORMAL, 100)
        double = self.job(self.S.NORMAL, 60, weight=2)  # counts as 120 s
        self.assertIsNone(self.sched.try_acquire(normal, [self.slot]))
        self.assertEqual(self.sched.try_acquire(double, [self.slot]), self.slot)

    def test_weight_never_beats_a_more_urgent_priority(self):
        chat = self.job(self.S.INTERACTIVE, 0)
        heavy = self.job(self.S.NORMAL, 600, weight=10)
        self.assertIsNone(self.sched.try_acquire(heavy, [self.slot]))
        self.assertEqual(self.sched.try_acquire(chat, [self.slot]), self.slot)

    def test_double_weight_background_ages_twice_as_fast(self):
        bg = self.job(self.S.BACKGROUND, 300, weight=2)
        self.assertEqual(self.sched.effective(bg, time.time()), self.S.NORMAL)

    def test_estimate_counts_the_running_request_and_those_ahead(self):
        self.sched.service[self.slot].extend([30, 30, 30])
        running = self.job(self.S.NORMAL, 0)
        self.sched.try_acquire(running, [self.slot])
        first = self.job(self.S.NORMAL, 20)
        second = self.job(self.S.NORMAL, 10)
        e = self.sched.estimate(second)
        self.assertEqual((e["ahead"], e["running"]), (1, 1))
        self.assertAlmostEqual(e["est_wait_s"], 60, delta=2)  # ~30 s left + 30 s for the one ahead
        self.assertEqual(self.sched.estimate(first)["ahead"], 0)


class TestBackgroundAging(unittest.TestCase):
    """Scheduler unit tests: background priority rises after 5 min in line and ranks as "best" at 10 min."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import scheduler
        self.S = scheduler
        self.sched = scheduler.Scheduler(lambda slot: 1, bg_idle=60, age_start=300, age_full=600)
        self.slot = ("m5", "main")
        self.sched.main_idle_since["m5"] = time.time()  # the machine was busy a moment ago

    def job(self, priority, waited):
        j = self.sched.new_job(priority)
        j.created = time.time() - waited
        j.candidates = [self.slot]
        return j

    def test_effective_priority_curve(self):
        now = time.time()
        for waited, expected in ((0, 3), (299, 3), (450, 2.5), (600, 2), (3600, 2)):
            j = self.job(self.S.BACKGROUND, 0)
            j.created = now - waited
            self.assertAlmostEqual(self.sched.effective(j, now), expected, places=2, msg=f"waited {waited}")
        best = self.job(self.S.NORMAL, 3600)
        self.assertEqual(self.sched.effective(best, now), self.S.NORMAL)  # only background ages
        off = self.S.Scheduler(lambda slot: 1, 60, age_start=300, age_full=0)
        self.assertEqual(off.effective(self.job(self.S.BACKGROUND, 3600), now), self.S.BACKGROUND)

    def test_background_after_10_min_goes_before_best_after_1_min_and_skips_the_idle_rule(self):
        bg = self.job(self.S.BACKGROUND, 610)
        best = self.job(self.S.NORMAL, 60)
        self.assertIsNone(self.sched.try_acquire(best, [self.slot]))  # the aged background job is ahead
        self.assertEqual(self.sched.try_acquire(bg, [self.slot]), self.slot)  # machine not idle: runs anyway
        self.assertTrue(self.sched.snapshot()[0]["aged"])

    def test_half_aged_background_goes_before_fresh_background_but_after_best(self):
        self.sched.main_idle_since["m5"] = time.time() - 120  # idle long enough for background work
        fresh = self.job(self.S.BACKGROUND, 0)
        half = self.job(self.S.BACKGROUND, 450)
        self.assertIsNone(self.sched.try_acquire(fresh, [self.slot]))
        best = self.job(self.S.NORMAL, 0)
        self.assertIsNone(self.sched.try_acquire(half, [self.slot]))
        self.assertEqual(self.sched.try_acquire(best, [self.slot]), self.slot)

    def test_aged_background_is_not_paused_for_urgent_requests(self):
        bg = self.job(self.S.BACKGROUND, 610)
        self.assertEqual(self.sched.try_acquire(bg, [self.slot]), self.slot)
        chat = self.job(self.S.INTERACTIVE, 0)
        self.assertFalse(self.sched.maybe_preempt(chat, [self.slot]))
        self.assertFalse(bg.preempt.is_set())
        young = self.S.Scheduler(lambda slot: 1, 0, age_start=300, age_full=600)
        y = young.new_job(self.S.BACKGROUND)
        self.assertEqual(young.try_acquire(y, [self.slot]), self.slot)
        self.assertTrue(young.maybe_preempt(young.new_job(self.S.INTERACTIVE), [self.slot]))  # not aged: paused


class TestWeightsQueueInfoAndThinking(SchedCase):
    def test_weight_suffix_is_stripped_from_the_tag_and_untagged_callers_count_half(self):
        _, _, _, h = self.chat(Q8, headers={"Authorization": "Bearer StudioMac-2x"})
        self.assertEqual(h["X-LocalLLM-Weight"], "2")
        _, _, _, h = self.chat(Q8, headers={"X-Client": "Pi-0.5x"})
        self.assertEqual(h["X-LocalLLM-Weight"], "0.5")
        _, _, _, h = self.chat(Q8)
        self.assertEqual(h["X-LocalLLM-Weight"], "0.5")  # no tag
        self.req("POST", "/api/tags", {"tag": "WinPC", "weight": 3})
        _, _, _, h = self.chat(Q8, headers={"Authorization": "Bearer WinPC"})
        self.assertEqual(h["X-LocalLLM-Weight"], "3")
        self.wait_for(lambda: self.stats()["kpis"]["requests"] == 4, msg="logged")
        tags = {r["name"] for r in self.stats(group="tag")["by_tag"]}
        self.assertEqual(tags, {"StudioMac", "Pi", "127.0.0.1", "WinPC"})
        self.assertEqual(self.seen_clients(), ["StudioMac", "Pi", "127.0.0.1", "WinPC"])

    def seen_clients(self):
        return [x["client"] for x in self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"]]

    def test_waiting_request_learns_its_place_in_line(self):
        t, _ = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        t2, second = self.run_bg(self.chat, "best", headers={"X-Client": "second"})
        self.wait_for(lambda: self.queue()["counts"]["waiting"] == 1, msg="second waiting")
        mine = self.req("GET", "/v1/queue", headers={"X-Client": "second"})[1]
        self.assertEqual(mine["you"]["tag"], "second")
        self.assertEqual(len(mine["requests"]), 1)
        self.assertEqual(mine["requests"][0]["ahead"], 0)
        self.assertIsNotNone(mine["requests"][0]["est_wait_s"])
        t2.join(15)
        self.wait_for(lambda: self.stats()["kpis"]["queued_requests"] >= 0 and self.stats()["kpis"]["queue_s_total"] >= 1,
                      msg="waiting time counted")
        h = second["r"][3]
        self.assertEqual(h["X-LocalLLM-Queue-Ahead"], "0")
        self.assertIn("X-LocalLLM-Est-Wait-S", h)
        t.join(10)

    def test_waiting_stream_comments_carry_the_estimate(self):
        self.mode("m5", delay=4)
        t, _ = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(
            {"model": "best", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
            headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read().decode()
        self.assertIn("estimated wait:", raw)
        self.assertIn("ahead of you: 0", raw)
        t.join(10)

    def test_thinking_options_a_model_refuses_are_dropped_instead_of_failing(self):
        for mode in ("no_thinking", "no_thinking_422"):
            self.mode("m5", mode=mode)
            status, text, _, h = self.chat(Q8, reasoning_effort="high",
                                           chat_template_kwargs={"enable_thinking": True, "foo": 1})
            self.assertEqual((status, text), (200, f"m5:{Q8}"), mode)
            self.assertIn("thinking options ignored", h["X-LocalLLM-Note"])
            sent = self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"][-1]["keys"]
            self.assertNotIn("reasoning_effort", sent)
        self.mode("m5", mode="ok")
        status, _, _, h = self.chat(Q8, reasoning_effort="high")
        self.assertEqual(status, 200)
        self.assertNotIn("X-LocalLLM-Note", h)  # a model that accepts them keeps them

    def efforts_seen(self, name="m5"):
        return self._req(self.ports[name], "GET", "/_hits")[1].get("efforts_seen", [])

    def test_reasoning_level_the_model_rejects_is_retried_with_the_nearest_one_it_named(self):
        self.mode("m5", mode="efforts")
        status, text, _, h = self.chat(Q8, reasoning_effort="high")  # OpenCode's "high"
        self.assertEqual((status, text), (200, f"m5:{Q8}"))
        self.assertEqual(self.efforts_seen()[-1], "xhigh")
        self.assertIn("high -> xhigh", h["X-LocalLLM-Note"])
        self.assertTrue(self.online("m5"))  # not counted as a machine failure
        hits = self._req(self.ports["m5"], "GET", "/_hits")[1]["hits"]
        self.chat(Q8, reasoning_effort="high")  # learned: sent as xhigh straight away
        self.assertEqual(self._req(self.ports["m5"], "GET", "/_hits")[1]["hits"], hits + 1)

    def test_levels_a_machine_advertises_are_used_before_sending(self):
        self.mode("m5", mode="efforts_advertised")
        self.wait_for(lambda: self.req("GET", "/api/state")[0] == 200 and self._req(self.ports["m5"], "GET", "/admin/info")[1]["models"][0].get("reasoning_efforts"), msg="advertised")
        time.sleep(1.2)  # next health check picks it up
        hits = self._req(self.ports["m5"], "GET", "/_hits")[1]["hits"]
        status, _, _, h = self.chat(Q8, reasoning={"effort": "minimal"})
        self.assertEqual(status, 200)
        self.assertEqual(self._req(self.ports["m5"], "GET", "/_hits")[1]["hits"], hits + 1)  # no failed first try
        self.assertIn("minimal -> low", h["X-LocalLLM-Note"])
        # ...and shown to apps in /v1/models, in the field names they read (OpenRouter, Ollama / LM Studio)
        m = {x["id"]: x for x in self.req("GET", "/v1/models")[1]["data"]}[Q8]
        self.assertEqual(m["reasoning_efforts"], ["xhigh", "medium", "low"])
        self.assertEqual(m["reasoning"]["supported_efforts"], ["xhigh", "medium", "low", "none"])
        self.assertIn("thinking", m["capabilities"])
        self.assertIn("reasoning", m["supported_parameters"])
        status, one, _ = self.req("GET", "/v1/models/" + Q8)
        self.assertEqual((status, one["reasoning"]["default_effort"]), (200, "xhigh"))
        self.assertEqual(self.req("GET", "/v1/models/no/such")[0], 404)

    def test_a_level_with_thinking_off_turns_thinking_on(self):
        # Templates such as Qwen4's fail "low" + enable_thinking=false: the level wins.
        self.mode("m5", mode="efforts_advertised")
        time.sleep(1.2)
        status, _, _, _ = self.chat(Q8, reasoning_effort="low", enable_thinking=False)
        self.assertEqual(status, 200)
        self.assertEqual(self.efforts_seen()[-1], "low")
        # the dashboard's recent requests show the level each request ran with
        recent = lambda: self.req("GET", "/api/stats")[1]["recent"]
        self.wait_for(lambda: recent() and recent()[0].get("thinking") == "low", msg="thinking logged")
        self.chat(Q8)
        self.wait_for(lambda: recent()[0].get("thinking") == "default", msg="default logged")

    def test_other_bad_requests_still_fail(self):
        self.mode("m5", mode="bad_request")
        self.mode("m1", mode="bad_request")
        self.assertEqual(self.chat(Q8, reasoning_effort="high")[0], 400)  # dropped once, then the real error
        self.assertEqual(self.chat(Q8)[0], 400)


class TestAdminKeyApprovalsAndOverrides(SchedCase):
    config = dict(SchedCase.config, strip_tools_models=[TINY])
    extra_env = dict(SchedCase.extra_env, LLM_PROXY_ADMIN_KEY="admin-secret-123")
    ADMIN = {"X-Admin-Key": "admin-secret-123"}

    def state(self):
        return self.req("GET", "/api/state", headers=self.ADMIN)[1]  # signed out, it is a reduced view

    def test_signed_out_state_hides_clients_and_addresses(self):
        self.chat(Q8, headers={"Authorization": "Bearer some-client-key-1234"})
        v = self.req("GET", "/api/state")[1]
        for k in ("keys", "tags", "overrides", "alerts"):
            self.assertNotIn(k, v)
        self.assertNotIn("url", v["machines"][0])
        self.assertIn("keys", self.state())

    def weight(self, headers):
        return self.chat(Q8, headers=headers)[3]["X-LocalLLM-Weight"]

    def test_settings_are_read_only_without_the_admin_key(self):
        self.assertEqual(self.req("POST", "/api/tags", {"tag": "x", "priority": "high"})[0], 401)
        st = self.req("GET", "/api/state")[1]
        self.assertEqual(st["auth"], {"admin_key_set": True, "admin": False, "low_weight": 0.5})
        self.assertEqual(self.req("POST", "/api/tags", {"tag": "x"}, headers=self.ADMIN)[0], 200)
        self.assertEqual(self.req("POST", "/api/login", {"key": "nope"})[0], 401)
        status, _, h = self.req("POST", "/api/login", {"key": "admin-secret-123"})
        self.assertEqual(status, 200)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertTrue(self.req("GET", "/api/state", headers={"Cookie": cookie})[1]["auth"]["admin"])
        self.assertEqual(self.req("POST", "/api/tags", {"tag": "y"}, headers={"Cookie": cookie})[0], 200)
        self.assertEqual(self.req("POST", "/api/tags", {"tag": "z"}, headers={"Cookie": "llmproxy_admin=forged"})[0], 401)

    def test_unapproved_keys_are_low_priority_until_the_admin_approves_them(self):
        self.assertEqual(self.weight({"Authorization": "Bearer StudioMac-2x"}), "0.5")
        pending = self.state()["keys"]["pending"]
        self.assertEqual([(p["name"], p["kind"], p["asks_weight"]) for p in pending], [("StudioMac", "key", 2.0)])
        self.assertNotIn("StudioMac-2x", json.dumps(self.state()))  # the key itself is never shown
        self.assertEqual(self.req("POST", "/api/keys/approve", {"id": pending[0]["id"]}, headers=self.ADMIN)[0], 200)
        self.assertEqual(self.weight({"Authorization": "Bearer StudioMac-2x"}), "2")
        self.assertEqual(self.weight({"Authorization": "Bearer StudioMac-9x"}), "0.5")  # a new key: not approved
        self.assertEqual(self.weight({"X-Client": "StudioMac"}), "0.5")  # the name alone isn't the key
        # header-only clients can be approved by name
        self.weight({"X-Client": "sandbox-agent"})
        p = next(p for p in self.state()["keys"]["pending"] if p["name"] == "sandbox-agent")
        self.assertEqual(p["kind"], "name")
        self.req("POST", "/api/keys/approve", {"id": p["id"], "name": "Sandbox"}, headers=self.ADMIN)
        _, _, _, h = self.chat(Q8, headers={"X-Client": "sandbox-agent"})
        self.assertEqual(h["X-LocalLLM-Weight"], "1")
        # revoke -> low again
        a = next(a for a in self.state()["keys"]["approved"] if a["name"] == "StudioMac")
        self.req("DELETE", "/api/keys", {"id": a["id"]}, headers=self.ADMIN)
        self.assertEqual(self.weight({"Authorization": "Bearer StudioMac-2x"}), "0.5")

    def test_created_keys_are_approved_and_shown_by_name(self):
        r = self.req("POST", "/api/keys/create", {"name": "WinPC", "weight": 3}, headers=self.ADMIN)[1]
        self.assertTrue(r["key"].startswith("llm_"))
        self.assertEqual(self.weight({"Authorization": "Bearer " + r["key"]}), "3")
        self.wait_for(lambda: self.stats()["kpis"]["requests"] == 1, msg="logged")
        admin_view = self.req("GET", "/api/stats?group=tag", headers=self.ADMIN)[1]
        self.assertEqual([t["name"] for t in admin_view["by_tag"]], ["WinPC"])
        self.assertEqual(self.stats(group="tag")["by_tag"], [])   # signed out: who the clients are stays hidden

    def test_the_admin_browser_counts_as_approved(self):
        self.assertEqual(self.weight(dict(self.ADMIN, **{"X-Client": "proxy-chat-page"})), "1")

    def test_paused_client_waits_until_the_override_ends(self):
        self.req("POST", "/api/overrides", {"tag": "batch", "mode": "pause", "minutes": 5}, headers=self.ADMIN)
        t, out = self.run_bg(self.chat, Q8, headers={"X-Client": "batch"})
        self.wait_for(lambda: any(j["override"] == "pause" for j in self.queue()["jobs"]), msg="held")
        time.sleep(1)
        self.assertNotIn("r", out)
        self.assertEqual(self.state()["overrides"][0]["mode"], "pause")
        self.req("DELETE", "/api/overrides", {"tag": "batch"}, headers=self.ADMIN)
        t.join(10)
        self.assertEqual(out["r"][0], 200)

    def test_boosted_client_pauses_background_work_and_others_are_throttled(self):
        self.stop_machine("m1")
        self.wait_for(lambda: self.online("m1") is False, msg="m1 offline")
        self.req("POST", "/api/overrides", {"tag": "me", "mode": "boost", "minutes": 5, "others": True},
                 headers=self.ADMIN)
        self.assertEqual({o["tag"] for o in self.state()["overrides"]}, {"me", "*"})
        t, bg = self.run_bg(self.chat, "background", text="SLOW", timeout=60)
        self.wait_for(lambda: any(j["state"] == "running" for j in self.queue()["jobs"]), msg="background running")
        t0 = time.time()
        status, _, _, h = self.chat("best", headers={"X-Client": "me"})  # "best" is normal, but boosted
        self.assertEqual(status, 200)
        self.assertLess(time.time() - t0, 1.5)
        t.join(30)
        self.assertEqual(bg["r"][0], 200)

    def test_tools_are_removed_for_models_too_small_to_use_them(self):
        tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}]
        status, _, _, h = self.chat("quick", headers=self.ADMIN, tools=tools, tool_choice="auto")
        self.assertEqual(status, 200)
        self.assertIn("tools removed", h["X-LocalLLM-Note"])
        sent = self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"][-1]["keys"]
        self.assertNotIn("tools", sent)
        self.chat(Q8, headers=self.ADMIN, tools=tools)
        self.assertIn("tools", self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"][-1]["keys"])


class TestWarmConversations(unittest.TestCase):
    """Scheduler: a long request whose conversation a machine just served tends to go first there."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import scheduler
        self.S = scheduler
        self.sched = scheduler.Scheduler(lambda slot: 1, bg_idle=0, cache_affinity=60, cache_conversations=2,
                                         cache_min_tokens=8000)
        self.slot = ("m5", "main")

    def job(self, priority, waited, conv, tokens=20000):
        j = self.sched.new_job(priority, conv=conv, prompt_est=tokens)
        j.created = time.time() - waited
        j.candidates = [self.slot]
        return j

    def serve(self, conv):
        j = self.job(self.S.NORMAL, 0, conv)
        self.assertEqual(self.sched.try_acquire(j, [self.slot]), self.slot)
        self.sched.served(j, "m5")
        self.sched.finish(j)

    def test_warm_conversation_goes_before_a_cold_one_that_waited_a_bit_longer(self):
        self.serve("A")
        warm, cold = self.job(self.S.NORMAL, 30, "A"), self.job(self.S.NORMAL, 60, "B")
        self.assertIsNone(self.sched.try_acquire(cold, [self.slot]))
        self.assertEqual(self.sched.try_acquire(warm, [self.slot]), self.slot)

    def test_but_not_before_one_that_waited_much_longer_or_is_more_urgent(self):
        self.serve("A")
        warm, cold = self.job(self.S.NORMAL, 30, "A"), self.job(self.S.NORMAL, 100, "B")
        self.assertIsNone(self.sched.try_acquire(warm, [self.slot]))
        self.assertEqual(self.sched.try_acquire(cold, [self.slot]), self.slot)
        self.sched.finish(cold)
        warm2, chat = self.job(self.S.NORMAL, 300, "A"), self.job(self.S.INTERACTIVE, 0, "C")
        self.assertIsNone(self.sched.try_acquire(warm2, [self.slot]))
        self.assertEqual(self.sched.try_acquire(chat, [self.slot]), self.slot)

    def test_short_prompts_and_forgotten_caches_get_no_bonus(self):
        self.serve("A")
        short, cold = self.job(self.S.NORMAL, 30, "A", tokens=500), self.job(self.S.NORMAL, 60, "B")
        self.assertFalse(self.sched.is_warm(short, "m5"))
        self.assertTrue(self.sched.is_warm(self.job(self.S.NORMAL, 0, "A"), "m5"))
        self.sched.forget("m5")
        self.assertFalse(self.sched.is_warm(self.job(self.S.NORMAL, 0, "A"), "m5"))

    def test_only_the_last_few_conversations_count_as_warm(self):
        for c in ("A", "B", "C"):
            self.serve(c)
        self.assertEqual(list(self.sched.warm["m5"]), ["B", "C"])


class TestWarmConversationsThroughProxy(ProxyCase):
    extra_env = {"LLM_PROXY_PREFER_LOADED": "0"}  # strict machine order for the 4-bit: m5, then m1

    def stats(self):
        return self.req("GET", "/api/stats")[1]

    def turn(self, conv, n):
        long_doc = ("lorem ipsum dolor sit amet " * 1600)  # ~43k characters: a long agent prompt
        msgs = [{"role": "system", "content": f"agent {conv}"}, {"role": "user", "content": long_doc}]
        for i in range(n):
            msgs += [{"role": "assistant", "content": f"step {i}"}, {"role": "user", "content": f"go on {i}"}]
        return self.chat(Q4, messages=msgs)

    def test_next_turn_goes_back_to_the_machine_that_has_the_conversation_cached(self):
        self.mode("m5", mode="busy")
        self.assertEqual(self.turn("A", 0)[1], f"m1:{Q4}")  # m5 refused: served (and cached) on m1
        self.mode("m5", mode="ok")
        self.assertEqual(self.turn("A", 1)[1], f"m1:{Q4}")  # next turn: back to m1, though m5 comes first
        self.assertEqual(self.turn("B", 0)[1], f"m5:{Q4}")  # another conversation: the usual order

    def test_cache_reuse_is_counted(self):
        self.mode("m5", cached=5)
        self.chat(Q8)
        self.wait_for(lambda: self.stats()["kpis"]["cache_pct"] is not None, msg="logged")
        self.assertAlmostEqual(self.stats()["kpis"]["cache_pct"], 71.4, places=1)


class TestDynamicBackgroundWait(unittest.TestCase):
    """The idle time background work waits for follows how much other work the machine had recently."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import scheduler
        self.S = scheduler
        self.sched = scheduler.Scheduler(lambda slot: 1, bg_idle=60, activity_window=300, busy_requests=4)
        self.slot = ("m5", "main")

    def run_one(self, priority):
        j = self.sched.new_job(priority)
        self.assertEqual(self.sched.try_acquire(j, [self.slot]), self.slot)
        self.sched.finish(j)

    def test_wait_grows_with_recent_requests_and_forgets_old_ones(self):
        self.assertEqual(self.sched.bg_wait("m5"), 0)  # nobody used it: background starts at once
        self.run_one(self.S.NORMAL)
        self.assertEqual(self.sched.bg_wait("m5"), 15)
        for _ in range(5):
            self.run_one(self.S.INTERACTIVE)
        self.assertEqual(self.sched.bg_wait("m5"), 60)  # capped at bg_idle
        self.assertEqual(self.sched.bg_wait("m5", time.time() + 301), 0)  # 5 min later: forgotten

    def test_background_work_does_not_make_background_wait(self):
        self.run_one(self.S.BACKGROUND)
        self.assertEqual(self.sched.bg_wait("m5"), 0)

    def test_background_starts_right_after_a_lone_request_once_its_short_wait_is_over(self):
        self.run_one(self.S.NORMAL)
        bg = self.sched.new_job(self.S.BACKGROUND)
        self.assertIsNone(self.sched.try_acquire(bg, [self.slot]))  # 15 s not over yet
        self.sched.main_idle_since["m5"] = time.time() - 16
        self.assertEqual(self.sched.try_acquire(bg, [self.slot]), self.slot)  # not the full 60 s

    def test_busy_requests_0_keeps_the_fixed_wait(self):
        fixed = self.S.Scheduler(lambda slot: 1, bg_idle=60, busy_requests=0)
        self.assertEqual(fixed.bg_wait("m5"), 60)

    def test_outside_work_counts_at_most_twice_a_minute(self):
        for _ in range(10):
            self.sched.note_activity("m5")
        self.assertEqual(self.sched.bg_wait("m5"), 15)


class TestBackgroundAgingThroughProxy(SchedCase):
    # Idle rule 30 s, aging 0.5 s -> 1 s: an aged background request must not wait the 30 s.
    extra_env = {"LLM_PROXY_BACKGROUND_IDLE_SECONDS": "30", "LLM_PROXY_KEEPALIVE_SECONDS": "1",
                 "LLM_PROXY_BACKGROUND_AGING_START": "0.5", "LLM_PROXY_BACKGROUND_AGING_FULL": "1",
                 "LLM_PROXY_BACKGROUND_BUSY_REQUESTS": "1"}

    def test_aged_background_request_runs_without_waiting_for_an_idle_machine(self):
        t1, best = self.run_bg(self.chat, "best", text="SLOW")
        self.wait_for(lambda: self.queue()["counts"]["running"] == 1, msg="best running")
        t2, bg = self.run_bg(self.chat, "background", timeout=30)
        self.wait_for(lambda: any(j["priority"] == "background" and j["aged"] for j in self.queue()["jobs"]),
                      msg="background aged")
        t1.join(10)
        t2.join(20)
        self.assertEqual(bg["r"][1], f"m5:{Q8}")
        self.assertLess(bg["t_end"] - best["t_end"], 5)
        self.assertEqual(self.state()["settings"]["background_aging_full"], 1)
        self.assertEqual(next(m for m in self.state()["machines"] if m["id"] == "m5")["background_wait_s"], 30)


if __name__ == "__main__":
    unittest.main()
