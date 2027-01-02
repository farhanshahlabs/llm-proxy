"""The privacy check can't be frozen, and if it were, nobody else would notice."""
import os
import random
import signal
import subprocess
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
from privacykit import checker  # noqa: E402
from privacykit import gatekeeper  # noqa: E402
from privacykit import sanitize  # noqa: E402
from privacykit import vault  # noqa: E402
from test_cloud_e2e import CloudCase, ADMIN  # noqa: E402


def body(text):
    return {"model": "m", "messages": [{"role": "user", "content": text}]}


PATTERNS = r'''
import importlib, re, sys, time
SIZE = 300000
UNITS = ["\\", "a", "1", " ", "\"", "(", "<", "a:", "\\\"", "a@", "password ", "password=", "<think>", "a.", "é", "1 ", "- a:", "WIFI:a:"]
seen = {}
def walk(o, name, depth=0):
    if isinstance(o, re.Pattern): seen.setdefault((o.pattern, o.flags), (name, o))
    elif depth < 4 and isinstance(o, dict): [walk(v, "%s[%s]" % (name, k), depth + 1) for k, v in o.items()]
    elif depth < 4 and isinstance(o, (list, tuple, set)) and len(o) < 3000: [walk(v, "%s[%d]" % (name, i), depth + 1) for i, v in enumerate(o)]
for m in ("sanitize", "smarthome", "telling", "personal", "spelled", "names", "figures", "links", "restore", "outgoing", "gatekeeper", "images", "vault"):
    mod = importlib.import_module(m if m == "figures" else "privacykit." + m)
    for k, v in list(vars(mod).items()):
        if not isinstance(v, type(sys)): walk(v, m + "." + k)
def took(rx, u, size):
    t, t0 = (u * size)[:size] + "\x01B", time.process_time()
    for _ in rx.finditer(t.encode() if isinstance(rx.pattern, bytes) else t): pass
    return time.process_time() - t0
for name, rx in seen.values():
    if name in ONE_ITEM: continue
    for u in UNITS:
        print(name, repr(u), flush=True)
        long = took(rx, u, SIZE)
        # Over 2 s it is measured against a quarter of the text: 4 times as long is in proportion, 16 times is what freezes a proxy.
        if long > 2 and (long > 4 or long > 8 * took(rx, u, SIZE // 4)): sys.exit("slow")
print(len(seen), "patterns")
'''


def children(pid):
    """Its child processes. The Docker image has neither ps nor pgrep, but /proc."""
    if not os.path.isdir("/proc/self"):
        return [int(x) for x in subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()]
    out = []
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{p}/stat") as f:
                if int(f.read().rsplit(")", 1)[1].split()[1]) == pid:
                    out.append(int(p))
        except OSError:                      # gone meanwhile
            pass
    return out


def environment(pid):
    if not os.path.isdir("/proc/self"):
        return subprocess.run(["ps", "eww", str(pid)], capture_output=True, text=True).stdout
    out = ""
    for part in ("cmdline", "environ"):
        with open(f"/proc/{pid}/{part}") as f:
            out += f.read()
    return out


def runs(pid):
    """Not one that has ended, and of which only the entry is left because nobody asked for its result (a container without --init)."""
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return not os.path.isdir("/proc/self")
    except ProcessLookupError:
        return False


class Slow(unittest.TestCase):
    """Times are the process's own work, so a busy computer doesn't matter."""

    def quick(self, text, settings=None, limit=2.0):
        t = time.process_time()
        sanitize.scan_request(body(text), settings or {})
        self.assertLess(time.process_time() - t, limit, repr(text[:30]))

    def test_long_rows(self):
        for text in ("\\" * 300000, "é" * 100000, "password:" * 12000, "password=" * 12000, "a" * 100000 + "B"):
            self.quick(text, limit=4)
        self.quick("rosewood" * 12000, {"extra_words": ["Rosewood"]}, limit=4)

    def test_one_long_word(self):
        """61 letters were enough: every way to cut the word into pieces was tried."""
        for word in ("a" * 60 + "B", "A" * 60 + "_b", "1" * 60 + "x", "abCd" * 20 + "E", "ABc" * 20 + "1D"):
            self.quick("the word " + word + " stands here", limit=1)

    def test_every_pattern(self):
        # Applied to a list in one line or the text of a WiFi code, at most 7,200 characters, never to a whole text.
        code = PATTERNS.replace("ONE_ITEM", repr(("sanitize._LIST_ITEM", "sanitize._WIFI_FIELD")))
        try:
            r = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(HERE), capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired as e:
            self.fail("stuck at " + (e.stdout or b"").decode().strip().rsplit("\n", 1)[-1])
        self.assertEqual(r.returncode, 0, r.stdout.strip().rsplit("\n", 1)[-1] + r.stderr[-300:])
        self.assertGreater(int(r.stdout.split()[-2]), 300)

    def test_thoughts(self):
        f = gatekeeper.without_thoughts
        self.assertEqual(f("a<think>b</think>c<THINK>d<think>e</think>f</think>g"), "acf</think>g")
        self.assertEqual(f("a<think>b"), "a<think>b")
        self.assertEqual(f(None), "")
        t = time.process_time()
        f("<think>" * 50000)
        self.assertLess(time.process_time() - t, 1)


class Apart(unittest.TestCase):
    def setUp(self):
        self.checker = checker.Checker()
        self.addCleanup(self.checker.close)
        self.vault = vault.Vault(None, None)

    def test_the_same_as_in_one_process(self):
        rnd = random.Random(3)
        parts = ["my wifi password is Sunflower77x", "192.168.1.20", "hello", "maija@example.org", "secrets", "4471", "token: ghp_" + "a1B2" * 9, "\ud800", "漢"]
        for n in range(20):
            text = " ".join(rnd.choice(parts) for _ in range(8))
            here, there = self.vault.session(f"a{n}"), self.vault.session(f"b{n}")
            at = self.checker.at("x", n)
            scan = at.scan_request(body(text), {})
            self.assertEqual(scan, sanitize.scan_request(body(text), {}))
            new, report, left, still = at.replaced(body(text), there, scan["findings"], {})
            self.assertEqual((new, report), sanitize.anonymise_request(body(text), here, scan["findings"], {}))
            self.assertEqual((left, still), (sanitize.final_check(new, {}, here), sanitize.leftovers(new, scan["findings"])))
            self.assertEqual(there.mappings(), here.mappings())
        self.assertEqual(len(self.checker._idle), 1)              # one after the other needs one process

    def test_it_gets_no_keys(self):
        os.environ["PROXY_VAULT_KEY"] = "not-for-the-check-0123456789"
        self.addCleanup(os.environ.pop, "PROXY_VAULT_KEY")
        self.checker.at("x").scan_request(body("hi"), {})
        env = environment(self.checker._idle[0].proc.pid)
        self.assertIn("privacykit.checker", env)
        self.assertNotIn("not-for-the-check", env)

    def test_a_check_that_fails_stays_local_and_says_nothing_of_the_text(self):
        with self.assertRaises(checker.Kept) as e:
            self.checker.at("x").scan_request(body("hi"), "no settings, Sunflower77x")
        self.assertIn("failed", e.exception.reason)
        self.assertNotIn("Sunflower77x", e.exception.reason)
        self.assertEqual(self.checker.at("x").scan_request(body("hi"), {})["verdict"], "send")

    def test_a_process_that_is_gone(self):
        self.checker.at("x").scan_request(body("hi"), {})
        w = self.checker._idle[0]
        w.proc.kill()
        w.proc.wait()
        self.assertEqual(self.checker.at("x").scan_request(body("hi"), {})["verdict"], "send")

    def test_the_session_is_free_again_after_a_stop_in_the_middle(self):
        """The process dies while it holds the conversation."""
        s = self.vault.session("c")
        real = s.reserve_existing

        def dies(text):
            self.checker_pid.kill()
            return real(text)
        at = self.checker.at("x")
        found = at.scan_request(body("ip 192.168.1.20"), {})["findings"]
        self.checker_pid = self.checker._idle[0].proc
        s.reserve_existing = dies
        with self.assertRaises(checker.Kept):
            at.replaced(body("ip 192.168.1.20"), s, found, {})
        free = []
        t = threading.Thread(target=lambda: free.append(s.placeholder_for("192.168.1.20", "ip")))
        t.start()
        t.join(5)
        self.assertTrue(free)

    def test_one_client_does_not_take_all(self):
        order = [self.checker._take("a", 1, 5) for _ in range(checker.FOR_ONE)]
        t = time.time()
        with self.assertRaises(checker.Kept):
            self.checker._take("a", 1, 0.3)
        self.assertGreater(time.time() - t, 0.25)
        order.append(self.checker._take("b", 1, 0.3))
        for who, w in zip("aab", order):
            self.checker._give(who, w)
        self.assertEqual((len(self.checker._idle), self.checker._busy), (3, {}))


@unittest.skipUnless(hasattr(signal, "SIGSTOP"), "stops a process by a signal that Windows doesn't have")
class Stuck(CloudCase):
    extra_env = dict(CloudCase.extra_env, LLM_PROXY_CHECK_SECONDS="4")

    def workers(self):
        return children(self.proxy.pid)

    def test_the_others_are_answered(self):
        key2 = self.req("POST", "/api/keys/create", {"name": "carol", "cloud": True}, headers=ADMIN)[1]["key"]
        self.assertEqual(self.ask("hello")[0], 200)
        pid, = self.workers()
        os.kill(pid, signal.SIGSTOP)                 # a check that doesn't come to an end
        got = []
        t = threading.Thread(target=lambda: got.append(self.ask("hello again")))
        t0 = time.time()
        t.start()
        time.sleep(0.5)
        st, data, _ = self.ask("me too", key=key2)
        self.assertEqual((st, data["model"]), (200, "gpt-6-luna"))
        self.assertEqual(self.req("GET", "/api/state")[0], 200)
        self.assertLess(time.time() - t0, 4)
        self.assertFalse(got)
        t.join(20)
        st, data, headers = got[0]
        self.assertEqual(st, 200)
        self.assertTrue(data["choices"][0]["message"]["content"].startswith("m5:"))          # a local machine answered
        self.assertIn("took too long", headers["X-LocalLLM-Note"])
        self.assertNotIn(pid, self.workers())
        self.assertEqual(sum("hello again" in str(r["body"]) for r in self.sent()), 0)
        st, data, _ = self.ask("and now")
        self.assertEqual((st, data["model"]), (200, "gpt-6-luna"))

    def test_none_is_left_behind(self):
        self.ask("hello")
        pids = self.workers()
        self.assertTrue(pids)
        self.proxy.kill()
        self.proxy.wait()
        time.sleep(1)
        self.assertEqual([pid for pid in pids if runs(pid)], [])


if __name__ == "__main__":
    unittest.main()
