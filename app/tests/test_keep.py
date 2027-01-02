"""The settings survive a damaged file, and never leave the proxy open. Machine keys and logs are for the proxy only, and old ones go."""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
import browser  # noqa: E402
import keep  # noqa: E402
from privacykit import secretbox  # noqa: E402
import subprocess  # noqa: E402
from test_cloud_e2e import ADMIN, CloudCase  # noqa: E402
from test_https_machines import MEASURE, SIZES  # noqa: E402
from test_proxy import PY, Q8, ROOT, ProxyCase  # noqa: E402


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "x.json")

    def test_copies(self):
        for n in range(4):
            keep.write(self.path, {"n": n})
        self.assertEqual(keep.read(self.path), ({"n": 3}, None))
        self.assertEqual(json.load(open(self.path + ".1")), {"n": 2})
        two = json.load(open(self.path + ".2"))
        os.utime(self.path + ".2", (0, 0))
        keep.write(self.path, {"n": 4})
        keep.write(self.path, {"n": 5})
        self.assertNotEqual(json.load(open(self.path + ".2")), two)          # the older copy moves on once a day
        self.assertEqual({mode(os.path.join(self.dir, f)) for f in os.listdir(self.dir)}, {0o600})

    def test_damaged(self):
        for broken in (b"", b'{"n": 1', b"\0" * 500, b"[1]", b"\xff\xfe", b"[" * 100000):
            with self.subTest(broken[:10]):
                keep.write(self.path, {"n": 1})
                keep.write(self.path, {"n": 2})
                open(self.path, "wb").write(broken)
                d, problem = keep.read(self.path)
                self.assertEqual(d, {"n": 1})
                self.assertIn("damaged", problem)
                aside = [f for f in os.listdir(self.dir) if ".damaged-" in f]
                self.assertEqual(open(os.path.join(self.dir, aside[0]), "rb").read(), broken)
                self.assertEqual(keep.read(self.path), ({"n": 1}, None))      # repaired
                os.remove(os.path.join(self.dir, aside[0]))

    def test_a_power_cut_during_the_repair(self):
        """Stopped when the damaged file is aside and the good one not yet in its place: the next start repairs it, and says so."""
        keep.write(self.path, {"n": 1})
        keep.write(self.path, {"n": 2})
        open(self.path, "w").write("{")
        with mock.patch.object(keep, "_put", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                keep.read(self.path)
        self.assertEqual(open(self.path).read(), "{")                         # the name never points to nothing
        aside = [f for f in os.listdir(self.dir) if ".damaged-" in f]
        self.assertEqual([mode(os.path.join(self.dir, f)) for f in aside], [0o600])
        d, problem = keep.read(self.path)
        self.assertEqual(d, {"n": 1})
        self.assertIn("damaged", problem)

    def test_damaged_without_a_copy(self):
        open(self.path, "w").write("{")
        self.assertFalse(keep.usable(self.path))
        with self.assertRaises(ValueError):
            keep.read(self.path)
        self.assertEqual(open(self.path).read(), "{")                         # still there for somebody who can repair it
        d, problem = keep.read(self.path, start_new=True)
        self.assertIsNone(d)
        self.assertIn("no earlier version", problem)

    def test_a_full_disk_leaves_the_old_file(self):
        keep.write(self.path, {"n": 1})
        real = os.fsync
        os.fsync = lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        try:
            with self.assertRaises(OSError):
                keep.write(self.path, {"n": 2})
        finally:
            os.fsync = real
        self.assertEqual(keep.read(self.path), ({"n": 1}, None))


class Restart(ProxyCase):
    @property
    def data(self):
        return os.path.join(self.tmp.name, "data")

    def file(self, name):
        return os.path.join(self.data, name)

    def restart(self, change=None, **env):
        self.proxy.terminate()
        self.proxy.wait(10)
        if change:
            change()
        self.env = dict(self.env, **env)
        self.proxy = subprocess.Popen([PY, os.path.join(ROOT, "proxy.py")], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.proxy.stderr.close)
        self.wait_for(lambda: self.ok_get("/health"), msg="proxy up")


class Damaged(Restart):
    extra_env = {"LLM_PROXY_OPEN_ADMIN": ""}

    def key(self):
        return {"X-Admin-Key": open(self.file("admin_key")).read().strip()}

    def cut(self, *names):
        def do():
            for n in names:
                with open(self.file(n), "r+b") as f:
                    f.truncate(os.path.getsize(self.file(n)) // 2)
        return do

    def test_cut_off_in_the_middle(self):
        key = self.key()
        self.assertEqual(self.req("POST", "/api/keys/create", {"name": "alice"}, headers=key)[0], 200)
        self.req("POST", "/api/routes", {"model": "x", "backends": []}, headers=key)
        self.restart(self.cut("state.json"))
        d = self.req("GET", "/api/state", headers=key)[1]
        self.assertEqual([m["id"] for m in d["machines"]], [m for m in self.machines])
        self.assertIn("alice", json.dumps(d["keys"]))
        self.assertIn("state.json was damaged", d["problems"][0])
        self.assertEqual(self.req("GET", "/api/state")[1].get("problems", []), [])      # not for visitors
        self.assertEqual(self.req("POST", "/api/problems/seen", {})[0], 401)
        self.assertEqual(self.req("POST", "/api/problems/seen", {}, headers=key)[0], 200)
        self.assertEqual(self.req("GET", "/api/state", headers=key)[1]["problems"], [])

    def test_never_open(self):
        """An install without any key, whose settings are gone: it gets a key, like a new one."""
        os.remove(self.file("admin_key"))
        self.restart(self.cut("state.json", "state.json.1"))
        self.assertTrue(self.key()["X-Admin-Key"])
        self.assertEqual(self.req("POST", "/api/compare", {"models": []})[0], 401)
        self.assertIn("new settings", self.req("GET", "/api/state", headers=self.key())[1]["problems"][0])

    def test_a_damaged_config_never_opens_it_either(self):
        os.remove(self.file("admin_key"))
        path = self.env["LLM_PROXY_CONFIG"]
        self.restart(lambda: open(path, "w").write('{"admin_key": "abc'))
        self.assertTrue(os.path.exists(self.file("admin_key")))
        self.assertIn("config.json could not be read", self.req("GET", "/api/state", headers=self.key())[1]["problems"][0])

    @unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "root may read everything")
    def test_settings_that_may_not_be_read(self):
        self.proxy.terminate()
        self.proxy.wait(10)
        before = open(self.file("state.json")).read()
        os.chmod(self.file("state.json"), 0)
        r = subprocess.run([PY, os.path.join(ROOT, "proxy.py")], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("doesn't start", r.stderr)
        os.chmod(self.file("state.json"), 0o600)
        self.assertEqual(open(self.file("state.json")).read(), before)


@unittest.skipUnless(secretbox.AESGCM, "needs cryptography")
class Keys(CloudCase):
    file, data, restart = Restart.file, Restart.data, Restart.restart
    SECRET = "machine-key-Sunflower77x"

    def everything(self):
        out = b""
        for f in os.listdir(self.data):
            if os.path.isfile(self.file(f)):
                out += open(self.file(f), "rb").read()
        return out

    def works(self):
        self.req("POST", "/v1/chat/completions", {"model": Q8, "messages": [{"role": "user", "content": "hi"}]})
        return self._req(self.ports["m5"], "GET", "/_hits")[1]["seen"][-1]["auth"] == "Bearer " + self.SECRET

    def test_encrypted_and_private(self):
        self.assertEqual(self.req("POST", "/api/machines/settings", {"id": "m5", "api_key": self.SECRET}, headers=ADMIN)[0], 200)
        self.assertTrue(self.works())
        self.assertNotIn(self.SECRET.encode(), self.everything())
        self.restart()
        self.wait_for(lambda: self.req("GET", "/api/state", headers=ADMIN)[1]["machines"][0]["online"])
        self.assertTrue(self.works())
        wide = {f: oct(mode(self.file(f))) for f in os.listdir(self.data) if mode(self.file(f)) & 0o077 and os.path.isfile(self.file(f))}
        self.assertEqual(wide, {})
        # an older file: the key as text, readable for everybody

        def older():
            d = json.load(open(self.file("state.json")))
            d["backends"]["m5"].pop("api_key_sealed")
            d["backends"]["m5"]["api_key"] = self.SECRET
            for f in ("state.json", "state.json.1", "state.json.2"):
                json.dump(d, open(self.file(f), "w"))
            for f in os.listdir(self.data):
                os.chmod(self.file(f), 0o644)
        self.restart(older)
        self.assertNotIn(self.SECRET.encode(), self.everything())
        self.assertTrue(self.works())
        self.assertEqual({mode(self.file(f)) for f in ("state.json", "state.json.1", "requests.db")}, {0o600})
        # another vault key: said, and nothing thrown away
        right = self.env["PROXY_VAULT_KEY"]
        self.restart(PROXY_VAULT_KEY="another-vault-key-0123456789")
        d = self.req("GET", "/api/state", headers=ADMIN)[1]
        self.assertIn("m5 can't be read", " ".join(d["problems"]).lower().replace("m5max", "m5"))
        self.req("POST", "/api/compare", {"models": []}, headers=ADMIN)                       # saves the file again
        self.restart(PROXY_VAULT_KEY=right)
        self.assertTrue(self.works())


class Old(unittest.TestCase):
    """With a moved clock."""

    def test_gone_from_disk_and_memory(self):
        import cloudroute
        from privacykit import gatekeeper
        from privacykit import vault

        class Box:
            key_id = "x"
            seal_text = staticmethod(lambda t, aad=b"": "sealed:" + t)
            open_text = staticmethod(lambda t, aad=b"": t[7:])
        d, now = tempfile.mkdtemp(), [time.time()]
        v = vault.Vault(d, Box(), ttl_days=7, clock=lambda: now[0])
        log = cloudroute.CloudLog(os.path.join(d, "requests.db"), clock=lambda: now[0])
        v.session("old").placeholder_for("OldSecret77x", "secret")
        log.add(client="a", model="m", provider="p", account="c", verdict="sent", counts={}, cost_usd=0, request={"q": "a"})
        now[0] += 6 * 86400
        v.session("new").placeholder_for("NewSecret77x", "secret")
        log.add(client="b", model="m", provider="p", account="c", verdict="sent", counts={}, cost_usd=0, request={"q": "b"})
        now[0] += 86400 + 3600
        gw = cloudroute.CloudGateway.__new__(cloudroute.CloudGateway)
        gk = gatekeeper.Gatekeeper(lambda *a: "", {})
        gw.vault, gw.log, gw._gks = v, log, {False: ("", gk)}
        gk._store("k", {"findings": []})
        gk._cache["k"][0] -= 8 * 86400
        gk._store("k2", {"findings": []})
        gw._read_lock, gw._read = threading.Lock(), {"old": ["a", time.time() - 8 * 86400], "new": ["b", time.time()]}
        gw.clean_up()
        self.assertEqual(list(gw._read), ["new"])                        # what was read in pictures
        self.assertEqual([r["client"] for r in log.list()], ["b"])
        self.assertEqual(list(v._sessions), ["new"])
        self.assertEqual(list(gk._cache), ["k2"])
        disk = b"".join(open(os.path.join(d, f), "rb").read() for f in os.listdir(d))
        self.assertNotIn(b"OldSecret77x", disk)
        self.assertIn(b"NewSecret77x", disk)


@unittest.skipUnless(browser.find(), "needs Chrome")
class OnThePage(Restart):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123"}

    def test_said_until_it_was_read(self):
        def damage():
            open(self.file("state.json"), "w").write("{")
        self.restart(damage)
        b = browser.Browser()
        self.addCleanup(b.close)
        b.look(1280, 900)
        url = f"http://127.0.0.1:{self.port}/dashboard"
        b.go(url, "document.querySelector('#mBody td')")
        self.assertFalse(b.js("return document.querySelector('#bad').offsetHeight"))                 # signed out
        b.js("await fetch('/api/login', { method: 'POST', body: JSON.stringify({ key: 'admin-key-for-tests-123' }) })")
        b.go(url, "document.querySelector('#bad').offsetHeight")
        self.assertIn("state.json was damaged", b.js("return document.querySelector('#badText').innerText"))
        for size in SIZES:
            b.look(*size)
            self.assertEqual(b.js(MEASURE)["wrong"], [], size)
            if os.environ.get("LLMPROXY_TEST_SHOTS") and size[0] in (375, 1280):
                b.js("document.querySelector('#bad').scrollIntoView({block: 'center', behavior: 'instant'}); await new Promise(r => setTimeout(r, 300))")
                b.shot(os.path.join(os.environ["LLMPROXY_TEST_SHOTS"], f"bad-{size[0]}.png"))
        b.press("document.querySelector('#badSeen')")
        b.wait("!document.querySelector('#bad').offsetHeight")
        b.go(url, "document.querySelector('#mBody td')")
        self.assertFalse(b.js("return document.querySelector('#bad').offsetHeight"))


class Hourly(ProxyCase):
    extra_env = {"LLM_PROXY_CLEAN_EVERY_SECONDS": "1"}

    def test_it_runs_while_the_proxy_runs(self):
        import sqlite3
        self.chat(Q8)
        self.state()
        db = os.path.join(self.tmp.name, "data", "requests.db")

        def count():
            c = sqlite3.connect(db, timeout=10)
            try:
                return c.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
            finally:
                c.close()
        self.wait_for(lambda: count() == 1)
        c = sqlite3.connect(db, timeout=10)
        c.execute("UPDATE requests SET ts = ts - 91 * 86400")
        c.commit()
        c.close()
        self.wait_for(lambda: count() == 0, timeout=5, msg="the old record goes")


if __name__ == "__main__":
    unittest.main()
