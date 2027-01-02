"""The second look: another local model reads requests that may hold names, or came with pictures, and if the two disagree nothing leaves.

End to end: the first model is played by one machine, the second by another, each with a fixed answer."""
import json
import os
import sys
import unittest

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
from privacykit import images  # noqa: E402
from privacykit import sanitize  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import Q4, Q8  # noqa: E402

SEND = json.dumps({"verdict": "send", "items": []})
READS = "SEEN: yes\nA blue square on a white page.\nCOMPLETE: yes"


def finds(*people, kind="person"):
    return json.dumps({"verdict": "anonymise", "items": [{"text": p, "type": kind} for p in people]})


class TestWhatIsLeft(unittest.TestCase):
    def left(self, text, first, second):
        body = {"messages": [{"role": "user", "content": text}]}
        return [f["text"] for f in sanitize.unhidden(body, [{"text": t, "kind": "person"} for t in first], [{"text": t, "kind": "person"} for t in second])]

    def test_in_whole_or_in_part(self):
        for text, first, second, left in (
                ("person_1 is here", ["Maria Virtanen"], ["Maria Virtanen"], []), ("person_1 person_2 is here", ["Maria", "Virtanen"], ["Maria Virtanen"], []),
                ("person_1 Virtanen is here", ["Maria"], ["Maria Virtanen"], ["Maria Virtanen"]), ("person_1 met kingsley", ["Maria"], ["Kingsley"], ["Kingsley"]),
                ("person_1 met Kingsley\n Moore", [], ["Kingsley Moore"], ["Kingsley Moore"]), ("the willow", [], ["Will"], []), ("person_1 is here", ["Maria Virtanen"], ["maria"], []),
                ("anything", ["a"], [], []), ("a+b (c", [], ["a+b (c"], ["a+b (c"])):
            with self.subTest(text=text, second=second):
                self.assertEqual(self.left(text, first, second), left)

    def test_what_may_name_somebody(self):
        for text in ("ask Maria about it", "Hello, Maria", "is \u5f20\u4f1f here", "kysy \u00c4lm\u00e4ri", "the plan of Otto & Sons"):
            self.assertTrue(sanitize.may_name_somebody(text), text)
        for text in ("what is two plus two?", "Two and two. Then three.", "SELECT id FROM t", "x = 5", "", "camelCase and snake_case"):
            self.assertFalse(sanitize.may_name_somebody(text), text)


class SecondLook(CloudCase):
    gatekeeper_model = Q4                    # only on m1; the second one only on m5, so that a slow machine never sends one's question to the other
    machines = {"m1": {"models": [Q4], "loaded": Q4}, "m5": {"models": [Q8], "loaded": Q8}}
    config = {"default_chain": [Q8, Q4]}

    def setUp(self):
        super().setUp()
        self.set(second_model=Q8)

    def set(self, privacy=None, **gk):
        st, d = self.admin("POST", "cloud/gatekeeper", dict({"gatekeeper": gk}, **({"privacy": privacy} if privacy else {})))
        self.assertEqual(st, 200, d)

    def asked(self, name):
        """How often the check asked this machine."""
        return sum(s["client"] == "gatekeeper" for s in self._req(self.ports[name], "GET", "/_hits")[1]["seen"])

    def outcome(self, text, **extra):
        """("sent", what the provider got) or ("local", the note)"""
        before = len(self.sent())
        st, d, headers = self.ask(text, **extra)
        self.assertEqual(st, 200, d)
        if len(self.sent()) > before:
            return "sent", json.dumps(self.sent()[-1]["body"])
        return "local", headers["X-LocalLLM-Note"]


class TestTexts(SecondLook):
    TEXT = "please greet Maria Virtanen and her friend Kingsley"

    def test_they_agree(self):
        self.mode("m1", reply=finds("Maria Virtanen", "Kingsley"))
        self.mode("m5", reply=finds("Maria", "Virtanen", "Kingsley"))
        how, body = self.outcome(self.TEXT)
        self.assertEqual(how, "sent", body)
        for name in ("Maria", "Virtanen", "Kingsley"):
            self.assertNotIn(name, body)
        self.assertEqual((self.asked("m1"), self.asked("m5")), (1, 1))

    def test_what_only_the_first_one_found_is_hidden_and_does_no_harm(self):
        self.mode("m1", reply=finds("Maria Virtanen", "Kingsley"))
        self.mode("m5", reply=SEND)
        how, body = self.outcome(self.TEXT)
        self.assertEqual(how, "sent", body)
        self.assertNotIn("Kingsley", body)

    def test_they_disagree(self):
        for first, second in ((finds("Maria Virtanen"), finds("Maria Virtanen", "Kingsley")), (finds("Kingsley", "Maria"), finds("Maria Virtanen", "Kingsley")),
                              (SEND, finds("Kingsley")), (finds("Maria Virtanen", "Kingsley"), json.dumps({"verdict": "keep_local", "items": []}))):
            with self.subTest(first=first, second=second):
                self.mode("m1", reply=first)
                self.mode("m5", reply=second)
                self.set(timeout=60 + len(first) % 7 + len(second) % 11)              # other settings: nothing is remembered
                how, note = self.outcome(self.TEXT)
                self.assertEqual(how, "local", note)
                self.assertRegex(note, "two local models disagree|second local model judged")
                for name in ("Maria", "Virtanen", "Kingsley"):
                    self.assertNotIn(name, note)
        self.assertEqual(self.sent(), [])

    def test_no_answer_is_no_yes(self):
        """Also when the first model may fail (not required): who switches the second look on wants it."""
        self.set(model_required=False)
        self.mode("m1", reply=finds("Maria Virtanen", "Kingsley"))
        self.mode("m5", reply="I am not sure what you want.")
        how, note = self.outcome(self.TEXT)
        self.assertEqual(how, "local", note)
        self.assertIn("second local model didn't answer", note)

    def test_only_when_it_is_worth_it(self):
        self.mode("m1", reply=SEND)
        self.mode("m5", reply=SEND)
        self.assertEqual(self.outcome("what is two plus two?")[0], "sent")
        self.assertEqual(self.asked("m5"), 0)
        self.assertEqual(self.outcome("ask Kingsley what two plus two is")[0], "sent")
        self.assertEqual(self.asked("m5"), 1)
        self.assertEqual(self.outcome("ask Kingsley what two plus two is")[0], "sent")        # the same text again: remembered
        self.assertEqual(self.asked("m5"), 1)
        self.set(second_model="")
        self.assertEqual(self.outcome("ask Kingsley what two plus three is")[0], "sent")
        self.assertEqual(self.asked("m5"), 1)

    def test_a_kind_that_is_switched_off_is_no_reason(self):
        self.set(privacy={"kinds": {"person": False}})
        self.mode("m1", reply=SEND)
        self.mode("m5", reply=finds("Kingsley"))
        self.assertEqual(self.outcome(self.TEXT)[0], "sent")

    def test_the_same_model_twice_is_refused(self):
        for gk in ({"second_model": Q4}, {"second_model": " " + Q4.upper()}, {"second_vision_model": "best"}, {"model": Q8}):
            st, d = self.admin("POST", "cloud/gatekeeper", {"gatekeeper": gk})
            self.assertEqual(st, 400, gk)
            self.assertIn("another model", d["error"])
        got = self.admin("GET", "cloud/gatekeeper")[1]["gatekeeper"]
        self.assertEqual((got["model"], got["second_model"], got["second_vision_model"]), (Q4, Q8, ""))


class TestPictures(SecondLook):
    machines = {"m1": {"models": [Q4, "org/seeing-vl"], "loaded": Q4}, "m5": {"models": [Q8, "org/other-vl"], "loaded": Q8}}

    def setUp(self):
        super().setUp()
        self.assertEqual(self.admin("POST", "cloud/gatekeeper", {"keep_local_category": "org/seeing-vl"})[0], 200)

    def outcome_of_picture(self, n):
        picture = images.number_picture(str(n))
        body = {"model": "gpt-6-luna", "messages": [{"role": "user", "content": [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": picture}}]}]}
        before = len(self.sent())
        st, d, headers = self.req("POST", "/v1/chat/completions", body, headers={"Authorization": "Bearer " + self.key})
        self.assertEqual(st, 200, d)
        return ("sent", json.dumps(self.sent()[-1]["body"])) if len(self.sent()) > before else ("local", headers["X-LocalLLM-Note"])

    def test_read_again_by_another_model(self):
        self.set(images=True, vision_model="org/seeing-vl", second_model="", second_vision_model="org/other-vl")
        self.mode("m1", reply=SEND, reads=READS)
        self.mode("m5", reads=READS)
        how, body = self.outcome_of_picture(111)
        self.assertEqual(how, "sent", body)
        self.assertIn("data:image/png", body)
        self.mode("m5", reads="SEEN: yes\nA letter with the wifi password: Sunflower-77-xyz.\nCOMPLETE: yes")
        how, note = self.outcome_of_picture(222)
        self.assertEqual((how, "disagree about an image" in note), ("local", True), note)
        self.mode("m5", reads="SEEN: no\nCOMPLETE: no")                                    # it can't see it
        self.assertEqual(self.outcome_of_picture(333)[0], "local")
        self.assertEqual(len(self.sent()), 1)

    def test_or_judged_again(self):
        self.set(images=True, vision_model="org/seeing-vl")
        self.mode("m1", reply=SEND, reads=READS.replace("blue square", "sign that says Kingsley"))
        self.mode("m5", reply=finds("Kingsley"))
        how, note = self.outcome_of_picture(444)
        self.assertEqual((how, "disagree about an image" in note), ("local", True), note)
        self.mode("m1", reads=READS)
        self.mode("m5", reply=SEND)
        self.assertEqual(self.outcome_of_picture(555)[0], "sent")


if __name__ == "__main__":
    unittest.main()
