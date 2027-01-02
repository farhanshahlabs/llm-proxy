"""A client that hangs up: whoever works for it is told within two seconds, and nobody takes the machine for broken."""
import json
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import certs  # noqa: E402
import watch  # noqa: E402
from test_https_machines import HttpsCase  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402


class Leaving(ProxyCase):
    extra_env = {"LLM_PROXY_BACKGROUND_IDLE_SECONDS": "0"}

    def leave(self, seconds, port=None, model=Q8, wait_for=None, **headers):
        """Ask for something long and hang up after that time (or as soon as the text comes). -> when"""
        body = json.dumps(dict({"model": model, "messages": [{"role": "user", "content": "hi"}]}, stream=headers.pop("stream", False))).encode()
        s = socket.create_connection(("127.0.0.1", port or self.port), timeout=20)
        more = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        s.sendall(f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n{more}Content-Length: {len(body)}\r\n\r\n".encode() + body)
        got = b""
        while wait_for and wait_for not in got:
            got += s.recv(65536)
        if self.begun:
            self.wait_for(self.begun, msg="the machine begins")
        time.sleep(seconds)
        s.close()
        return time.time()

    begun = None

    def ended(self, name="m5"):
        self.wait_for(lambda: self._req(self.ports[name], "GET", "/_hits")[1].get("ended"), timeout=12, msg="the machine stops")
        return self._req(self.ports[name], "GET", "/_hits")[1]["ended"]

    def last(self):
        return self.req("GET", "/api/stats?range=1h")[1]["recent"][0]

    def one(self, what, **kw):
        self.mode("m5", work=8, ended=None, silent=kw.pop("silent", 0))
        before = self.hits("m5")
        self.begun = lambda: self.hits("m5") > before
        left = self.leave(0.5, **kw)
        self.begun = None
        how, when = self.ended()
        self.assertEqual(how, "cut", what)
        self.assertLess(when - left, 2, what)

    def test_the_machine_stops_within_two_seconds(self):
        self.one("not streamed")
        self.one("streamed, before the first word", stream=True, silent=6)
        self.one("streamed, after the first word", stream=True, wait_for=b"word")
        self.one("background work, which is held back until it is complete", **{"X-Priority": "background"})
        self.one("background work, streamed", stream=True, **{"X-Priority": "background"})
        self.wait_for(lambda: self.last()["status"] == "client_gone", msg="the record")
        m = next(m for m in self.state()["machines"] if m["id"] == "m5")
        self.assertTrue(m["online"])                             # it did nothing wrong
        self.assertEqual((m["circuit_open_s"], m["running"], m["in_flight"]), (0, 0, 0))
        self.assertNotIn("stopped answering", json.dumps(self.req("GET", "/api/stats?range=1h")[1]["events"]))
        self.mode("m5", work=0)
        self.assertEqual(self.chat(Q8)[1], f"m5:{Q8}")

    def test_nobody_else_gets_the_request_of_a_client_that_left(self):
        """The 4-bit model is on both machines: the second one must not begin."""
        self.mode("m5", work=8, ended=None)
        self.mode("m1", work=8, ended=None)
        self.leave(0.7, model=Q4)
        time.sleep(2)
        self.assertEqual(self.hits("m5") + self.hits("m1"), 1)

    def test_who_stays_gets_everything(self):
        self.mode("m5", work=3, silent=1)
        st, raw, _ = self.req("POST", "/v1/chat/completions", {"model": Q8, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(st, 200)
        self.assertGreater(raw.count(b"word"), 5)
        self.mode("m5", work=2)
        self.assertEqual(self.chat(Q8)[1], "done")

    def test_hanging_up_right_after_the_last_word_is_a_whole_answer(self):
        """Many programs stop reading at [DONE]. That was a success before, and its tokens count."""
        for _ in range(5):
            self.leave(0, stream=True, wait_for=b"[DONE]")
        time.sleep(1.5)
        for r in self.req("GET", "/api/stats?range=1h")[1]["recent"][:5]:
            self.assertEqual((r["status"], r["completion_tokens"]), ("ok", 3))

    def test_a_second_request_on_the_same_connection(self):
        """The watch ends with its request, and data of the next one that is already there is not a hang-up."""
        body = json.dumps({"model": Q8, "messages": [{"role": "user", "content": "hi"}]}).encode()
        one = f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        s.sendall(one + one)
        got = b""
        while got.count(b"m5:") < 2:
            got += s.recv(65536)
        s.close()
        self.assertEqual(got.count(b"HTTP/1.1 200"), 2)


@unittest.skipUnless(certs.x509, "needs cryptography")
class LeavingEncrypted(HttpsCase):
    leave, begun = Leaving.leave, None

    def test_also_over_https(self):
        certs.make(self.file("good"), by=self.ca)
        self.start_tls("good")
        w = self.wire()
        self.assertTrue(self.add(w)["online"])
        import http.client
        import machinelink

        def tls(method, path, body=None):
            c = http.client.HTTPSConnection("127.0.0.1", self.tls_port, timeout=5, context=machinelink._open_context())
            c.request(method, path, body=json.dumps(body) if body else None)
            out = json.loads(c.getresponse().read())
            c.close()
            return out
        for kw in ({"stream": False}, {"stream": True, "wait_for": b"word"}):
            tls("POST", "/_mode", {"work": 8, "ended": None})
            left = self.leave(0.7, model=Q4, **kw)
            self.wait_for(lambda: tls("GET", "/_hits").get("ended"), timeout=12)
            how, when = tls("GET", "/_hits")["ended"]
            self.assertEqual(how, "cut")
            self.assertLess(when - left, 2)
        self.assertTrue(self.vault()["online"])


class Watching(unittest.TestCase):
    def test_gone(self):
        a, b = socket.socketpair()
        self.assertFalse(watch.gone(a))
        b.sendall(b"x")
        self.assertFalse(watch.gone(a))
        self.assertEqual(a.recv(1), b"x")
        a.settimeout(30)                     # a time limit on the socket must not make the look wait
        t = time.time()
        self.assertFalse(watch.gone(a))
        self.assertLess(time.time() - t, 0.2)
        b.close()
        self.assertTrue(watch.gone(a))
        a.close()
        self.assertTrue(watch.gone(a))

    def test_whoever_comes_late_is_cut_at_once(self):
        a, b = socket.socketpair()
        w, done = watch.Watch(a), []
        b.close()
        self.assertTrue(w.look())
        w.hold(lambda: done.append(1))
        self.assertEqual(done, [1])
        a.close()

    def test_many_at_once(self):
        """300 connections, one thread, and each is told once."""
        pairs, told, all_of_them = [socket.socketpair() for _ in range(300)], [], watch.Watchers()
        for a, _ in pairs:
            w = watch.Watch(a)
            w.hold(lambda: told.append(1))
            all_of_them.add(w)
        n = threading.active_count()
        for _, b in pairs[:200]:
            b.close()
        end = time.time() + 2
        while len(told) < 200 and time.time() < end:
            time.sleep(0.05)
        time.sleep(0.7)
        self.assertEqual(len(told), 200)
        self.assertLessEqual(threading.active_count(), n)
        for a, b in pairs:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
