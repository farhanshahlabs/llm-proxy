"""Trying out admin keys is slow, the owner still gets in, sessions are real ones, and half-sent requests don't hold the proxy."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
import signin  # noqa: E402
from test_keep import Restart  # noqa: E402
from test_proxy import Q8, ProxyCase  # noqa: E402

KEY = "admin-key-for-tests-123"
RIGHT = {"X-Admin-Key": KEY}


class Brake(unittest.TestCase):
    def setUp(self):
        self.now, self.told = [1e9], []
        self.s = signin.SignIn("right", None, self.told.append, clock=lambda: self.now[0], pause=0.2)

    def test_from_the_sixth_wrong_key_on(self):
        t = time.time()
        for n in range(signin.FREE):
            self.assertFalse(self.s.right(f"wrong{n}", "a"))
        self.assertLess(time.time() - t, 0.15)
        t = time.time()
        self.assertTrue(self.s.right("right", "a", "browser"))           # the owner, from the same address: a pause, no lock
        self.assertGreaterEqual(time.time() - t, 0.2)
        t = time.time()
        self.assertTrue(self.s.right("right", "a", "browser"))           # known now
        self.assertTrue(self.s.right("right", "b"))                      # another address
        self.assertLess(time.time() - t, 0.15)
        self.now[0] += signin.WINDOW + 1
        t = time.time()
        self.assertFalse(self.s.right("wrong", "a", "x"))
        self.assertLess(time.time() - t, 0.15)
        self.assertEqual(len(self.told), 2)                              # not a line for each

    def test_one_wrong_key_again_and_again_is_no_guessing(self):
        """A program with an old key."""
        t = time.time()
        for _ in range(50):
            self.assertFalse(self.s.right("old", "a"))
        self.assertLess(time.time() - t, 0.15)

    def test_side_by_side_does_not_help(self):
        for n in range(signin.FREE):
            self.s.right(f"w{n}", "a")
        judged, busy = [], []

        def one(n):
            try:
                judged.append(self.s.right(f"x{n}", "a"))
            except signin.Busy:
                busy.append(n)
        ts = [threading.Thread(target=one, args=(n,)) for n in range(50)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual((len(judged), len(busy)), (signin.AT_ONCE, 50 - signin.AT_ONCE))
        self.assertEqual(self.s._waiting, {})

    def test_keys_to_v1(self):
        for n in range(signin.UNKNOWN):
            self.assertFalse(self.s.right_quietly(f"k{n}", "a"))
        self.assertFalse(self.s.right_quietly("right", "a"))             # says nothing any more
        self.assertTrue(self.s.right_quietly("right", "b"))

    def test_sessions(self):
        path = os.path.join(tempfile.mkdtemp(), "s.json")

        def new(key="right"):
            return signin.SignIn(key, path, clock=lambda: self.now[0])
        s = new()
        a, b = s.begin(), s.begin()
        self.assertNotIn(a, open(path).read())
        self.assertTrue(new().known(a))                                  # also after a restart
        s.end(a)
        self.assertEqual((s.known(a), s.known(b), new().known(a), new().known(b)), (False, True, False, True))
        self.assertFalse(new("another key").known(b))
        s = new()
        for _ in range(4):
            self.now[0] += 20 * 86400
            self.assertTrue(s.known(b))                                  # used: goes on
        self.assertTrue(new().known(b))
        self.now[0] += 31 * 86400
        self.assertFalse(s.known(b))
        c = s.begin()
        s.end()
        self.assertFalse(s.known(c) or s.known("") or s.known(None))


class InTheProxy(Restart):
    extra_env = {"LLM_PROXY_ADMIN_KEY": KEY}

    def admin(self, headers):
        st, d, _ = self.req("GET", "/api/state", headers=headers)
        return st == 200 and d["auth"]["admin"]

    def sign_in(self, key=KEY):
        st, _, h = self.req("POST", "/api/login", {"key": key})
        return st, {"Cookie": (h.get("Set-Cookie") or "").split(";")[0]}

    def test_guessing(self):
        cookie = self.sign_in()[1]
        t = time.time()
        for n in range(8):
            self.assertFalse(self.admin({"X-Admin-Key": f"guess-{n}", "User-Agent": "guesser"}))
        self.assertGreater(time.time() - t, 2.8)                         # was 60 keys in 0.07 s
        codes = []

        def one(n):
            for x in range(6):
                codes.append(self.req("GET", "/api/state", headers={"Authorization": f"Bearer guess-{n}-{x}", "User-Agent": "guesser"})[0])
        ts = [threading.Thread(target=one, args=(n,)) for n in range(6)]
        [x.start() for x in ts]
        time.sleep(0.2)
        t = time.time()
        self.assertTrue(self.admin(cookie))                              # the owner's browser doesn't notice
        self.assertLess(time.time() - t, 1)
        self.assertEqual(self.chat(Q8)[0], 200)                          # nor do programs
        self.assertEqual(self.sign_in()[0], 200)                         # signing in works in the middle of it, from the same address
        [x.join() for x in ts]
        self.assertIn(429, codes)
        self.assertEqual(self.sign_in("nope")[0], 401)
        self.assertTrue(self.admin(RIGHT))
        t = time.time()
        for _ in range(10):
            self.assertTrue(self.admin(RIGHT))                           # a program that is known
        self.assertLess(time.time() - t, 2)

    def test_client_keys_are_not_guesses(self):
        keys = [self.req("POST", "/api/keys/create", {"name": f"c{n}"}, headers=RIGHT)[1]["key"] for n in range(12)]
        t = time.time()
        for k in keys:
            self.assertFalse(self.admin({"Authorization": "Bearer " + k}))
        self.assertLess(time.time() - t, 3)

    def test_signing_out(self):
        a, b, c = (self.sign_in()[1] for _ in range(3))
        self.assertEqual(len({x["Cookie"] for x in (a, b, c)}), 3)
        self.assertEqual(self.req("POST", "/api/logout", {}, headers=a)[0], 200)
        self.assertEqual([self.admin(x) for x in (a, b, c)], [False, True, True])         # was: a stolen cookie worked for 30 days
        self.restart()
        self.assertEqual([self.admin(x) for x in (a, b, c)], [False, True, True])
        self.assertEqual(self.req("POST", "/api/logout", {"everywhere": True}, headers=a)[0], 401)
        self.assertEqual(self.req("POST", "/api/logout", {"everywhere": True}, headers=b)[0], 200)
        self.assertEqual([self.admin(x) for x in (a, b, c)], [False, False, False])


class HalfSent(ProxyCase):
    extra_env = {"LLM_PROXY_REQUEST_SECONDS": "3", "LLM_PROXY_IDLE_SECONDS": "6", "LLM_PROXY_MAX_CONNECTIONS": "460"}

    def closed(self, s, within):
        s.settimeout(within)
        try:
            while s.recv(65536):
                pass
            return True
        except ConnectionError:
            return True
        except socket.timeout:
            return False

    def connect(self):
        """macOS lets only 128 wait for being accepted, and refuses the next ones: then again."""
        for _ in range(50):
            try:
                return socket.create_connection(("127.0.0.1", self.port), timeout=10)
            except ConnectionError:
                time.sleep(0.05)
        self.fail("no connection")

    def test_400_at_once(self):
        """The same with 3 seconds here as with 30 in real use."""
        texts = (b"", b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n", b"GE", b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 500\r\n\r\n{")
        t, socks = time.time(), []
        for n in range(400):
            s = self.connect()
            try:
                s.sendall(texts[n % 4])
            except OSError:                      # a busy Mac takes a connection and cuts it again: then another one
                s.close()
                s = self.connect()
                s.sendall(texts[n % 4])
            socks.append(s)
        t2 = time.time()
        self.assertEqual(self.chat(Q8)[0], 200)
        self.assertLess(time.time() - t2, 1.5)
        for s in socks:
            self.assertTrue(self.closed(s, max(0.5, t2 + 8 - time.time())))
            s.close()
        self.assertGreater(time.time() - t, 2.5)
        more = [self.connect() for _ in range(480)]        # over the limit: told so
        got = b""
        for s in more[-10:]:
            s.settimeout(2)
            try:
                got += s.recv(100)
            except OSError:
                pass
        self.assertIn(b"503", got)
        for s in more:
            s.close()
        self.wait_for(lambda: self.ok_get("/health"), msg="free again")

    def test_drop_by_drop(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        t = time.time()
        try:
            for c in b"GET /health HTTP/1.1\r\nX-Long: " + b"a" * 100:
                s.sendall(bytes([c]))
                time.sleep(0.2)
        except OSError:
            pass
        self.assertLess(time.time() - t, 5)
        s.close()

    def test_a_slow_but_honest_upload(self):
        body = json.dumps({"model": Q8, "messages": [{"role": "user", "content": "x" * 100000}]}).encode()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        s.sendall(f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode())
        for i in range(0, len(body), 5000):
            s.sendall(body[i:i + 5000])
            time.sleep(0.25)
        self.assertIn(b"200 OK", s.recv(65536))
        time.sleep(4)                                    # longer than a request may take: between two of them there is more time
        s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        got = b""
        while b"200 OK" not in got:
            part = s.recv(65536)
            self.assertTrue(part)
            got += part
        s.close()

    def test_a_long_answer_is_not_cut(self):
        self.mode("m5", work=7)
        st, raw, _ = self.req("POST", "/v1/chat/completions", {"model": Q8, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(st, 200)
        self.assertGreater(raw.count(b"word"), 20)


if __name__ == "__main__":
    unittest.main()
