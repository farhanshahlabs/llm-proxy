"""The examples in docs/SHARING.md, taken out of the guide and run against the proxy."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import figures  # noqa: E402
import mqtt  # noqa: E402
from test_cloud_e2e import ADMIN  # noqa: E402
from test_proxy import Q8  # noqa: E402
from test_sharing import SharingCase, parse_prometheus  # noqa: E402

DOCS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "docs")
GUIDE = os.path.join(DOCS, "SHARING.md")


def blocks(kind):
    with open(GUIDE, encoding="utf-8") as f:
        return re.findall(rf"```{kind}\n(.*?)```", f.read(), re.S)


@unittest.skipUnless(os.path.exists(GUIDE), "the documents aren't here (in the container)")
class TestGuide(SharingCase):
    def setUp(self):
        super().setUp()
        self.on(prometheus=True)
        self.assertEqual(self.chat(Q8)[0], 200)
        time.sleep(0.5)

    def ours(self, text):
        return text.replace("192.168.1.20:8333", f"127.0.0.1:{self.port}").replace("llmstats_YOUR_KEY", self.key).replace("YOUR_ADMIN_KEY", ADMIN["X-Admin-Key"])

    def test_python_stream(self):
        (code,) = blocks("python")
        p = subprocess.Popen([sys.executable, "-c", self.ours(code)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertRegex(p.stdout.readline(), r"^\d+ waiting, \d+ tokens written today$")
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    @unittest.skipUnless(shutil.which("curl"), "the examples for the shell need curl")
    def test_shell(self):
        one, history = blocks("bash")
        out = subprocess.run(["sh", "-c", self.ours(one)], capture_output=True, text=True, timeout=30).stdout
        self.assertEqual(json.loads(out)["totals"]["today"]["requests"], 1)
        out = subprocess.run(["sh", "-c", self.ours(history)], capture_output=True, text=True, timeout=30, cwd=self.tmp.name).stdout
        self.assertEqual(json.loads(out)["tables"]["requests"], {"in_file": 1, "new": 0, "there": 1, "differs": 0, "too_old": 0, "future": 0})

    def test_yaml(self):
        rest, scrape = blocks("yaml")
        snap = self.get("/v1/stats", self.key)[1]
        fields = re.findall(r"\{\{ value_json\.([\w.]+) \}\}", rest)
        self.assertEqual(len(fields), rest.count("- name:"))
        for f in fields:
            v = snap
            for part in f.split("."):
                self.assertIn(part, v, f)
                v = v[part]
        self.assertIn("resource: http://192.168.1.20:8333/v1/stats\n", rest)
        self.assertIn("metrics_path: /metrics", scrape)
        self.assertEqual(self.get("/metrics", re.search(r"credentials: (\S+)", self.ours(scrape)).group(1))[0], 200)

    def test_grafana(self):
        with open(os.path.join(DOCS, "grafana-dashboard.json"), encoding="utf-8") as f:
            board = json.load(f)
        have = parse_prometheus(self.get("/metrics", self.key)[1].decode())
        names = {n for n, _l in have}
        labels = {}
        for n, lab in have:
            labels.setdefault(n, set()).update(k for k, _v in lab)
        self.assertGreaterEqual(len(board["panels"]), 8)
        for p in board["panels"]:
            for t in p["targets"]:
                used = re.findall(r"llmproxy_\w+", t["expr"])
                self.assertTrue(used, p["title"])
                self.assertLessEqual(set(used), names, p["title"])
                for by in re.findall(r"by \(([^)]*)\)", t["expr"]):
                    self.assertLessEqual({x.strip() for x in by.split(",")}, labels[used[0]], p["title"])

    def test_every_field_is_explained(self):
        with open(GUIDE, encoding="utf-8") as f:
            text = f.read()
        for f in figures.FIELDS:
            self.assertIn(f"`{f}`" if not f.endswith("_slow") else "`..._slow`", text)
        for part in self.get("/v1/stats", self.key)[1]:
            self.assertIn(f"`{part}`", text)
        for name in {re.sub(r"_(?:bucket|sum|count)$", "", n) for n, lab in parse_prometheus(self.get("/metrics", self.key)[1].decode()) if "model" in dict(lab)}:
            self.assertIn(f"`{name}`", text)
        self.assertEqual({s[4] for s in mqtt.SENSORS} - {None, "monetary", "duration"}, set())


if __name__ == "__main__":
    unittest.main()
