"""Words and field names that left for the first time (firsts.py): what counts as new, what is kept of it, and how long."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import firsts  # noqa: E402
from privacykit import sanitize  # noqa: E402
from privacykit import secretbox  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402

DAY = 86400


def texts(body):
    return sanitize._texts(body, with_light=True)


def chat(*contents, **more):
    return dict({"messages": [{"role": "user", "content": c} for c in contents]}, **more)


class TestWords(unittest.TestCase):
    def words(self, body, kind="word"):
        return {v[0]: v[1] for (k, _), v in firsts.words_of(texts(body)).items() if k == kind}

    def test_words(self):
        w = self.words(chat("The dog of Rosamund barks. The dog's name is Jean-Luc, the address NAS2 42 7."))
        self.assertEqual({x for x, plain in w.items() if not plain}, {"Rosamund", "Jean-Luc", "NAS2"})
        self.assertTrue(w["dog"])
        self.assertNotIn("42", w)
        self.assertTrue(w["The"], "also written in small letters, so no name")

    def test_other_scripts(self):
        w = self.words(chat("Väinämöinen soittaa. Меня зовут Алёна. שמי נועה. मेरा नाम अनीता है"))
        for name in ("Väinämöinen", "Алёна", "נועה", "अनीता"):
            self.assertIn(name, w)
            self.assertFalse(w[name], name)
        self.assertTrue(w["soittaa"] and w["зовут"])

    def test_no_placeholders_pictures_ids_or_endless_strings(self):
        body = chat("__PERSON_1__ wrote to __EMAIL_ADDRESS_2__ data:text/plain;base64,QUJDREVG and " + "x" * 200)
        body["messages"] += [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,Zm9vYmFy"}}]},
                             {"role": "tool", "tool_call_id": "call_Zebra99", "content": "ok"}]
        self.assertEqual(set(self.words(body)) - {"wrote", "to", "and", "ok"}, set())

    def test_field_names(self):
        call = {"id": "c1", "type": "function", "function": {"name": "save", "arguments": json.dumps({"garden gate": {"latchCode": "open"}})}}
        body = chat('here: {"birthPlace": "x", "n": 1}')
        body["messages"].append({"role": "assistant", "content": None, "tool_calls": [call]})
        self.assertEqual(set(self.words(body, "field")), {"garden gate", "latchCode", "birthPlace"})

    def test_a_large_request_is_quick(self):
        for text in ("Word%d other " * 1, "a-" * 300000, '"' * 300000, "'a b" * 150000, "data:" * 100000, "__A" * 150000):
            body = chat(" ".join("Word%d" % i for i in range(60000)) if "%d" in text else text)
            t = time.process_time()
            firsts.words_of(texts(body))
            self.assertLess(time.process_time() - t, 3, text[:10])


@unittest.skipUnless(secretbox.AESGCM, "the cloud features need the cryptography package")
class TestList(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now = 1_800_000_000
        self.path = os.path.join(self.dir.name, "r.db")
        self.box = secretbox.Box(self.dir.name, "vault-key-for-tests-0123456789")
        self.f = self.open()

    def open(self, box=None):
        return firsts.Firsts(self.path, box or self.box, texts, clock=lambda: self.now)

    def send(self, text, f=None, **more):
        f = f or self.f
        before = f.missed
        f.look(chat(text), "alice", "gpt-6-luna", **more)
        until = time.time() + 10
        while (f.waiting.qsize() or f._busy or not self.settled(f, text)) and time.time() < until:
            time.sleep(0.01)
        self.assertEqual(f.missed, before)

    def settled(self, f, text):
        last = ("word", firsts._key(text.split()[-1]))
        return last in f._all and f._all[last]["last"] == self.now

    def names(self, f=None, **more):
        return [e["text"] for e in (f or self.f).list(**more)["entries"]]

    def test_newest_first_and_each_once(self):
        self.send("Ask Rosamund today", record=7)
        self.now += 60
        self.send("Ask Rosamund about Fernanda", record=8)
        self.assertEqual(self.names(), ["Fernanda", "Rosamund", "Ask"])
        e = self.f.list()["entries"]
        self.assertEqual([(x["record"], x["first"]) for x in e[:2]], [(8, self.now), (7, self.now - 60)])
        self.assertEqual(self.names(show="words")[:2], ["Fernanda", "about"])
        self.assertEqual(self.names(find="rosa"), ["Rosamund"])
        d = self.f.list(limit=1)
        self.assertEqual((len(d["entries"]), d["total"], d["new"]["names"]), (1, 3, 3))

    def test_looked_at(self):
        self.send("Ask Rosamund")
        self.f.seen(self.f.list()["newest"])
        self.assertEqual(self.names(), [])
        self.assertEqual(self.names(looked_at=True), ["Rosamund", "Ask"])
        self.send("Ask Fernanda")
        self.assertEqual(self.names(), ["Fernanda"])
        self.f.seen(10 ** 9)                                  # a number that isn't there yet hides nothing that comes later
        self.send("Ask Philippa")
        self.assertEqual(self.names(), ["Philippa"])

    def test_it_is_encrypted_survives_a_start_and_another_key_opens_nothing(self):
        self.send("Ask Rosamund")
        self.assertEqual(self.names(self.open()), ["Rosamund", "Ask"])
        for name in os.listdir(self.dir.name):
            with open(os.path.join(self.dir.name, name), "rb") as fh:
                raw = fh.read().lower()
            self.assertNotIn(b"rosamund", raw, name)
            self.assertNotIn(b"alice", raw, name)
        other = self.open(secretbox.Box(self.dir.name, "another-key-for-tests-9876543210"))
        self.assertEqual(self.names(other), [])

    def test_seven_days_after_it_left_last(self):
        self.send("Ask Rosamund")
        self.now += 4 * DAY
        self.send("Ask Fernanda")
        self.now += 4 * DAY
        self.assertEqual(self.names(), ["Fernanda", "Ask"])    # not shown any more, even before the hourly cleaning
        self.f.prune()
        self.assertEqual(self.names(self.open()), ["Fernanda", "Ask"])
        self.assertNotIn(("word", "rosamund"), self.f._all)
        self.send("Ask Rosamund")                              # new again: not in the 7 days before
        self.assertEqual(self.names()[0], "Rosamund")
        self.now += 8 * DAY
        self.f.prune()
        with sqlite3.connect(self.path) as c:
            sealed = c.execute("SELECT sealed FROM cloud_firsts").fetchone()[0]
        c.close()
        self.assertLess(len(sealed), 120)

    def test_a_trial_is_not_the_first_time(self):
        self.send("Ask Rosamund", record=1, trial=True)
        self.assertEqual([e["trial"] for e in self.f.list()["entries"]], [True, True])
        self.f.seen(self.f.list()["newest"])
        self.send("Ask Rosamund", record=5)                    # now it really leaves
        self.assertEqual([(e["text"], e["trial"], e["record"]) for e in self.f.list()["entries"]], [("Rosamund", False, 5), ("Ask", False, 5)])
        self.send("Ask Fernanda", trial=True)
        self.f.forget_trial()
        self.assertEqual(self.names(looked_at=True), ["Rosamund", "Ask"])

    def test_never_more_than_the_most(self):
        old, firsts.MOST = firsts.MOST, 50
        self.addCleanup(setattr, firsts, "MOST", old)
        self.send("Rosamund first")
        self.now += 60
        self.send(" ".join("Name%d" % i for i in range(60)))
        self.assertEqual(len(self.f._all), 50)
        self.assertNotIn("Rosamund", self.names(limit=100))

    def test_an_odd_request_ends_nothing(self):
        self.f.look({"messages": [{"role": "user", "content": {"a": [None, 1.5, True]}}, "x", None]}, None, None)
        self.f.look(None, None, None)
        self.f.look(chat("half \ud800 a letter Rosamund"), "alice", "m")
        until = time.time() + 10
        while ("Rosamund" not in self.names() or self.f._busy) and time.time() < until:       # busy: it is not written down yet
            time.sleep(0.02)
        self.assertIn("Rosamund", self.names())
        self.assertIn("Rosamund", self.names(self.open()))


class TestThroughTheProxy(CloudCase):
    def firsts(self, want=None, **q):
        until = time.time() + 15
        while True:
            st, d, _ = self.req("GET", "/api/cloud/firsts?" + "&".join(f"{k}={v}" for k, v in q.items()), headers={"X-Admin-Key": "admin-key-for-tests-123"})
            self.assertEqual(st, 200, d)
            if want is None or want in [e["text"] for e in d["entries"]] or time.time() > until:
                return d
            time.sleep(0.1)

    def test_one_press_hides_it_from_then_on(self):
        self.assertEqual(self.ask("please write to Rosamund about the password: Sunflower-77-xyz")[0], 200)
        e = self.firsts("Rosamund")["entries"][0]
        self.assertEqual((e["client"], e["model"], e["trial"]), ("alice", "gpt-6-luna", False))
        sent = self.admin("GET", f"cloud/log?id={e['record']}")[1]["entries"][0]["request"]
        self.assertIn("Rosamund", json.dumps(sent))
        self.assertNotIn("Sunflower", json.dumps(self.firsts(show="words")))      # what was hidden never left
        st, d = self.admin("POST", "cloud/firsts", {"hide": e["no"]})
        self.assertEqual((st, d["text"]), (200, "Rosamund"))
        self.assertEqual(self.admin("GET", "cloud/gatekeeper")[1]["privacy"]["extra_words"], ["Rosamund"])
        self.assertEqual(self.firsts()["entries"], [])
        self.assertEqual(self.admin("POST", "cloud/firsts", {"hide": e["no"]})[0], 404)
        self.assertEqual(self.ask("please write to rosamund again, Fernanda")[0], 200)
        self.assertNotIn("rosamund", json.dumps(self.sent()[-1]["body"]).lower())
        self.assertEqual([x["text"] for x in self.firsts("Fernanda")["entries"]], ["Fernanda"])
        events = json.dumps(self.req("GET", "/api/stats?range=1h", headers={"X-Admin-Key": "admin-key-for-tests-123"})[1]["events"])
        self.assertIn("one more word is always hidden", events)
        self.assertNotIn("Rosamund", events)

    def test_a_field_hides_its_value(self):
        text = 'here is {"gateCode": "blue door"}'
        self.assertEqual(self.ask(text)[0], 200)
        e = self.firsts("gateCode", show="fields")["entries"][0]
        self.assertIn("blue door", json.dumps(self.sent()[-1]["body"]))
        self.assertEqual(self.admin("POST", "cloud/firsts", {"hide": e["no"]})[0], 200)
        self.assertEqual(self.admin("GET", "cloud/gatekeeper")[1]["privacy"]["extra_secret_keys"], ["gateCode"])
        self.assertEqual(self.ask(text)[0], 200)
        self.assertNotIn("blue door", json.dumps(self.sent()[-1]["body"]))

    def test_trial_mode(self):
        self.assertEqual(self.admin("POST", "cloud/trial", {"on": True})[0], 200)
        self.assertEqual(self.ask("please write to Rosamund")[0], 200)
        e = self.firsts("Rosamund")["entries"][0]
        self.assertTrue(e["trial"])
        self.assertIn("Rosamund", json.dumps(self.admin("GET", f"cloud/trial?id={e['record']}")[1]["entries"][0]["request"]))
        self.assertEqual(self.admin("DELETE", "cloud/trial")[0], 200)
        self.assertEqual(self.firsts(all=1)["entries"], [])

    def test_what_stayed_at_home_is_not_in_it(self):
        st = self.ask("-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY----- Rosamund")[0]
        self.assertEqual(st, 200)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.ask("and Fernanda")[0], 200)
        self.firsts("Fernanda")
        self.assertEqual([e["text"] for e in self.firsts(all=1)["entries"]], ["Fernanda"])

    def test_only_the_admin_and_only_sense(self):
        for who in ({}, {"Authorization": "Bearer " + self.key}):
            self.assertEqual(self.req("GET", "/api/cloud/firsts", headers=who)[0], 401)
            self.assertEqual(self.req("POST", "/api/cloud/firsts", {"seen": 1}, headers=who)[0], 401)
        for wrong in ({}, {"hide": "Rosamund"}, {"hide": True}, {"seen": None}, {"hide": [1]}):
            self.assertEqual(self.admin("POST", "cloud/firsts", wrong)[0], 400, wrong)
        for q in ("show=all", "limit=0", "limit=x", "limit=5000"):
            self.assertEqual(self.admin("GET", "cloud/firsts?" + q)[0], 400, q)


if __name__ == "__main__":
    unittest.main()
