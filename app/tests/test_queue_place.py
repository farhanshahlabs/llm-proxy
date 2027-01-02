"""Whatever goes wrong with one request, its place in the queue is given back and the next one is served."""
import http.client
import json
import os
import socket
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_proxy import HERE, Q8, ProxyCase  # noqa: E402


class QueueCase(ProxyCase):
    machines = {"m1": {"models": [Q8], "loaded": Q8, "single": True}}   # one request at a time: a lost place blocks all
    config = {"default_chain": [Q8]}

    def queue(self):
        return self.req("GET", "/api/queue")[1]["counts"]

    def assertStillServes(self, why):
        self.wait_for(lambda: self.queue()["running"] == self.queue()["waiting"] == 0, timeout=5, msg=f"empty queue after {why}")
        self.assertEqual(self.chat(timeout=8)[:2], (200, f"m1:{Q8}"), why)

    def raw_post(self, path, headers=b"", body=None):
        """Bytes on the wire, as no polite client would send them. -> everything the proxy answered."""
        body = json.dumps(body or {"messages": [{"role": "user", "content": "hi"}]}).encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=8) as s:
            s.sendall(b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nConnection: close\r\n"
                      + headers + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            data = b""
            while True:
                part = s.recv(65536)
                if not part:
                    return data
                data += part


class TestOddRequests(QueueCase):
    def test_letters_outside_ascii_in_the_path(self):
        for path in ("/v1/café".encode(), "/v1/chat/\u5b57".encode(), b"/v1/\xff\xfe", b"/v1/a\x01b"):
            answer = self.raw_post(path)
            self.assertEqual(answer.count(b"HTTP/1.1 "), 1, (path, answer[:400]))   # one answer, not two
            self.assertStillServes(path)
            self.assertTrue(self.online("m1"), path)      # and the machine isn't blamed for it

    def test_a_path_can_not_climb_out_of_v1(self):
        before = self.hits("m1")
        for path in (b"/v1/../admin/unload", b"/v1/%2e%2e/admin/unload", b"/v1/x/%2E./../admin"):
            self.assertIn(b" 404 ", self.raw_post(path).split(b"\r\n")[0], path)
        self.assertEqual(self.hits("m1"), before)

    def test_an_error_after_a_stream_is_an_answer_of_its_own(self):
        """One connection, first a stream that had to wait, then a wrong address."""
        self.mode("m1", delay=4.5)
        slow = threading.Thread(target=self.chat, kwargs={"text": "SLOW"})
        slow.start()
        self.wait_for(lambda: self.queue()["running"] == 1, msg="the first one runs")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("POST", "/v1/chat/completions", json.dumps({"stream": True, "messages": [{"role": "user", "content": "hi"}]}))
        self.assertIn(b"queued", conn.getresponse().read())
        conn.request("GET", "/v1/models/no/such")
        self.assertEqual(conn.getresponse().status, 404)
        conn.close()
        slow.join()

    def test_odd_client_names(self):
        for value in ("caf\u00e9".encode(), "\u5b57".encode(), b"a\tb"):
            answer = self.raw_post(b"/v1/chat/completions", headers=b"X-Client: " + value + b"\r\nX-Forwarded-For: " + value + b"\r\n")
            self.assertIn(b" 200 ", answer.split(b"\r\n")[0])
        self.assertStillServes("odd names")

    def test_a_machine_name_with_an_emoji_does_not_block(self):
        self.req("POST", "/api/machines", {"name": "Mac \U0001f5a5 \u5b57", "url": f"http://127.0.0.1:{self.ports['m1']}"})
        for stream in (False, True):
            status, _, _ = self.req("POST", "/v1/chat/completions", {"stream": stream, "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(status, 200)
        self.assertStillServes("emoji")


class TestPlantedErrors(QueueCase):
    program = os.path.join(HERE, "faulty_proxy.py")

    def test_the_place_is_given_back(self):
        for place in ("in-line", "on-machine", "half-head", "after-reply"):
            for stream in (False, True):
                body = {"stream": stream, "messages": [{"role": "user", "content": "hi"}]}
                answer = self.raw_post(b"/v1/chat/completions", headers=b"X-Fault: " + place.encode() + b"\r\n", body=body)
                self.assertEqual(answer.count(b"HTTP/1.1 "), 1, (place, stream, answer[:600]))   # never a second answer inside the first
                if place in ("in-line", "on-machine"):
                    self.assertIn(b" 500 ", answer.split(b"\r\n")[0], place)
                    self.assertIn(b'"code": "proxy_error"', answer)
                self.assertStillServes((place, stream))

    def test_many_failures_leave_nothing_behind(self):
        for _ in range(25):
            self.raw_post(b"/v1/chat/completions", headers=b"X-Fault: on-machine\r\n")
        self.assertStillServes("25 failures")
        m = next(m for m in self.req("GET", "/api/state")[1]["machines"] if m["id"] == "m1")
        self.assertFalse(m.get("in_flight"))


if __name__ == "__main__":
    unittest.main()
