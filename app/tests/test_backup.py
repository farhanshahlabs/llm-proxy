"""Backup and restore (backup.py): everything that was set up comes back on an empty installation, and nothing in the file can be read.

End to end with two real proxies: one that was set up, and one that has just been installed, with a vault key and an admin key of its own."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accounts  # noqa: E402
import backup  # noqa: E402
import browser  # noqa: E402
import budget  # noqa: E402
from privacykit import secretbox  # noqa: E402
from test_browser import MEASURE, BrowserCase  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import PY, ProxyCase, Q4, free_port  # noqa: E402

OLD_VAULT = CloudCase.extra_env["PROXY_VAULT_KEY"]
NEW_ADMIN, NEW_VAULT = {"X-Admin-Key": "admin-key-of-the-new-one"}, "vault-key-of-the-new-one-987654"
MACHINE_KEY, PROVIDER_KEY, BROKER_KEY, WORD = "machine-key-Heron-31", "sk-fake-provider-key-1", "broker-password-Otter-9", "Project Kingfisher"


class BackupCase(CloudCase):
    def set_up_everything(self):
        for action, body in (("machines", {"name": "Attic", "url": f"http://127.0.0.1:{self.ports['m1']}"}), ("machines/settings", {"id": "attic", "api_key": MACHINE_KEY}),
                             ("categories", {"name": "translate", "models": [Q4], "priority": "low", "description": "Texts"}),
                             ("cloud/budgets", {"scope": "all", "unit": "usd", "period": "month", "limit": 12.5}),
                             ("cloud/gatekeeper", {"privacy": {"extra_words": [WORD]}}),
                             ("share/mqtt", {"host": "127.0.0.1", "port": 1, "user": "proxy", "password": BROKER_KEY, "enabled": False})):
            st, d = self.admin("POST", action, body)
            self.assertEqual(st, 200, (action, d))

    def raw(self, port, headers):
        """The backup file of the proxy at this port."""
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        c.request("GET", "/api/backup", headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        self.assertEqual(r.status, 200, data)
        self.assertRegex(r.getheader("Content-Disposition"), r'filename="llmproxy-backup-\d{4}-\d\d-\d\d\.llmproxy"')
        return data

    def new_install(self, vault=NEW_VAULT):
        self.new_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.new_dir.cleanup)
        cfg = os.path.join(self.new_dir.name, "config.json")
        with open(cfg, "w") as f:
            f.write("{}")
        self.new_port = free_port()
        self.new_env = dict(self.env, LLM_PROXY_CONFIG=cfg, LLM_PROXY_DATA_DIR=os.path.join(self.new_dir.name, "data"), LLM_PROXY_LISTEN_PORT=str(self.new_port),
                            LLM_PROXY_ADMIN_KEY=NEW_ADMIN["X-Admin-Key"], PROXY_VAULT_KEY=vault)
        self.start_new()

    def start_new(self):
        self.new = subprocess.Popen([PY, self.program], env=self.new_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_new, self.new)
        self.wait_for(lambda: self._req(self.new_port, "GET", "/api/state")[0] == 200, msg="the new proxy")

    @staticmethod
    def stop_new(p):
        if p.poll() is None:
            p.terminate()
            p.wait(10)

    def on_new(self, method, path, body=None, headers=None):
        return self._req(self.new_port, method, path, body, headers=headers or NEW_ADMIN)[:2]

    def restore(self, ask, data, vault_key=""):
        st, d = ask("POST", "/api/restore/check", {"file": base64.b64encode(data).decode(), "vault_key": vault_key})
        self.assertEqual(st, 200, d)
        got = ask("POST", "/api/restore/apply", {"id": d["id"]})
        self.assertEqual(got[0], 200, got)
        return d, got[1]


class TestNewComputer(BackupCase):
    def test_everything_works_on_an_empty_installation(self):
        self.set_up_everything()
        data = self.raw(self.port, {"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})
        self.new_install()
        self.assertEqual(self.on_new("GET", "/api/state")[1]["machines"], [])
        # Another vault key: it says so, and takes the old one once.
        st, d = self.on_new("POST", "/api/restore/check", {"file": base64.b64encode(data).decode()})
        self.assertEqual(st, 400)
        self.assertIn("another vault key", d["error"])
        seen, done = self.restore(self.on_new, data, OLD_VAULT)
        self.assertEqual((seen["in_file"]["machines"], seen["in_file"]["accounts"], seen["in_file"]["api_keys"], seen["in_file"]["budgets"], seen["in_file"]["cloud_on"]),
                         (["Attic", "m1", "m5"], ["fake-openai"], ["alice", "bob"], 1, True))
        self.assertEqual((seen["here"]["machines"], seen["here"]["accounts"], seen["here"]["cloud_on"], seen["notes"]), ([], [], False, []))
        self.everything_works()
        # On the disk of the new one no key can be read, and after a restart all of it is still there.
        folder = self.new_env["LLM_PROXY_DATA_DIR"]
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), "rb") as f:
                text = f.read()
            for secret in (MACHINE_KEY, PROVIDER_KEY, BROKER_KEY, OLD_VAULT):
                self.assertNotIn(secret.encode(), text, name)
        self.stop_new(self.new)
        self.start_new()
        self.everything_works()

    def everything_works(self):
        """With the new installation only."""
        self.wait_for(lambda: sum(m["online"] is True for m in self.on_new("GET", "/api/state")[1]["machines"]) == 3, msg="all machines")
        state = self.on_new("GET", "/api/state")[1]
        self.assertIn("translate", json.dumps(state["categories"]))
        alice = {"Authorization": "Bearer " + self.key}
        # The machine gets its key: only the attic is left to answer.
        for m in state["machines"]:
            self.assertEqual(self.on_new("POST", "/api/machines/enable", {"id": m["id"], "enabled": m["name"] == "Attic"})[0], 200)
        st, d = self.on_new("POST", "/v1/chat/completions", {"model": Q4, "messages": [{"role": "user", "content": "hi"}]}, alice)
        self.assertEqual(st, 200, d)
        self.assertEqual(self._req(self.ports["m1"], "GET", "/_hits")[1]["seen"][-1]["auth"], "Bearer " + MACHINE_KEY)
        for m in state["machines"]:
            self.on_new("POST", "/api/machines/enable", {"id": m["id"], "enabled": True})
        # The provider gets its key, and the word that is always hidden stays hidden.
        st, d = self.on_new("POST", "/v1/chat/completions", {"model": "gpt-6-luna", "messages": [{"role": "user", "content": f"ECHO {WORD} is late"}]}, alice)
        self.assertEqual(st, 200, d)
        self.assertIn(WORD, d["choices"][0]["message"]["content"])
        self.assertEqual(self.fake.last()["headers"]["authorization"], "Bearer " + PROVIDER_KEY)
        self.assertNotIn("Kingfisher", json.dumps(self.fake.last()["body"]))
        self.assertEqual([x["limit"] for x in self.on_new("GET", "/api/cloud/budgets")[1]["limits"]], [12.5])
        self.assertEqual(self.on_new("GET", "/api/share")[1]["mqtt"]["user"], "proxy")
        self.assertIn(BROKER_KEY.encode(), self.inside(self.raw(self.new_port, NEW_ADMIN), NEW_VAULT))
        # The admin key stays that of the new computer.
        self.assertEqual(self.on_new("GET", "/api/cloud/accounts", headers={"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})[0], 401)

    @staticmethod
    def inside(data, vault):
        import zlib
        head, _, sealed = data.partition(b"\n")
        return zlib.decompress(secretbox.Box(None, vault, salt=base64.b64decode(json.loads(head)["salt"])).open(sealed, head))

    def test_the_file_tells_nothing_without_the_vault_key(self):
        self.set_up_everything()
        data = self.raw(self.port, {"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})
        self.assertEqual(set(json.loads(data.partition(b"\n")[0])), {"format", "format_version", "made_by", "made_at", "salt", "key_id", "note"})
        for word in (MACHINE_KEY, PROVIDER_KEY, BROKER_KEY, OLD_VAULT, WORD, "Attic", "alice", "fake-openai", self.extra_env["LLM_PROXY_ADMIN_KEY"]):
            self.assertNotIn(word.encode(), data)
        inside = self.inside(data, OLD_VAULT)
        for word in (MACHINE_KEY, PROVIDER_KEY, BROKER_KEY):
            self.assertIn(word.encode(), inside)
        for word in (OLD_VAULT, self.extra_env["LLM_PROXY_ADMIN_KEY"]):               # neither of them is in it, not even encrypted
            self.assertNotIn(word.encode(), inside)


class TestSameComputer(BackupCase):
    def ask_old(self, method, path, body=None):
        return self.req(method, path, body, headers={"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})[:2]

    def now(self):
        return backup_view(self.ask_old("GET", "/api/state")[1], self.admin("GET", "cloud/accounts")[1], self.admin("GET", "cloud/budgets")[1])

    def test_a_mistake_is_undone_and_the_undoing_too(self):
        self.set_up_everything()
        good = self.now()
        data = self.raw(self.port, {"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})
        self.admin("DELETE", "machines", {"id": "attic"})
        self.admin("DELETE", "cloud/accounts", {"id": self.acc})
        self.admin("POST", "machines", {"name": "Wrong", "url": "http://127.0.0.1:9"})
        self.admin("POST", "cloud/budgets", {"scope": "all", "unit": "usd", "period": "day", "limit": 1})
        bad = self.now()
        self.assertNotEqual(good, bad)
        rev = self.req("GET", "/api/state", headers={"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})[2]["X-Rev"]
        _, done = self.restore(self.ask_old, data)
        self.assertEqual(self.now(), good)
        parts = self.ask_old("GET", f"/api/changes?since={rev}&wait=0")[1]["parts"]      # open pages show it without a reload
        self.assertLessEqual({"backends", "cloud_accounts", "budgets"}, set(parts))
        with open(os.path.join(self.env["LLM_PROXY_DATA_DIR"], done["copy"]), "rb") as f:
            before = f.read()
        self.restore(self.ask_old, before)
        self.assertEqual(self.now(), bad)
        self.restore(self.ask_old, data)
        copies = [n for n in os.listdir(self.env["LLM_PROXY_DATA_DIR"]) if n.startswith("before-restore-")]
        self.assertEqual(len(copies), backup.KEEP_COPIES, copies)

    def test_what_is_refused_changes_nothing(self):
        self.set_up_everything()
        good = self.now()
        data = self.raw(self.port, {"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})
        head, _, sealed = data.partition(b"\n")
        h = json.loads(head)
        middle = len(data) - len(sealed) // 2
        for name, wrong, key, why in (
                ("nothing", b"", "", "not a backup"), ("a picture", os.urandom(9000), "", "not a backup"), ("the statistics", b"\x1f\x8b" + os.urandom(99), "", "not a backup"),
                ("cut off", data[:-20], "", "cut off or was changed"), ("one bit", data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1:], "", "cut off or was changed"),
                ("another day", json.dumps(dict(h, made_at=5)).encode() + b"\n" + sealed, "", "cut off or was changed"),
                ("a newer proxy", json.dumps(dict(h, made_by="LocalLLMProxy 99.0.0")).encode() + b"\n" + sealed, "", "newer version"),
                ("a newer format", json.dumps(dict(h, format_version=2)).encode() + b"\n" + sealed, "", "newer version"),
                ("no salt", json.dumps(dict(h, salt="%")).encode() + b"\n" + sealed, "", "can't be opened"), ("a wrong key", data, "not-the-vault-key-at-all", "not the vault key"),
                ("a short key", data, "short", "too short")):
            with self.subTest(name):
                st, d = self.ask_old("POST", "/api/restore/check", {"file": base64.b64encode(wrong).decode(), "vault_key": key})
                self.assertEqual(st, 400, d)
                self.assertIn(why, d["error"])
        self.assertEqual(self.ask_old("POST", "/api/restore/check", {"file": "not base64!"})[0], 400)
        st, first = self.ask_old("POST", "/api/restore/check", {"file": base64.b64encode(data).decode()})
        st, second = self.ask_old("POST", "/api/restore/check", {"file": base64.b64encode(data).decode()})
        self.assertEqual(self.ask_old("POST", "/api/restore/apply", {"id": first["id"]})[0], 400)          # another one was opened since
        self.assertEqual(self.ask_old("POST", "/api/restore/apply", {"id": second["id"]})[0], 400)         # and a wrong try forgets it
        self.assertEqual(self.now(), good)

    def test_only_the_admin(self):
        for headers in ({}, {"Authorization": "Bearer " + self.key}, {"X-Admin-Key": "wrong-admin-key"}):
            self.assertEqual(self.req("GET", "/api/backup", headers=headers)[0], 401)
            for action in ("check", "apply"):
                self.assertEqual(self.req("POST", "/api/restore/" + action, {"file": "", "id": ""}, headers=headers)[0], 401)


def backup_view(state, accs, budgets):
    """What a person set up, without what the proxy measures."""
    return {"machines": sorted((m["id"], m["name"], m["url"]) for m in state["machines"]), "categories": state["categories"], "routes": state.get("routes"),
            "accounts": [(a["id"], a["label"], a["enabled"]) for a in accs["accounts"]], "limits": [(x["id"], x["limit"], x["period"]) for x in budgets["limits"]]}


class TestWithoutKeys(ProxyCase):
    def test_no_admin_key(self):
        self.assertEqual(self.req("GET", "/api/backup")[0], 403)
        self.assertEqual(self.req("POST", "/api/restore/check", {"file": ""})[0], 403)


class TestWithoutVaultKey(ProxyCase):
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123", "PROXY_VAULT_KEY": ""}

    def test_it_says_what_is_missing(self):
        st, d, _ = self.req("GET", "/api/backup", headers={"X-Admin-Key": "admin-key-for-tests-123"})
        self.assertEqual(st, 409)
        self.assertIn("PROXY_VAULT_KEY is not set", d["error"])


class FakeState:
    def __init__(self, data):
        self.data, self.lock, self.fails = data, threading.RLock(), 0

    def update(self, fn):
        if self.fails:
            self.fails -= 1
            raise OSError("disk gone")
        fn(self.data)


@unittest.skipUnless(secretbox.AESGCM, "needs the cryptography package")
class TestHalfway(unittest.TestCase):
    def test_all_or_nothing(self):
        """The last of the three parts fails: the first two are put back as they were, also a key that can't be read right now."""
        with tempfile.TemporaryDirectory() as d:
            box = secretbox.Box(d, "vault-key-for-tests-0123456789")
            acc = accounts.Accounts(d, box)
            one = acc.add("openai", "one", "sk-first-key-12345")
            limits = budget.Budgets(os.path.join(d, "requests.db"), d)
            limits.add_limit(limit=5)
            state = FakeState({"backends": {"a": {"name": "A", "api_key_sealed": "of another vault key"}}, "default_chain": ["x"]})
            b = backup.Backup(d, state, acc, limits, box, "4.10.0", "vault-key-for-tests-0123456789")
            data = b.make()[1]
            acc.add("openai", "two", "sk-second-key-1234")
            acc._find(one)["key"] = "of another vault key too"
            limits.set_limits([])
            state.data["default_chain"] = ["y"]
            was = json.dumps([acc.raw(), limits.limits(), state.data])
            seen = b.check(data)
            self.assertIn("machine A can't be read", seen["notes"][0])
            state.fails = 1
            with self.assertRaisesRegex(backup.Refused, "as they were before"):
                b.apply(seen["id"])
            self.assertEqual(json.dumps([acc.raw(), limits.limits(), state.data]), was)
            b.apply(b.check(data)["id"])
            self.assertEqual((state.data["default_chain"], [a["label"] for a in acc.list()], len(limits.limits()), acc.key_of(one)), (["x"], ["one"], 1, "sk-first-key-12345"))
            old = b.check(data)
            b.checked["until"] = time.time() - 1
            with self.assertRaisesRegex(backup.Refused, "too long ago"):
                b.apply(old["id"])


@unittest.skipUnless(browser.find(), "needs Chrome or Chromium")
class TestPage(BrowserCase):
    def test_download_and_restore_on_the_page(self):
        b, shots = self.b, os.environ.get("LLMPROXY_TEST_SHOTS")
        b.look(1280, 900)
        b.go(self.url + "/chat", "document.querySelector('#model option')")
        b.js(f"await fetch('/api/login', {{ method: 'POST', body: JSON.stringify({{ key: '{self.extra_env['LLM_PROXY_ADMIN_KEY']}' }}) }})")
        b.go(self.url + "/settings#history", "document.querySelector('#bkGo') && document.querySelector('#steps li')")
        # The file that the button gives, put into the field as if it was chosen.
        b.js("""const f = await (await fetch(document.querySelector('#bkGo').href)).blob(), d = new DataTransfer(); d.items.add(new File([f], 'x.llmproxy'));
                await fetch('/api/machines/enable', { method: 'POST', body: JSON.stringify({ id: 'laptop', enabled: false }) });
                const i = document.querySelector('#rsFile'); i.files = d.files; i.dispatchEvent(new Event('change'));""")
        b.wait("document.querySelector('#rsOut button')")
        text = b.js("return document.querySelector('#rsOut').innerText")
        for word in ("In the backup", "Here now", "studio", "laptop"):
            self.assertIn(word, text)
        for width, height in ((1280, 900), (375, 812)):
            b.look(width, height)
            time.sleep(0.3)
            got = b.js(MEASURE)
            self.assertEqual(got["wrong"], [], width)
            if shots:
                b.js("document.querySelector(innerWidth > 720 ? '#bkGo' : '#rsFile').closest('.card').scrollIntoView()")
                b.shot(os.path.join(shots, f"backup-{width}.png"))
        b.look(1280, 900)
        other, row = b.window(), "[...document.querySelectorAll('#trPlaces tr')].some(r => r.textContent.includes('laptop') && %sr.textContent.includes('paused'))"
        paused, works = row % "", row % "!"
        other.look(1280, 900)
        other.go(self.url + "/settings#models", paused)
        b.wait(paused)
        b.press("document.querySelector('#rsOut button')")
        b.wait("document.querySelector('#rsMsg').textContent.startsWith('Done.')")
        b.wait(works, 3)                      # without a reload, here and in another window
        other.wait(works, 6)
        self.assertEqual(other.errors, [])
        self.assertIs(self.req("GET", "/api/state", headers={"X-Admin-Key": self.extra_env["LLM_PROXY_ADMIN_KEY"]})[1]["machines"][0]["enabled"], True)
        self.assertEqual([m["name"] for m in self.state()["machines"] if not m["enabled"]], [])
        self.assertEqual(b.errors, [])


if __name__ == "__main__":
    unittest.main()
