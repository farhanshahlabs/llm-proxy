"""Tests for selftest.py and its samples: the manifest matches the files, the run is fast without a model, the
numbers add up, a gatekeeper (fake) is measured too, and the sample files hold nothing a secret scanner would flag.

Run from app/:  python -m unittest tests.test_selftest"""
import json
import os
import re
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gatekeeper  # noqa: E402
import sanitize  # noqa: E402
import selftest  # noqa: E402

_DATA = re.compile(r"<<<DATA (\w+)>>>\n([\s\S]*)\n<<<END DATA \1>>>")


def oracle_gatekeeper(fail=False):
    """A fake model that finds exactly the manifest's model-only items present in each chunk."""
    names = []
    for entry, _body in selftest.load_samples():
        for p in entry["planted"]:
            if p.get("detector") == "model":
                names.append((p["text"], p["kind"]))

    def ask(messages, max_tokens, timeout):
        if fail:
            raise ConnectionError("gatekeeper model offline")
        chunk = _DATA.search(messages[-1]["content"]).group(2)
        found = []
        for text, kind in names:
            for m in re.finditer(r"(?i)(?<![A-Za-z0-9])" + re.escape(text) + r"(?![A-Za-z0-9])", chunk):
                found.append({"text": m.group(0), "type": kind})
        return json.dumps({"verdict": "anonymise" if found else "send", "items": found})

    return gatekeeper.Gatekeeper(ask, {"model": "oracle"})


class SamplesTest(unittest.TestCase):
    def test_every_planted_item_is_in_its_sample(self):
        for entry, body in selftest.load_samples():
            texts = selftest._all_text(body, [])
            for p in entry["planted"]:
                self.assertNotIn("{{", p["text"], entry["id"])
                rx = selftest._token_rx(p["text"], p["kind"] in ("person", "address", "custom"))
                self.assertTrue(any(rx.search(t) for t in texts), "%s: %r not in sample" % (entry["id"], p["text"]))
                self.assertIn(p["kind"], sanitize.KINDS)
                self.assertIn(p.get("detector", "code"), ("code", "model"))

    def test_all_slots_filled_and_deterministic(self):
        a = json.dumps([b for _e, b in selftest.load_samples()])
        b = json.dumps([b for _e, b in selftest.load_samples()])
        self.assertEqual(a, b)
        self.assertNotRegex(a, r"\{\{[A-Z][A-Z0-9_]*\}\}")

    def test_sample_files_hold_no_scanner_shaped_keys(self):
        bad = re.compile(r"ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|sk-(?:proj-)?[A-Za-z0-9]{20,}|xox[abprs]-|"
                         r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ|-----BEGIN [A-Z ]*PRIVATE KEY")
        for name in os.listdir(selftest.SAMPLES_DIR):
            with open(os.path.join(selftest.SAMPLES_DIR, name), encoding="utf-8") as fh:
                self.assertIsNone(bad.search(fh.read()), name)


class RunTest(unittest.TestCase):
    def test_code_only_run(self):
        t0 = time.monotonic()
        r = selftest.run_selftest(sanitize)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(r["ok"], [s.get("error") for s in r["samples"]])
        self.assertIsNone(r["gatekeeper"])
        s = r["code"]
        self.assertEqual(s["samples"], 7)
        self.assertEqual(s["caught"] + s["partial"] + s["missed"], s["planted"])
        self.assertEqual(s["code_items"]["planted"] + s["model_items"]["planted"], s["planted"])
        self.assertEqual(sum(k["planted"] for k in s["by_kind"].values()), s["planted"])
        self.assertGreaterEqual(s["code_items"]["rate"], 0.8)        # regression guard for sanitize.py
        by_id = {smp["id"]: smp for smp in r["samples"]}
        self.assertEqual(by_id["secrets"]["code"]["verdict"], "keep_local")
        for smp in r["samples"]:
            for item in smp["code"]["missed"]:
                self.assertNotIn("manifest error", item.get("note", ""))
        self.assertIn("code:", selftest.format_report(r))

    def test_with_oracle_gatekeeper(self):
        gk = oracle_gatekeeper()
        r = selftest.run_selftest(sanitize, gatekeeper=gk)
        g, c = r["gatekeeper"], r["code"]
        # Every model-only item is found. (One "aino" is left in the agent sample while sanitize.py skips
        # tool-call arguments under the key "file": neither the code nor the model is shown that text.)
        self.assertGreaterEqual(g["model_items"]["rate"], 0.9, selftest.format_report(r))
        for smp in r["samples"]:
            self.assertEqual([i for i in smp["gatekeeper"]["missed"] if i["detector"] == "model"], [], smp["id"])
        self.assertGreater(g["catch_rate"], c["catch_rate"])
        self.assertGreaterEqual(g["code_items"]["caught"], c["code_items"]["caught"])
        self.assertEqual(g["false_positives"], c["false_positives"])
        self.assertTrue(any(smp["gatekeeper"]["model_findings"] for smp in r["samples"]))
        t0 = time.monotonic()
        selftest.run_selftest(sanitize, gatekeeper=gk)                  # second run: answered from the cache
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_failing_gatekeeper_keeps_everything_local(self):
        r = selftest.run_selftest(sanitize, gatekeeper=oracle_gatekeeper(fail=True))
        for smp in r["samples"]:
            self.assertEqual(smp["gatekeeper"]["verdict"], "keep_local", smp["id"])
            self.assertTrue(smp["gatekeeper"]["errors"])

    def test_broken_samples_dir_reports(self):
        r = selftest.run_selftest(sanitize, samples_dir=os.path.join(selftest.SAMPLES_DIR, "nope"))
        self.assertFalse(r["ok"])
        self.assertIn("could not load", r["error"])


class EvaluateTest(unittest.TestCase):
    def test_caught_partial_missed_and_false_positive(self):
        entry = {"id": "t", "expected_verdict": "anonymise", "ignore": ["Helsinki"],
                 "planted": [{"text": "10.1.2.3", "kind": "ip", "detector": "code"},
                             {"text": "Sara", "kind": "person", "detector": "model"},
                             {"text": "4471", "kind": "secret", "detector": "model"}]}
        body = {"messages": [{"role": "user", "content": "IP 10.1.2.3, Sara and light.sara_room, code 4471, Helsinki"}]}
        result = {"verdict": "anonymise", "findings": [
            {"kind": "ip", "text": "10.1.2.3", "source": "pattern:ipv4"},
            {"kind": "person", "text": "light.sara_room", "source": "model"},
            {"kind": "custom", "text": "Helsinki", "source": "model"},
            {"kind": "custom", "text": "code", "source": "model"}]}
        ev = selftest.evaluate(entry, body, result, sanitize)
        self.assertEqual([i["text"] for i in ev["caught"]], ["10.1.2.3"])
        self.assertEqual([i["text"] for i in ev["partial"]], ["Sara"])
        self.assertEqual([i["text"] for i in ev["missed"]], ["4471"])
        self.assertEqual([f["text"] for f in ev["false_positives"]], ["code"])
        self.assertTrue(ev["verdict_ok"])


if __name__ == "__main__":
    unittest.main()
