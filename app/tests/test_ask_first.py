"""Ask first (asking.py): the first requests of a new program wait until the owner has seen what would be sent. And both new lists in a real browser."""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asking  # noqa: E402
import browser  # noqa: E402
from test_browser import MEASURE  # noqa: E402
from test_cloud_e2e import ADMIN, CloudCase  # noqa: E402


class TestWaiting(unittest.TestCase):
    """The part that waits, without a proxy and with a clock of its own."""

    def setUp(self):
        self.now = 1000.0
        self.a = asking.Asking(clock=lambda: self.now)
        self.stale = self.gone = False

    def start(self, key="k", minutes=5):
        got = []
        t = threading.Thread(target=lambda: got.append(self.a.wait(key, "alice", ["m"], {"x": 1}, {"verdict": "sent"}, [], minutes, 3, lambda: self.stale, lambda: self.gone)), daemon=True)
        n = self.a.count()
        t.start()
        until = time.time() + 5
        while self.a.count() == n and time.time() < until:
            time.sleep(0.01)
        return lambda: (t.join(5), got and got[0])[1]

    def test_answers(self):
        for answer in ("send", "local", "always"):
            end = self.start()
            no = self.a.view()["waiting"][0]["id"]
            self.assertTrue(self.a.answer(no, answer))
            self.assertFalse(self.a.answer(no, "send"), "the second device comes too late")
            self.assertEqual(end(), answer)
            self.assertFalse(self.a.answer(no, "send"))

    def test_always_is_for_all_of_this_program_only(self):
        one, two, other = self.start("k"), self.start("k"), self.start("other")
        self.a.answer(self.a.view()["waiting"][0]["id"], "always")
        self.assertEqual((one(), two()), ("always", "always"))
        self.assertEqual(self.a.count(), 1)
        self.a.free("other")
        self.assertEqual(other(), "always")

    def test_time_is_over_and_then_it_is_quiet(self):
        end = self.start()
        self.now += 301
        self.assertEqual(end(), "late")
        self.assertTrue(self.a.quiet("k", "alice"))
        self.assertFalse(self.a.quiet("other", "bob"))
        self.assertEqual([(q["client"], q["missed"]) for q in self.a.view()["quiet"]], [("alice", 2)])
        self.assertTrue(self.a.again("k"))
        self.assertFalse(self.a.quiet("k", "alice"))
        end = self.start()
        self.now += 301
        end()
        self.now += asking.QUIET + 1
        self.assertFalse(self.a.quiet("k", "alice"))
        self.assertEqual(self.a.view()["quiet"], [])

    def test_one_message_per_program(self):
        self.assertTrue(self.a.tell("k"))
        self.assertFalse(self.a.tell("k"))
        self.assertTrue(self.a.tell("other"))
        self.now += asking.AGAIN - 1
        self.assertFalse(self.a.tell("k"))
        self.now += 1
        self.assertTrue(self.a.tell("k"))                       # after 15 minutes without an answer
        for done in (lambda: self.a.answer(self.a.view()["waiting"][0]["id"], "send"), lambda: self.a.free("k"), lambda: self.a.again("k")):
            end = self.start()
            self.a.tell("k")
            self.assertFalse(self.a.tell("k"))
            done()
            self.assertTrue(self.a.tell("k"))
            self.a.free("k")
            end()
        for i in range(asking.MOST):
            self.start(f"k{i}")
        self.assertFalse(self.a.tell("new"))                    # no place left: it doesn't wait, so there is nothing to look at

    def test_a_yes_to_another_text_does_not_count(self):
        for answer, want in (("send", "stale"), ("local", "local")):
            end = self.start()
            with self.a.turn:
                self.stale = True
                self.a._waiting[self.a._no]["answer"] = answer
            self.assertEqual(end(), want)
            self.stale = False

    def test_the_program_left(self):
        end = self.start()
        self.gone = True
        self.assertEqual(end(), "gone")
        self.assertEqual(self.a.view(), {"waiting": [], "quiet": []})

    def test_never_more_than_the_most(self):
        ends = [self.start(str(i)) for i in range(asking.MOST)]
        self.assertEqual(self.a.wait("x", "x", ["m"], {}, {}, [], 5, 3, lambda: False, lambda: False), "full")
        for i in range(asking.MOST):
            self.a.free(str(i))
        self.assertEqual({e() for e in ends}, {"always"})


class AskCase(CloudCase):
    def setUp(self):
        super().setUp()
        self.key_id = next(k["id"] for k in self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]["approved"] if k["name"] == "alice")
        self.assertEqual(self.admin("POST", "cloud/ask", {"key": self.key_id, "ask": True})[0], 200)

    def go(self, text, **more):
        got = {}

        def run():
            try:
                got["r"] = self.req("POST", "/v1/chat/completions", dict({"model": "gpt-6-luna", "messages": [{"role": "user", "content": text}]}, **more),
                                    headers={"Authorization": "Bearer " + self.key}, timeout=100)
            except OSError as e:
                got["r"] = (0, str(e), {})
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return lambda: (t.join(30), got.get("r"))[1]

    def waiting(self, n=1):
        until = time.time() + 15
        while True:
            d = self.admin("GET", "cloud/ask")[1]
            if len(d["waiting"]) == n or time.time() > until:
                self.assertEqual(len(d["waiting"]), n)
                return d["waiting"]
            time.sleep(0.05)

    def left(self):
        return next(k for k in self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]["approved"] if k["name"] == "alice").get("ask_left")


class TestThroughTheProxy(AskCase):
    def test_nothing_leaves_before_the_yes_and_it_leaves_as_shown(self):
        for n, stream in ((3, False), (2, True), (1, False)):
            end = self.go(f"hello number {n}, the password: Sunflower-77-xyz", stream=stream)
            w = self.waiting()[0]
            self.assertEqual((w["client"], w["models"], w["left"], w["verdict"]), ("alice", ["gpt-6-luna"], n, "anonymised"))
            self.assertNotIn("request", w)
            self.assertEqual(self.req("GET", "/api/state", headers=ADMIN)[1]["asking"], 1)
            shown = self.admin("GET", f"cloud/ask?id={w['id']}")[1]["request"]
            time.sleep(0.7)
            self.assertEqual(len(self.sent()), 3 - n, "nothing left while it waits")
            self.assertNotIn("Sunflower", json.dumps(shown))
            self.assertEqual(self.admin("POST", "cloud/ask", {"id": w["id"], "answer": "send"})[0], 200)
            self.assertEqual(end()[0], 200)
            self.assertEqual(self.sent()[-1]["body"]["messages"], shown["messages"])
            self.assertEqual(self.admin("POST", "cloud/ask", {"id": w["id"], "answer": "send"})[0], 404)
        self.assertIsNone(self.left())
        self.assertEqual(self.ask("the fourth")[0], 200)           # known by now
        self.assertEqual(len(self.sent()), 4)

    def test_no_means_a_local_model(self):
        end = self.go("hello")
        self.assertEqual(self.admin("POST", "cloud/ask", {"id": self.waiting()[0]["id"], "answer": "local"})[0], 200)
        st, data, headers = end()
        self.assertEqual(st, 200, data)
        self.assertIn("answered it locally", headers["X-LocalLLM-Note"])
        self.assertEqual((self.sent(), self.left()), ([], 3))
        self.assertEqual(self.admin("GET", "cloud/log")[1]["entries"][0]["reason"], "You had this request answered by a local model.")

    def test_do_not_ask_again(self):
        ends = [self.go("hello"), self.go("hello again")]
        self.admin("POST", "cloud/ask", {"id": self.waiting(2)[0]["id"], "answer": "always"})
        self.assertEqual([e()[0] for e in ends], [200, 200])
        self.assertIsNone(self.left())
        self.assertEqual(len(self.sent()), 2)

    def test_a_word_pressed_while_it_waits_is_hidden_in_this_very_request(self):
        end = self.go("please write to Rosamund")
        w = self.waiting()[0]
        self.assertEqual(w["words"], ["Rosamund"])
        self.assertEqual(self.admin("POST", "cloud/ask", {"id": w["id"], "hide": "password"})[0], 400)       # only what is in the list
        self.assertEqual(self.admin("POST", "cloud/ask", {"id": w["id"], "hide": "Rosamund"})[0], 200)
        until = time.time() + 15
        while time.time() < until:
            d = self.admin("GET", "cloud/ask")[1]["waiting"]
            if d and d[0]["id"] != w["id"]:
                break
            time.sleep(0.05)
        self.assertEqual((d[0]["words"], d[0]["verdict"], d[0]["left"]), ([], "anonymised", 3))
        self.assertEqual(self.sent(), [])
        self.admin("POST", "cloud/ask", {"id": d[0]["id"], "answer": "send"})
        self.assertEqual(end()[0], 200)
        self.assertNotIn("rosamund", json.dumps(self.sent()[-1]["body"]).lower())

    def test_no_answer_in_time(self):
        self.assertEqual(self.admin("POST", "cloud/ask", {"minutes": 1})[0], 200)
        end = self.go("hello")
        self.waiting()
        st, data, headers = self.late(end)
        self.assertEqual(st, 200, data)
        self.assertIn("nobody answered within 1 minute)", headers["X-LocalLLM-Note"])
        begun = time.time()
        self.assertEqual(self.ask("and another")[0], 200)          # doesn't wait as well
        self.assertLess(time.time() - begun, 10)
        q = self.admin("GET", "cloud/ask")[1]["quiet"]
        self.assertEqual([(x["client"], x["missed"]) for x in q], [("alice", 2)])
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.admin("POST", "cloud/ask", {"key": self.key_id, "again": True})[0], 200)
        end = self.go("and now")
        self.admin("POST", "cloud/ask", {"id": self.waiting()[0]["id"], "answer": "send"})
        self.assertEqual(end()[0], 200)
        self.assertEqual(len(self.sent()), 1)

    def late(self, end):
        until = time.time() + 80
        while time.time() < until:
            if not self.admin("GET", "cloud/ask")[1]["waiting"]:
                break
            time.sleep(1)
        return end()

    def test_a_key_that_was_taken_away_meanwhile(self):
        end = self.go("hello")
        w = self.waiting()[0]
        self.req("POST", "/api/keys/update", {"id": self.key_id, "cloud": False}, headers=ADMIN)
        self.admin("POST", "cloud/ask", {"id": w["id"], "answer": "send"})
        self.assertEqual(end()[0], 200)
        self.assertEqual(self.sent(), [])

    def test_cloud_models_switched_off_meanwhile(self):
        end = self.go("hello")
        w = self.waiting()[0]
        self.admin("POST", "cloud/enable", {"enabled": False})
        self.admin("POST", "cloud/ask", {"id": w["id"], "answer": "send"})
        self.assertEqual(end()[0], 200)
        self.assertEqual(self.sent(), [])

    def test_new_programs_ask_if_the_owner_wants_that(self):
        make = lambda name: self.req("POST", "/api/keys/create", {"name": name, "cloud": True}, headers=ADMIN)[1]["id"]  # noqa: E731
        row = lambda i: next(k for k in self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]["approved"] if k["id"] == i).get("ask_left")  # noqa: E731
        before = make("before")
        self.assertIsNone(row(before))
        self.assertEqual(self.admin("POST", "cloud/ask", {"new": True})[0], 200)
        after = make("after")
        self.assertEqual((row(before), row(after)), (None, 3))
        self.req("POST", "/api/keys/update", {"id": before, "weight": 2}, headers=ADMIN)       # changing something else isn't new
        self.assertIsNone(row(before))
        self.req("POST", "/api/keys/update", {"id": after, "weight": 2}, headers=ADMIN)
        self.assertEqual(row(after), 3)
        for on in (False, True):                                   # allowed anew
            self.req("POST", "/api/keys/update", {"id": before, "cloud": on}, headers=ADMIN)
        self.assertEqual(row(before), 3)
        self.admin("POST", "cloud/ask", {"key": before, "ask": False})
        self.assertIsNone(row(before))

    def test_only_the_admin_and_only_sense(self):
        for who in ({}, {"Authorization": "Bearer " + self.key}):
            self.assertEqual(self.req("GET", "/api/cloud/ask", headers=who)[0], 401)
            self.assertEqual(self.req("POST", "/api/cloud/ask", {"new": False}, headers=who)[0], 401)
            self.assertFalse(self.req("GET", "/api/state", headers=who)[1].get("asking"))
        for wrong, code in (({}, 400), ({"new": 1}, 400), ({"minutes": 0}, 400), ({"minutes": 61}, 400), ({"minutes": True}, 400), ({"id": 99, "answer": "send"}, 404),
                            ({"id": True}, 400), ({"key": "key:nobody", "ask": True}, 404), ({"key": "key:nobody", "again": True}, 404)):
            self.assertEqual(self.admin("POST", "cloud/ask", wrong)[0], code, wrong)
        for q in ("id=99", "id=x", "id=" + "9" * 30, "id=-1"):
            self.assertEqual(self.admin("GET", "cloud/ask?" + q)[0], 404, q)


@unittest.skipUnless(browser.find(), "needs Chrome or Chromium")
class TestOnThePages(AskCase):
    def setUp(self):
        super().setUp()
        self.b = browser.Browser()
        self.addCleanup(self.b.close)
        self.url = f"http://127.0.0.1:{self.port}"
        self.b.look(375, 812)
        self.b.go(self.url + "/chat", "document.querySelector('#model option')")
        self.b.js("await fetch('/api/login', { method: 'POST', body: JSON.stringify({ key: 'admin-key-for-tests-123' }) })")

    def settings(self):
        self.b.go(self.url + "/settings#activity", "document.querySelector('#clBody td')")

    def wait(self, what, seconds=15):
        until = time.time() + seconds
        while time.time() < until:
            if self.b.js(f"return !!({what})"):
                return
            time.sleep(0.1)
        self.fail(f"never: {what}; the card: " + str(self.b.js("return document.querySelector('#askCard').innerText")))

    def press(self, text, within="document"):
        self.b.js(f"const b = [...{within}.querySelectorAll('button')].find(x => (x.innerText.trim() === {text!r} || x.getAttribute('aria-label') === {text!r}) && x.offsetParent); b.click()")

    def test_approve_on_a_phone_without_a_reload(self):
        self.settings()
        self.assertTrue(self.b.js("return document.querySelector('#askCard').hidden"))
        end = self.go("please write to Rosamund about the password: Sunflower-77-xyz")
        self.wait("!document.querySelector('#askCard').hidden && /Rosamund/.test(document.querySelector('#askList').innerText)")
        self.assertRegex(self.b.js("return document.querySelector('#askList').innerText"), r"alice\s+to gpt-6-luna[\s\S]+(minutes|seconds) left")
        self.assertEqual(self.b.js(MEASURE)["wrong"], [])
        self.press("Always hide Rosamund")
        self.wait("!document.querySelector('.askwords') && document.querySelector('.askbox')")
        self.press("See all of it")
        self.wait("document.querySelector('.askbox pre')")
        seen = self.b.js("return document.querySelector('.askbox pre').innerText")
        self.assertNotIn("Rosamund", seen)
        self.assertNotIn("Sunflower", seen)
        self.assertIn("please write to", seen)
        self.assertEqual(self.b.js(MEASURE)["wrong"], [])
        self.press("Send it")
        self.assertEqual(end()[0], 200)
        self.wait("document.querySelector('#askCard').hidden")
        self.assertNotIn("Rosamund", json.dumps(self.sent()[-1]["body"]))
        self.assertEqual(self.b.errors, [])

    def test_the_dashboard_says_it_and_leads_there(self):
        self.b.go(self.url + "/dashboard", "document.querySelector('#machineList td')")
        self.assertTrue(self.b.js("return document.querySelector('#asking').hidden"))
        end = self.go("hello")
        self.wait_for(lambda: self.b.js("return !document.querySelector('#asking').hidden"), msg="the line on the dashboard")
        self.b.js("document.querySelector('#asking a').click()")
        self.wait_for(lambda: self.b.js("return !!document.querySelector('.askbox')"), msg="the request on the Settings page")
        self.press("Answer locally")
        self.assertEqual(end()[0], 200)
        self.assertEqual(self.sent(), [])

    def test_the_switches(self):
        self.settings()
        self.b.js("document.querySelector('#askNew').click(); const m = document.querySelector('#askMin'); m.value = 9; m.dispatchEvent(new Event('input', { bubbles: true })); document.querySelector('#askSave').click()")
        self.wait_for(lambda: (lambda d: (d["new"], d["minutes"]))(self.admin("GET", "cloud/ask")[1]) == (True, 9), msg="saved")
        self.b.js("document.querySelector('[aria-label=\"alice asks first\"]').click()")
        self.wait_for(lambda: self.left() is None, msg="alice isn't asked about")
        self.assertEqual(self.ask("hello")[0], 200)

    def test_new_words(self):
        self.admin("POST", "cloud/ask", {"key": self.key_id, "ask": False})
        self.assertEqual(self.ask("please write to Rosamund in Exampleton")[0], 200)
        for size in ((375, 812), (820, 1180), (1280, 900)):
            self.b.look(*size)
            self.settings()
            self.wait("/Rosamund/.test(document.querySelector('#fwBody').innerText)")
            self.assertEqual(self.b.js(MEASURE)["wrong"], [], size)
        self.press("View the request with Rosamund")
        self.wait("/Exampleton/.test(document.querySelector('#logDetail').innerText)")
        self.press("Always hide Rosamund")
        self.wait("!/Rosamund/.test(document.querySelector('#fwBody').innerText)")
        self.assertIn("Rosamund is always hidden", self.b.js("return document.querySelector('#fwMsg').innerText"))
        self.press("I have looked at these")
        self.wait("/Nothing new/.test(document.querySelector('#fwBody').innerText)")
        self.b.js("document.querySelector('#fwAll').click()")
        self.wait("/Exampleton/.test(document.querySelector('#fwBody').innerText)")
        self.assertEqual(self.ask("say hello to Philippa")[0], 200)                # shows up by itself
        self.wait("/Philippa/.test(document.querySelector('#fwBody').innerText)")
        self.assertEqual(self.b.errors, [])


if __name__ == "__main__":
    unittest.main()
