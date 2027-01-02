"""Machines with an https address: every byte to them is encrypted, and nothing is sent before the certificate was checked."""
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser  # noqa: E402
import certs  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import machinelink  # noqa: E402
from test_browser import MEASURE, SIZES  # noqa: E402
from test_proxy import FAKE, PY, ProxyCase, Q4, free_port  # noqa: E402

SECRET, PROMPT = "made-up-machine-key-31337", "the sunflower stands in the attic"


class Wire:
    """Stands between the proxy and a machine and keeps every byte that goes to the machine."""

    def __init__(self, to):
        self.to, self.sent, self.calls = to, b"", 0
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                a = self.srv.accept()[0]
            except OSError:
                return
            self.calls += 1
            try:
                b = socket.create_connection(("127.0.0.1", self.to), timeout=5)
            except OSError:
                a.close()
                continue
            for x, y, keep in ((a, b, True), (b, a, False)):
                threading.Thread(target=self.pump, args=(x, y, keep), daemon=True).start()

    def pump(self, x, y, keep):
        try:
            while True:
                d = x.recv(65536)
                if keep:
                    self.sent += d
                if not d:
                    y.shutdown(socket.SHUT_WR)
                    return
                y.sendall(d)
        except OSError:
            pass

    def close(self):
        self.srv.close()


class HttpsCase(ProxyCase):
    machines = {"plain": {"models": ["plain/only"], "loaded": "plain/only"}}
    config = {"default_chain": [Q4]}

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ca = certs.make(self.file("ca"), "Made-up CA", ca=True)
        self.extra_env = dict(self.extra_env, SSL_CERT_FILE=self.file("ca"))   # what the computer trusts, for this proxy only
        self.tls = None
        super().setUp()

    def tearDown(self):
        self.stop_tls()
        super().tearDown()

    def file(self, name):
        return os.path.join(self.dir.name, name + ".pem")

    def start_tls(self, cert, port=None):
        self.stop_tls()                      # also after a check that failed halfway: none is left running
        """A machine that speaks https with this certificate ("" = plain http), and the wire to it."""
        self.tls_port = port or free_port()
        cmd = [PY, FAKE, "--port", str(self.tls_port), "--name", "vault", "--models", Q4, "--loaded", Q4] + (["--cert", self.file(cert)] if cert else [])
        self.tls = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self._port_open(self.tls_port), msg="https machine up")

    def stop_tls(self):
        if self.tls:
            self.tls.kill()
            self.tls.wait()
            self.tls = None

    def add(self, wire):
        st, data, _ = self.req("POST", "/api/machines", {"name": "vault", "url": f"https://127.0.0.1:{wire.port}"})
        self.assertEqual(st, 200, data)
        self.assertEqual(self.req("POST", "/api/machines/settings", {"id": "vault", "api_key": SECRET})[0], 200)
        return data

    def wire(self):
        w = Wire(self.tls_port)
        self.addCleanup(w.close)
        return w

    def vault(self):
        return next(m for m in self.state()["machines"] if m["id"] == "vault")

    def nothing_readable(self, wire):
        for word in (SECRET.encode(), PROMPT.encode(), b"POST ", b"GET ", b"Authorization", b"X-Client"):
            self.assertNotIn(word, wire.sent)
        if wire.sent:
            self.assertEqual(wire.sent[0], 0x16)         # a TLS greeting


@unittest.skipUnless(certs.x509, "needs cryptography")
class Https(HttpsCase):
    def test_a_trusted_certificate_just_works_and_everything_is_encrypted(self):
        certs.make(self.file("good"), by=self.ca)
        self.start_tls("good")
        w = self.wire()
        self.assertTrue(self.add(w)["online"])
        self.wait_for(lambda: self.vault()["online"])
        for extra in ({}, {"stream": True}):
            st, data, _ = self.req("POST", "/v1/chat/completions", dict({"model": Q4, "messages": [{"role": "user", "content": PROMPT}]}, **extra), headers={"X-Client": "phone"})
            self.assertEqual(st, 200, data)
            self.assertIn("vault", str(data))
        self.nothing_readable(w)
        self.assertGreater(len(w.sent), 1000)
        m = self.vault()
        self.assertEqual((m["https"], m["certificate"], m["trusted_certificate"]), (True, None, None))

    def test_a_certificate_of_its_own_is_used_only_after_the_admin_trusted_it(self):
        _, _, fp = certs.make(self.file("own"))
        self.start_tls("own")
        w = self.wire()
        got = self.add(w)
        self.assertFalse(got["online"])
        self.assertIn("not trusted", got["certificate"]["problem"])
        self.assertEqual((got["certificate"]["fingerprint"], got["certificate"]["changed"]), (fp, False))
        self.assertEqual(self.chat(Q4, text=PROMPT)[0], 404)         # what it has is not known yet either
        self.nothing_readable(w)
        # another fingerprint, or something that isn't one
        self.assertEqual(self.req("POST", "/api/machines/certificate", {"id": "vault", "fingerprint": "12:34"})[0], 400)
        st, data, _ = self.req("POST", "/api/machines/certificate", {"id": "vault", "fingerprint": "ab" * 32})
        self.assertEqual((st, data["online"], data["certificate"]["changed"]), (200, False, True))
        self.nothing_readable(w)
        # the right one, written as openssl does
        st, data, _ = self.req("POST", "/api/machines/certificate", {"id": "vault", "fingerprint": "sha256 Fingerprint=" + machinelink.shown(fp)})
        self.assertEqual((st, data["online"], data["certificate"]), (200, True, None))
        self.assertEqual(self.chat(Q4, text=PROMPT)[1], f"vault:{Q4}")
        self.nothing_readable(w)
        self.assertEqual(self.vault()["trusted_certificate"], fp)
        # and back
        self.req("POST", "/api/machines/certificate", {"id": "vault", "fingerprint": ""})
        self.assertIn("not trusted", self.vault()["certificate"]["problem"])
        st, _, data, _ = self.chat(Q4, text=PROMPT)
        self.assertEqual(st, 503, data)
        self.assertIn("certificate is not trusted", str(data))
        self.nothing_readable(w)

    def test_another_certificate_in_its_place_gets_nothing(self):
        """Also in the moment before the next check: the request itself looks at the certificate."""
        _, _, fp = certs.make(self.file("own"))
        _, _, other = certs.make(self.file("other"))
        self.start_tls("own")
        w = self.wire()
        self.add(w)
        self.req("POST", "/api/machines/certificate", {"id": "vault", "fingerprint": fp})
        self.assertEqual(self.chat(Q4, text=PROMPT)[0], 200)
        port = self.tls_port
        self.stop_tls()
        w.sent = b""
        self.start_tls("other", port)
        st, _, data, _ = self.chat(Q4, text=PROMPT)
        self.assertEqual(st, 503, data)
        self.nothing_readable(w)
        self.assertEqual(self._tls_hits(), 0)
        self.wait_for(lambda: (self.vault()["certificate"] or {}).get("changed"), msg="the change is shown")
        self.assertEqual(self.vault()["certificate"]["fingerprint"], other)
        self.assertIn("not the one you trusted", self.vault()["error"])

    def _tls_hits(self):
        import http.client
        import json
        c = http.client.HTTPSConnection("127.0.0.1", self.tls_port, timeout=5, context=machinelink._open_context())
        c.request("GET", "/_hits")
        out = json.loads(c.getresponse().read())["hits"]
        c.close()
        return out

    def test_expired_or_for_another_name(self):
        for cert, how, word in (("old", {"days": -1}, "expired"), ("elsewhere", {"address": "192.0.2.7"}, "mismatch")):
            with self.subTest(cert):
                certs.make(self.file(cert), by=self.ca, **how)
                self.start_tls(cert)
                w = self.wire()
                got = self.add(w)
                self.assertFalse(got["online"])
                self.assertIn(word, got["certificate"]["problem"].lower())
                self.assertEqual(self.chat(Q4, text=PROMPT)[0], 404)
                self.nothing_readable(w)
                self.req("DELETE", "/api/machines", {"id": "vault"})
                self.stop_tls()

    def test_no_https_at_the_address(self):
        self.start_tls("")
        w = self.wire()
        got = self.add(w)
        self.assertFalse(got["online"])
        self.assertIn("no https at this address", got["certificate"]["problem"])
        self.assertIsNone(got["certificate"]["fingerprint"])
        self.assertEqual(self.chat(Q4, text=PROMPT)[0], 404)
        self.nothing_readable(w)

    def test_plain_machines_are_as_before_and_have_no_certificate(self):
        self.assertEqual(self.chat("plain/only")[1], "plain:plain/only")
        st, data, _ = self.req("POST", "/api/machines/certificate", {"id": "plain", "fingerprint": "ab" * 32})
        self.assertEqual(st, 400, data)
        m = next(m for m in self.state()["machines"] if m["id"] == "plain")
        self.assertEqual((m["https"], m["certificate"]), (False, None))


@unittest.skipUnless(certs.x509 and browser.find(), "needs cryptography, and Chrome or Chromium")
class OnThePage(HttpsCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123"}

    def req(self, method, path, body=None, headers=None, timeout=30):
        return super().req(method, path, body, headers=dict({"X-Admin-Key": "admin-key-for-tests-123"}, **(headers or {})), timeout=timeout)

    def test_compare_and_trust(self):
        _, _, fp = certs.make(self.file("own"))
        self.start_tls("own")
        w = self.wire()
        self.add(w)
        b = browser.Browser()
        self.addCleanup(b.close)
        b.look(1280, 900)
        url = f"http://127.0.0.1:{self.port}/dashboard"
        b.go(url, "document.querySelector('#mBody td') && document.querySelector('#scLanes .mname')")
        shown = machinelink.shown(fp)
        self.assertFalse(b.js("return !!document.querySelector('.certrow')"))                # signed out: nothing about it
        b.js("await fetch('/api/login', { method: 'POST', body: JSON.stringify({ key: 'admin-key-for-tests-123' }) })")
        b.go(url, f"document.querySelector('.certrow .fp') && document.querySelector('.certrow .fp').innerText === '{shown}'")
        self.assertIn("certificate not trusted", b.js("return document.querySelector('#mBody').innerText"))
        for size in SIZES:
            b.look(*size)
            self.assertEqual(b.js(MEASURE)["wrong"], [], size)
        if os.environ.get("LLMPROXY_TEST_SHOTS"):
            for size in ((1280, 900), (375, 812)):
                b.look(*size)
                b.js("document.querySelector('.certrow').scrollIntoView({block: 'center', behavior: 'instant'}); await new Promise(r => setTimeout(r, 400))")
                b.shot(os.path.join(os.environ["LLMPROXY_TEST_SHOTS"], f"cert-{size[0]}.png"))
        b.look(1280, 900)
        second = b.window()
        second.look(1280, 900)
        second.go(url, "document.querySelector('.certrow')")
        b.press("[...document.querySelectorAll('.certrow button')].find(x => x.innerText === 'Trust this certificate')")
        b.wait("!document.querySelector('.certrow') && document.querySelector('#mBody').innerText.includes('own certificate')")
        second.wait("!document.querySelector('.certrow') && document.querySelector('#mBody').innerText.includes('own certificate')", 6)
        self.assertIn("only if the fingerprint is the same", b.asked[-1])
        self.assertIn("online, encrypted", b.js("return document.querySelector('#mMsg').innerText"))
        self.assertEqual(self.chat(Q4, text=PROMPT)[0], 200)
        b.press("[...document.querySelectorAll('#mBody button')].find(x => x.innerText === 'Certificate')")
        b.wait(f"document.querySelector('.certrow .fp')?.innerText === '{shown}'")
        b.press("[...document.querySelectorAll('.certrow button')].find(x => x.innerText === 'Stop trusting it')")
        b.wait("document.querySelector('.certrow') && document.querySelector('#mBody').innerText.includes('certificate not trusted')")
        self.nothing_readable(w)


class Fingerprints(unittest.TestCase):
    def test_every_usual_way_to_write_one(self):
        f = "0123456789abcdef" * 4
        for text in (f, f.upper(), machinelink.shown(f), "sha256 Fingerprint=" + machinelink.shown(f), "SHA-256: " + machinelink.shown(f), " " + machinelink.shown(f) + "\n"):
            self.assertEqual(machinelink.clean_fingerprint(text), f)
        for text in ("", "12", f + "00", f[:-1] + "g", "a" * 40):
            self.assertRaises(ValueError, machinelink.clean_fingerprint, text)

    def test_ports_and_no_second_connection_behind_our_back(self):
        made = []

        class Fake:
            sock = None

            def __init__(self, host, port, timeout=None, context=None):
                made.append((host, port, context and context.verify_mode))

            def connect(self):
                pass

            def close(self):
                pass
        keep = machinelink.http.client.HTTPConnection, machinelink.http.client.HTTPSConnection
        try:
            machinelink.http.client.HTTPConnection = machinelink.http.client.HTTPSConnection = Fake
            for url in ("http://a", "https://b", "http://c:81", "https://d:8443"):
                self.assertEqual(machinelink.connect({"url": url}, 1).auto_open, 0)
        finally:
            machinelink.http.client.HTTPConnection, machinelink.http.client.HTTPSConnection = keep
        self.assertEqual(made, [("a", 80, None), ("b", 443, ssl.CERT_REQUIRED), ("c", 81, None), ("d", 8443, ssl.CERT_REQUIRED)])
        self.assertRaises(OSError, machinelink.connect, {"url": "http://a:99999"}, 1)




if __name__ == "__main__":
    unittest.main()
