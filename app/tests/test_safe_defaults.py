"""Safe out of the box: a new install gets an admin key, other web sites can't change settings, large or malformed
requests are refused, and the pages can't load anything from elsewhere."""
import http.client
import json
import os
import socket
import stat
import subprocess
import time
import unittest

from test_proxy import PY, Q8, ROOT, ProxyCase

EVIL = {"Origin": "http://evil.example"}


class SafeCase(ProxyCase):
    machines = {"m1": {"models": [Q8], "loaded": Q8}}
    config = {"default_chain": [Q8]}

    added = 0

    def add_machine(self, headers=None):
        self.added += 1
        return self.req("POST", "/api/machines", {"name": f"x{self.added}", "url": f"http://127.0.0.1:{self.added}"},
                        headers=headers)

    def raw(self, text):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(text.encode())
            data = b""
            while True:
                part = s.recv(65536)
                if not part:
                    return data.decode()
                data += part


class TestFirstStart(SafeCase):
    extra_env = {"LLM_PROXY_OPEN_ADMIN": ""}

    @property
    def key_file(self):
        return os.path.join(self.tmp.name, "data", "admin_key")

    def restart(self, **env):
        self.proxy.terminate()
        self.proxy.wait(10)
        self.proxy = subprocess.Popen([PY, os.path.join(ROOT, "proxy.py")], env=dict(self.env, **env),
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/api/state"), msg="proxy up")

    def test_new_install_gets_a_key_that_stays(self):
        with open(self.key_file) as f:
            key = f.read().strip()
        self.assertGreaterEqual(len(key), 24)
        self.assertEqual(stat.S_IMODE(os.stat(self.key_file).st_mode), 0o600)
        self.assertEqual(self.add_machine()[0], 401)
        self.assertEqual(self.add_machine({"X-Admin-Key": key})[0], 200)
        self.assertNotIn(key, json.dumps(self.state()))
        self.assertEqual(self.chat()[0], 200)  # apps are still served
        self.restart()
        self.assertEqual(self.add_machine({"X-Admin-Key": key})[0], 200)
        self.restart(LLM_PROXY_ADMIN_KEY="my-own-key")  # a configured key replaces it
        self.assertEqual(self.add_machine({"X-Admin-Key": key})[0], 401)
        self.assertEqual(self.add_machine({"X-Admin-Key": "my-own-key"})[0], 200)

    def test_older_open_install_is_not_locked(self):
        os.remove(self.key_file)
        self.wait_for(lambda: os.path.exists(os.path.join(self.tmp.name, "data", "state.json")), msg="state saved")
        self.restart()
        self.assertFalse(os.path.exists(self.key_file))
        self.assertEqual(self.add_machine()[0], 200)


class TestOtherSites(SafeCase):
    def test_settings_refuse_other_sites(self):
        status, body, _ = self.add_machine(EVIL)
        self.assertEqual((status, body["error"]["code"]), (403, "origin_not_allowed"))
        self.assertEqual(self.add_machine({"Origin": "null"})[0], 403)
        self.assertEqual(self.req("DELETE", "/api/machines", {"id": "m1"}, headers=EVIL)[0], 403)
        self.assertEqual([m["id"] for m in self.state()["machines"]], ["m1"])

    def test_own_pages_and_scripts_work(self):
        self.assertEqual(self.add_machine()[0], 200)
        self.assertEqual(self.add_machine({"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)
        # behind an https reverse proxy that changes Host
        self.assertEqual(self.add_machine({"Origin": "https://llm.example", "X-Forwarded-Host": "llm.example"})[0], 200)
        self.assertEqual(self.add_machine({"Origin": "https://llm.example", "Sec-Fetch-Site": "same-origin"})[0], 200)

    def test_only_the_model_api_is_shared(self):
        self.assertEqual(self.req("GET", "/v1/models", headers=EVIL)[2].get("Access-Control-Allow-Origin"), "*")
        for method, path in (("GET", "/api/state"), ("OPTIONS", "/api/machines")):
            self.assertNotIn("Access-Control-Allow-Origin", self.req(method, path, headers=EVIL)[2])


class TestListedSites(SafeCase):
    extra_env = {"LLM_PROXY_CORS_ORIGINS": "https://chat.example.org"}

    def test_only_listed_sites(self):
        ok = {"Origin": "https://chat.example.org"}
        body = {"messages": [{"role": "user", "content": "hi"}]}
        status, _, h = self.req("POST", "/v1/chat/completions", body, headers=ok)
        self.assertEqual((status, h.get("Access-Control-Allow-Origin")), (200, "https://chat.example.org"))
        self.assertEqual(self.req("POST", "/v1/chat/completions", body, headers=EVIL)[0], 403)
        self.assertNotIn("Access-Control-Allow-Origin", self.req("GET", "/v1/models", headers=EVIL)[2])
        self.assertEqual(self.req("POST", "/v1/chat/completions", body)[0], 200)  # not a browser


class TestRequestLimits(SafeCase):
    extra_env = {"LLM_PROXY_MAX_BODY_MB": "1"}

    def test_bad_sizes(self):
        head = "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
        for extra, status in (("Content-Length: 99999999999\r\n", 413), ("Content-Length: -5\r\n", 400),
                              ("Content-Length: abc\r\n", 400), ("Transfer-Encoding: chunked\r\n", 411)):
            t0 = time.time()
            self.assertIn(f" {status} ", self.raw(head + extra + "\r\n").split("\r\n")[0], extra)
            self.assertLess(time.time() - t0, 5)
        big = {"messages": [{"role": "user", "content": "a" * 900_000}]}
        self.assertEqual(self.req("POST", "/v1/chat/completions", big)[0], 200)

    def test_page_headers(self):
        for page in ("/chat", "/dashboard", "/settings"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", page)
            r = conn.getresponse()
            r.read()
            conn.close()
            self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
            self.assertNotIn("Python", r.getheader("Server"))


del ProxyCase, SafeCase


if __name__ == "__main__":
    unittest.main()
