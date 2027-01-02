"""The check of a cloud request takes long: the client gets a sign of life, and nothing is read twice."""
import http.client
import json
import os
import sys
import threading
import time
import unittest

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
from privacykit import images  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import Q4  # noqa: E402

FINE = json.dumps({"verdict": "send", "items": []})
PRIVATE = json.dumps({"verdict": "keep_local", "items": []})
READS = "SEEN: yes\nA blue square on a white page.\nCOMPLETE: yes"


class LongCheck(CloudCase):
    gatekeeper_model = Q4                    # on m1
    extra_env = dict(CloudCase.extra_env, LLM_PROXY_KEEPALIVE_SECONDS="1")

    def stream(self, text="Tell me about rivers", **extra):
        """(status, headers, [(seconds, line)])"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        t0 = time.time()
        c.request("POST", "/v1/chat/completions", json.dumps(dict({"model": "gpt-6-luna", "stream": True, "messages": [{"role": "user", "content": text}]}, **extra)),
                  {"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        r, lines = c.getresponse(), []
        begun = time.time() - t0
        for line in r:
            if line.strip():
                lines.append((time.time() - t0, line.decode().strip()))
        # The connection can carry the next request: no comment after the end.
        time.sleep(1.2)
        c.request("GET", "/health")
        self.assertEqual(c.getresponse().status, 200)
        c.close()
        return r.status, dict(r.getheaders(), begun=begun), lines

    def test_a_sign_of_life_within_five_seconds(self):
        self.mode("m1", reply=FINE, first_byte=7)
        st, h, lines = self.stream("ECHO rivers")
        self.assertEqual(st, 200)
        self.assertLess(h["begun"], 5)
        said = [x for t, x in lines if t < 7]
        self.assertGreaterEqual(len(said), 3)                        # and goes on
        self.assertTrue(all(x.startswith(":") for x in said), said)
        text = "".join(x for _, x in lines)
        said = "".join(c["delta"].get("content") or "" for _, x in lines if x.startswith("data: {") for c in json.loads(x[6:])["choices"])
        self.assertEqual(said, "ECHO rivers")
        self.assertIn("privacy: sent", text)
        self.assertEqual(lines[-1][1], "data: [DONE]")
        # The same text again: remembered, so nothing about it is slow, and the head is the usual one.
        st, h, lines = self.stream("ECHO rivers")
        self.assertIn("X-LocalLLM-Privacy", h)
        self.assertLess(h["begun"], 3)

    def test_kept_local_after_the_first_sign(self):
        self.mode("m1", reply=PRIVATE, first_byte=5)
        self.mode("m5", first_byte=0)
        before = len(self.sent())
        st, h, lines = self.stream()
        self.assertEqual((st, len(self.sent())), (200, before))
        self.assertIn('"content"', "".join(x for _, x in lines))
        self.assertEqual(lines[-1][1], "data: [DONE]")

    def test_what_is_refused_keeps_its_status(self):
        self.mode("m1", reply=FINE, first_byte=6)
        self.assertEqual(self.admin("POST", "cloud/budgets", {"scope": "all", "unit": "usd", "period": "day", "limit": 0.000001})[0], 200)
        st, _, lines = self.stream(max_tokens=1000)
        self.assertEqual(st, 429, lines)

    def test_a_provider_that_refuses_after_the_first_sign(self):
        self.mode("m1", reply=FINE, first_byte=6)
        out = []
        t = threading.Thread(target=lambda: out.append(self.stream()))
        t.start()
        time.sleep(5)
        self.admin("POST", "cloud/accounts/update", {"id": self.acc, "enabled": False})
        t.join()
        st, _, lines = out[0]
        self.assertEqual(st, 200)
        self.assertIn("no_cloud_account", lines[-2][1])
        self.assertEqual(lines[-1][1], "data: [DONE]")


class Pictures(CloudCase):
    gatekeeper_model = Q4
    machines = {"m1": {"models": [Q4, "org/seeing-vl"], "loaded": Q4}}

    def setUp(self):
        super().setUp()
        r = self.admin("POST", "cloud/gatekeeper", {"gatekeeper": {"model": Q4, "images": True, "vision_model": "org/seeing-vl"}, "keep_local_category": "org/seeing-vl"})
        self.assertEqual(r[0], 200, r)
        self.mode("m1", reply=FINE, reads=READS)

    def readings(self):
        return sum(1 for x in self._req(self.ports["m1"], "GET", "/_hits")[1]["seen"] if x["images"])

    def turn(self, messages):
        st, d, _ = self.req("POST", "/v1/chat/completions", {"model": "gpt-6-luna", "messages": messages}, headers={"Authorization": "Bearer " + self.key})
        self.assertEqual(st, 200, d)

    def test_once_in_a_conversation(self):
        def picture(n):
            return {"type": "image_url", "image_url": {"url": images.number_picture(n)}}
        msgs = [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, picture("111111")]}]
        self.turn(msgs)
        n = self.readings()
        self.assertEqual(n, 2)                                       # the picture, and the test picture
        for i in range(3):                                           # was: read again on each turn
            msgs += [{"role": "assistant", "content": "A square."}, {"role": "user", "content": f"And number {i}?"}]
            self.turn(msgs)
        self.assertEqual(self.readings(), n)
        self.assertIn("image_url", json.dumps(self.sent()[-1]["body"]))
        msgs += [{"role": "assistant", "content": "Yes."}, {"role": "user", "content": [picture("222222")]}]
        self.turn(msgs)
        self.assertEqual(self.readings(), n + 1)                     # a new one is read
        self.turn([{"role": "user", "content": [{"type": "text", "text": "Something else"}, picture("111111")]}])
        self.assertEqual(self.readings(), n + 2)                     # another conversation

    def test_a_bad_reading_is_not_remembered(self):
        msgs = [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, {"type": "image_url", "image_url": {"url": images.number_picture("333333")}}]}]
        self.mode("m1", blind=True)
        before = len(self.sent())
        self.turn(msgs)
        self.assertEqual(len(self.sent()), before)                   # stayed in the house
        self.mode("m1", blind=False, reads=READS.replace("blue square", "red circle"))
        n = self.readings()
        self.turn(msgs)
        self.assertGreater(self.readings(), n + 1)                   # read again, and tested
        self.assertEqual(len(self.sent()), before + 1)


if __name__ == "__main__":
    unittest.main()
