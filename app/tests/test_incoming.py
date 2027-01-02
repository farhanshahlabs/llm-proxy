"""What comes in from outside: a body nobody read is never taken for the next request, a large one is not read for somebody who may do nothing here,
and large ones together have a limit."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import incoming  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}
HIDDEN = b"GET /api/queue HTTP/1.1\r\nHost: x\r\n\r\n"           # what an attacker puts into a body


class TestRoom(unittest.TestCase):
    def test_strangers_get_half(self):
        room = incoming.Room(100)
        room.take(50, False)
        self.assertRaises(incoming.Full, room.take, 1, False)
        room.take(50, True)
        self.assertRaises(incoming.Full, room.take, 1, True)
        room.give(50, False)
        room.take(50, True)
        self.assertRaises(incoming.Full, room.take, 1, False)

    def test_a_refused_one_gives_everything_back(self):
        import io
        room = incoming.Room(4 * incoming.PIECE)
        taken = incoming.Taken(room)
        self.assertRaises(incoming.Full, taken.read, io.BytesIO(b"a" * 5 * incoming.PIECE), 5 * incoming.PIECE, True)
        taken.give_back()
        taken.give_back()
        self.assertEqual((room._all, room._strangers), (0, 0))
        half = incoming.Taken(room)
        self.assertEqual(len(half.read(io.BytesIO(b"a" * 100000), 200000, False)), 100000)      # the client stopped in the middle
        half.give_back()
        self.assertEqual((room._all, room._strangers), (0, 0))


class IncomingCase(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"], "LLM_PROXY_MAX_BODY_MB": "2", "LLM_PROXY_MAX_BODIES_MB": "4"}

    def send(self, data, seconds=3):
        """Everything the proxy answers on one connection."""
        with socket.create_connection(("127.0.0.1", self.port), 10) as s:
            s.settimeout(seconds)
            out = b""
            try:
                s.sendall(data)
                while True:
                    piece = s.recv(65536)
                    if not piece:
                        break
                    out += piece
            except OSError:
                pass
            return out

    def head(self, method, path, *lines):
        return "\r\n".join((f"{method} {path} HTTP/1.1", "Host: 127.0.0.1") + lines).encode() + b"\r\n\r\n"

    def open_with(self, mb, path="/v1/chat/completions", key=None):
        """A request of 2 MB of which only a part arrives; it stays open."""
        s = socket.create_connection(("127.0.0.1", self.port), 10)
        self.addCleanup(s.close)
        s.sendall(self.head("POST", path, f"Content-Length: {2 << 20}", *([f"Authorization: Bearer {key}"] if key else [])))
        s.sendall(b" " * int(mb * (1 << 20)))
        return s


class TestNextRequest(IncomingCase):
    def test_one_request_gets_one_answer(self):
        n = f"Content-Length: {len(HIDDEN)}"
        for what, data in {
            "a GET with a body": self.head("GET", "/api/state", n) + HIDDEN,
            "a HEAD with a body": self.head("HEAD", "/api/state", n) + HIDDEN,
            "a GET in pieces": self.head("GET", "/api/state", "Transfer-Encoding: chunked") + b"0\r\n\r\n" + HIDDEN,
            "a GET with two lengths": self.head("GET", "/api/state", "Content-Length: 0", n) + HIDDEN,
            "a POST with two lengths": self.head("POST", "/v1/chat/completions", "Content-Length: 2", n) + b"{}" + HIDDEN,
            "a POST with both": self.head("POST", "/v1/chat/completions", "Content-Length: 2", "Transfer-Encoding: chunked") + b"{}" + HIDDEN,
            "nothing at this address": self.head("POST", "/nothing", n) + HIDDEN,
            "a space in the name": self.head("GET", "/api/state", f"Content-Length : {len(HIDDEN)}") + HIDDEN,
            "a line without a name": self.head("GET", "/api/state", "no colon here", n) + HIDDEN,
            "a minus": self.head("GET", "/api/state", "Content-Length: -5") + HIDDEN,
        }.items():
            out = self.send(data, 2)
            self.assertEqual(out.count(b"HTTP/1.1 "), 1, (what, out[:200]))

    def test_the_connection_goes_on_after_a_small_body(self):
        out = self.send(self.head("GET", "/api/state", f"Content-Length: {len(HIDDEN)}") + HIDDEN + self.head("GET", "/health") + self.head("GET", "/health", "Connection: close"))
        self.assertEqual(out.count(b"HTTP/1.1 200"), 3)

    def test_a_head_that_can_be_read_in_two_ways(self):
        """A line that goes on in the next one, or ends differently: a program in front may see another length of the body than we do."""
        length = f"Content-Length: {len(HIDDEN)}"
        for method in ("GET", "HEAD", "POST", "DELETE", "OPTIONS"):
            for path in ("/api/state", "/v1/chat/completions", "/nothing"):
                for what, lines in {"space": ("X-A: b", " " + length), "tab": ("X-A: b", "\t" + length), "the length itself": ("Content-Length:", f" {len(HIDDEN)}"), "the first line": (" " + length,),
                                    "after the length": (length, " "), "a lone CR": ("X-A: b\r" + length,), "a lone LF": ("X-A: b\n" + length,), "a zero": ("X-A: b\0", length)}.items():
                    a = time.monotonic()
                    out = self.send(self.head(method, path, *lines) + HIDDEN)
                    self.assertEqual((out.count(b"HTTP/1.1 "), out[:13]), (1, b"HTTP/1.1 400 "), (method, path, what, out[:200]))
                    self.assertLess(time.monotonic() - a, 2.9, "the connection was not closed")
        self.assertEqual(self.send(b"GET /health HTTP/1.1\nHost: x\nConnection: close\n\n")[9:12], b"200")           # by hand, the same everywhere: as before

    def test_head_leaves_the_connection_in_order(self):
        """The answer to HEAD has no body, and after it the connection is an ordinary one again."""
        self.proxy.terminate()
        self.proxy.wait(10)
        log = os.path.join(self.tmp.name, "log")
        with open(log, "wb") as f:
            self.proxy = subprocess.Popen(self.proxy.args, env=self.env, stdout=f, stderr=f)
        self.wait_for(lambda: self.ok_get("/health"), msg="proxy up")
        last = self.head("HEAD", "/health", "Connection: close")
        out = self.send(last)
        self.assertEqual((out.count(b"HTTP/1.1 200"), out.split(b"\r\n\r\n", 1)[1]), (1, b""))
        two = self.head("HEAD", "/health") * 2
        out = self.send(two + self.head("GET", "/health", "Connection: close"))
        self.assertEqual(out.count(b"HTTP/1.1 200"), 3)
        self.assertIsInstance(json.loads(out.rsplit(b"\r\n\r\n", 1)[1]), dict)
        out = self.send(two + self.head("GET", "/settings", "Connection: close"))
        self.assertTrue(out.rstrip().endswith(b"</html>"))
        for data in (two + last, two, self.head("HEAD", "/v1/stats/stream", "Connection: close"), self.head("HEAD", "/nothing", "Connection: close"), self.head("HEAD", "/health", "X: a", " b")):
            self.send(data, 1)
        with open(log, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("Traceback", text)
        self.assertNotIn("_Nowhere", text)

    def test_odd_bodies(self):
        deep = b"[" * 20000
        for path, body, want in (("/api/login", deep, 400), ("/api/login", b"[1]", 400), ("/api/logout", b'"x"', 400), ("/v1/chat/completions", b'{"messages":' + deep, 400)):
            out = self.send(self.head("POST", path, f"Content-Length: {len(body)}", "Connection: close") + body)
            self.assertEqual(out.split(b" ")[1], str(want).encode(), path)


class TestLargeOnes(IncomingCase):
    def test_settings_don_t_read_a_stranger_s(self):
        for path in ("/api/tags", "/api/login", "/api/import", "/api/restore/check"):
            s = self.open_with(0.1, path)
            s.settimeout(5)
            self.assertIn(b" 401 ", s.recv(200), path)                           # at once, long before the 2 MB are there

    def test_who_sends_everything_first_still_gets_the_answer(self):
        """Not a broken connection: most programs read only after they have sent all of it."""
        for _ in range(5):
            for path, size, want in (("/api/tags", 1 << 20, 401), ("/v1/chat/completions", 9 << 20, 413), ("/v1/stats", 3 << 20, 413)):
                self.assertEqual(self.req("POST", path, {"x": "a" * size})[0], want, path)

    def test_together_they_have_a_limit(self):
        body = {"model": Q8, "messages": [{"role": "user", "content": "word " * 200000}]}        # 1 MB
        key = self.req("POST", "/api/keys/create", {"name": "a program"}, headers=ADMIN)[1]["key"]
        mine = {"Authorization": "Bearer " + key}
        held = [self.open_with(1.9)]
        time.sleep(0.5)
        st, data, headers = self.req("POST", "/v1/chat/completions", body)
        self.assertEqual((st, data["error"]["code"], headers.get("Retry-After")), (503, "proxy_busy", "5"))
        self.assertEqual(self.chat(Q8)[0], 200)                                  # small ones always get through
        self.assertEqual(self.req("POST", "/v1/chat/completions", body, headers=mine)[0], 200)           # and who was let in
        held.append(self.open_with(1.9, key=key))
        time.sleep(0.5)
        self.assertEqual(self.req("POST", "/v1/chat/completions", body, headers=mine)[0], 503)
        for s in held:
            s.close()
        self.wait_for(lambda: self.req("POST", "/v1/chat/completions", body)[0] == 200, msg="room again")
        for _ in range(8):                                                        # nothing is forgotten when a request is over
            self.assertEqual(self.req("POST", "/v1/chat/completions", body)[0], 200)

    def test_it_is_counted_while_it_waits(self):
        """A large request that waits for a machine is still in memory."""
        self.mode("m5", delay=3)
        body = {"model": Q8, "messages": [{"role": "user", "content": "SLOW " * 300000}]}        # 1.5 MB
        got = []
        t = threading.Thread(target=lambda: got.append(self.req("POST", "/v1/chat/completions", body, timeout=30)[0]))
        t.start()
        time.sleep(1)
        self.assertEqual(self.req("POST", "/v1/chat/completions", body)[0], 503)
        t.join(30)
        self.assertEqual(got, [200])
        self.assertEqual(self.req("POST", "/v1/chat/completions", body, timeout=30)[0], 200)


class TestFigures(IncomingCase):
    extra_env = dict(IncomingCase.extra_env, LLM_PROXY_STATS_SECONDS="5")

    def test_made_up_ranges_are_one_and_the_same(self):
        """Each was a view of its own, computed anew: a few at once over a long history took all the processor and memory."""
        seen = {json.dumps(self.req("GET", f"/api/stats?range=x{i}&group=y{i}")[1]["generated"]) for i in range(3)}
        self.assertEqual(len(seen), 1)
        v = self.req("GET", "/api/stats?range=nothing&group=nothing")[1]
        self.assertEqual((v["range"], v["group"]), ("24h", "backend"))


if __name__ == "__main__":
    unittest.main()
