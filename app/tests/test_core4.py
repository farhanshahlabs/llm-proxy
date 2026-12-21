"""End-to-end tests for the 4.0 core changes: security (no key forwarding, trusted proxies), health-check tolerance,
learning a machine's real capacity, routing images and long prompts, richer /v1/models, queue-status lines,
keep-alives before the first byte, the queue-timeout answer, and /metrics."""
import http.client
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

VL = "org/model-vl"   # the fake reports models ending in -vl as able to read images
IMG = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 4000}}


class TestSecurity(ProxyCase):
    def test_client_keys_are_never_forwarded_and_machines_get_their_own(self):
        self.chat(Q8, headers={"Authorization": "Bearer llm_client-secret-key"})
        self.assertIsNone(self.seen("m5")[-1]["auth"])
        # a machine with its own key gets that one (set in config.json or on the dashboard)
        self.req("POST", "/api/machines/settings", {"id": "m5", "concurrency": 0, "api_key": "machine-key-1"})
        self.chat(Q8, headers={"Authorization": "Bearer llm_client-secret-key"})
        self.assertEqual(self.seen("m5")[-1]["auth"], "Bearer machine-key-1")
        self.assertNotIn("machine-key-1", json.dumps(self.state()))

    def test_x_forwarded_for_is_believed_only_from_trusted_proxies(self):
        self.chat(Q8, headers={"Authorization": "Bearer none", "X-Forwarded-For": "203.0.113.9"})
        # the test client connects from 127.0.0.1, which is trusted by default
        self.assertEqual(self.seen("m5")[-1]["xff"], "203.0.113.9")

    def seen(self, name):
        return self._req(self.ports[name], "GET", "/_hits")[1]["seen"]


class TestUntrustedForwarding(ProxyCase):
    extra_env = {"LLM_PROXY_TRUSTED_PROXIES": "10.255.255.0/24"}

    def test_spoofed_forwarded_for_is_ignored(self):
        self.chat(Q8, headers={"Authorization": "Bearer none", "X-Forwarded-For": "203.0.113.9"})
        seen = self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"]
        self.assertEqual(seen[-1]["xff"], "127.0.0.1")


class TestHealthAndCapacity(ProxyCase):
    extra_env = {"LLM_PROXY_HEALTH_TIMEOUT": "0.5", "LLM_PROXY_HEALTH_MISSES": "3"}

    def m(self, name):
        return next(m for m in self.state()["machines"] if m["id"] == name)

    def test_a_slow_health_check_does_not_mark_a_busy_machine_offline(self):
        self.mode("m5", info_delay=0.8)   # slower than the 0.5 s health timeout
        time.sleep(1.5)                   # two checks: still within the 3 misses
        self.assertTrue(self.m("m5")["online"])
        self.assertIn("slow health check", self.m("m5")["error"] or "")
        time.sleep(3)                     # more misses in a row: now it counts as offline
        self.assertFalse(self.m("m5")["online"])
        self.mode("m5", info_delay=0)
        self.wait_for(lambda: self.m("m5")["online"], msg="back online")

    def test_a_machine_that_says_busy_gets_fewer_requests_for_a_while(self):
        self.mode("m1", mode="overloaded")
        self.req("POST", "/api/routes", {"model": Q4, "order": ["m1", "m5"]})
        self.chat(Q4)  # m1 answers 429 although the proxy thought it had room for 2
        self.assertEqual(self.m("m1")["capacity"], 1)


class TestRouting(ProxyCase):
    machines = {"m5": {"models": [Q8, VL], "loaded": Q8}, "m1": {"models": [Q8], "loaded": Q8}}
    config = {"routes": {Q8: ["m1", "m5"]}, "default_chain": [Q8],
              "categories": {"chat": {"models": [Q8, VL], "priority": "interactive", "allow_switch": True}}}

    def test_image_requests_skip_text_only_models(self):
        body_msgs = [{"role": "user", "content": [{"type": "text", "text": "what is this"}, IMG]}]
        status, text, _, _ = self.chat("chat", messages=body_msgs)
        self.assertEqual((status, text), (200, f"m5:{VL}"))

    def test_image_request_with_no_vision_model_gets_a_clear_error_at_once(self):
        msgs = [{"role": "user", "content": [IMG]}]
        status, _, data, _ = self.chat(Q8, messages=msgs)
        self.assertEqual((status, data["error"]["code"]), (400, "images_not_supported"))

    def test_long_prompts_wait_for_a_machine_whose_context_fits(self):
        self.mode("m1", context=1000)
        self.mode("m5", context=200000)
        self.wait_for(lambda: self.state()["machines"][0]["online"], msg="checked")
        time.sleep(1)
        self.assertEqual(self.chat(Q8, text="short")[1], f"m1:{Q8}")       # m1 is first in the order
        self.assertEqual(self.chat(Q8, text="word " * 4000)[1], f"m5:{Q8}")  # ~5k tokens: only m5 fits

    def test_models_list_says_context_vision_and_priority(self):
        self.mode("m5", context=147456)
        time.sleep(1.2)
        data = {m["id"]: m for m in self.req("GET", "/v1/models")[1]["data"]}
        self.assertEqual(data[Q8]["context_length"], 147456)
        self.assertTrue(data[VL]["vision"])
        self.assertEqual(data["chat"]["priority"], "interactive")
        self.assertTrue(data["chat"]["vision"])


class TestStreamsAndQueue(ProxyCase):
    machines = {"m5": {"models": [Q8], "loaded": Q8, "single": True}}
    config = {"default_chain": [Q8]}
    extra_env = {"LLM_PROXY_KEEPALIVE_SECONDS": "0.5", "LLM_PROXY_QUEUE_MAX_WAIT": "2"}

    def raw_stream(self, headers=None, text="hi"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        body = json.dumps({"model": Q8, "stream": True, "messages": [{"role": "user", "content": text}]})
        c.request("POST", "/v1/chat/completions", body=body, headers=dict({"Content-Type": "application/json"},
                                                                           **(headers or {})))
        r = c.getresponse()
        return r.status, r.read().decode(), dict(r.getheaders())

    def test_keepalives_flow_while_the_machine_reads_the_prompt(self):
        self.mode("m5", first_byte=2)
        status, data, _ = self.raw_stream(headers={"X-LocalLLM-Status": "reasoning"})
        self.assertEqual(status, 200)
        self.assertIn(": working", data)
        self.assertIn("Reading your prompt", data)     # as a reasoning chunk, for apps that show it
        self.assertIn('"content": "m5"', data.replace('":"', '": "'))
        self.assertIn("[DONE]", data)

    def test_queue_timeout_tells_clients_not_to_retry_at_once(self):
        self.mode("m5", mode="slow")
        import threading
        t = threading.Thread(target=lambda: self.chat(Q8, text="SLOW", timeout=30))
        self.mode("m5", mode="ok", delay=6)
        t.start()
        time.sleep(0.5)
        status, _, data, headers = self.chat(Q8)   # waits in line behind the slow one, gives up after 2 s
        t.join()
        self.assertEqual(status, 503)
        self.assertEqual(data["error"]["code"], "queue_timeout")
        self.assertEqual(headers.get("x-should-retry"), "false")
        self.assertIn("Retry-After", headers)


class TestMetrics(ProxyCase):
    def test_prometheus_metrics(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/metrics")
        r = c.getresponse()
        text = r.read().decode()
        self.assertEqual(r.status, 200)
        self.assertIn('llmproxy_machine_up{machine="m5"} 1', text)
        self.assertIn("llmproxy_queue_waiting 0", text)


if __name__ == "__main__":
    unittest.main()
