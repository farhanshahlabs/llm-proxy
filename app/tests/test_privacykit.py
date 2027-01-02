"""The package privacykit works without the proxy: copied alone into an empty folder, with the example of its README.

Run from app/:  python -m unittest tests.test_privacykit"""
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [APP]
import reasoning  # noqa: E402
from privacykit import guard, outgoing, sanitize, vault  # noqa: E402
from privacykit.checker import Kept  # noqa: E402

KIT = os.path.join(APP, "privacykit")
SECRET = "Blue-Harbour-88"


def modules():
    return sorted(f for f in os.listdir(KIT) if f.endswith(".py"))


class Alone(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        shutil.copytree(KIT, os.path.join(cls.tmp.name, "here", "privacykit"), ignore=shutil.ignore_patterns("__pycache__"))
        cls.elsewhere = os.path.join(cls.tmp.name, "elsewhere")
        os.mkdir(cls.elsewhere)

    def run_it(self, code, timeout=300):
        """In a Python that knows neither this folder nor the tests: -I leaves out the current folder and PYTHONPATH."""
        r = subprocess.run([sys.executable, "-I", "-B", "-c", "import sys; sys.path.append(%r)\n%s" % (os.path.join(self.tmp.name, "here"), code)],
                           cwd=self.elsewhere, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        return r.stdout

    def test_example_of_the_readme(self):
        with open(os.path.join(KIT, "README.md"), encoding="utf-8") as f:
            code = re.findall(r"```python\n(.*?)```", f.read(), re.S)[0]
        sent, back = self.run_it(code).strip().splitlines()
        self.assertEqual(sent, re.search(r"# (Why does .*)", code).group(1))            # the README tells the truth
        self.assertNotIn(SECRET, sent)
        self.assertEqual(back, "Try 192.168.7.20 with " + SECRET + " again.")

    def test_every_module_loads(self):
        names = [m[:-3] for m in modules() if m != "__init__.py"]
        out = self.run_it("import importlib\nfor m in %r: importlib.import_module('privacykit.' + m)\n"
                          "print(sorted(m for m in sys.modules if m in %r))" % (names, [f[:-3] for f in os.listdir(APP) if f.endswith(".py")]))
        self.assertEqual(out.strip(), "[]")

    def test_lasting_test_set(self):
        out = self.run_it("from privacykit import sanitize, selftest\nr = selftest.run_set(sanitize)\nprint(r['total'], r['missed'], r['gaps'])")
        here = __import__("privacykit.selftest", fromlist=["run_set"]).run_set(sanitize)
        self.assertEqual(out.split(), [str(here[k]) for k in ("total", "missed", "gaps")])
        self.assertGreater(here["total"], 100)

    def test_process_of_its_own(self):
        out = self.run_it("""
from privacykit import checker, guard, vault
c = checker.Checker()
safe, report = guard.check({"model": "m", "messages": [{"role": "user", "content": "password: Blue-Harbour-88"}]}, vault.Vault(None).session("a"), checks=c.at("me"))
print(safe["messages"][0]["content"], report["verdict"]); c.close()""")
        self.assertEqual(out.strip(), "password: __SECRET_1__ anonymised")

    def test_picture(self):
        self.assertEqual(self.run_it("""
import zlib
from privacykit import images
png = b"\\x89PNG\\r\\n\\x1a\\n" + images.png_chunk(b"IHDR", bytes([0,0,0,1,0,0,0,1,8,0,0,0,0])) + images.png_chunk(b"tEXt", b"Comment\\0Testinen")
png += images.png_chunk(b"IDAT", zlib.compress(b"\\0\\0")) + images.png_chunk(b"IEND", b"")
new = images.strip_image_bytes(png)[1]
print(b"Testinen" in png, b"Testinen" in new, new[:4] == png[:4])""").split(), ["True", "False", "True"])

    def test_needs_nothing_else(self):
        """Every import is the standard library, the package itself, or cryptography (only for a vault on the disk)."""
        known = getattr(sys, "stdlib_module_names", None)
        if known is None:
            self.skipTest("Python 3.10 or newer knows its own modules")
        for name in modules():
            with open(os.path.join(KIT, name), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    for a in n.names:
                        self.assertIn(a.name.split(".")[0], known | {"cryptography"}, name)
                elif isinstance(n, ast.ImportFrom) and not n.level:
                    self.assertIn(n.module.split(".")[0], known | {"cryptography"}, name)


class Guard(unittest.TestCase):
    def setUp(self):
        self.session = vault.Vault(None).session("a")

    def body(self, content, **more):
        return dict({"model": "m", "messages": [{"role": "user", "content": content}]}, **more)

    def test_stays_at_home(self):
        picture = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow" + "a" * 60 + "\n-----END RSA PRIVATE KEY-----"
        unknown = {"model": "m", "messages": [{"role": "stranger", "content": "hello"}]}
        parts = [self.body([{"type": t, t: {"data": "AAAA", "file_data": "AAAA"}}]) for t in ("file", "input_audio", "input_image", "video_url", "something")]
        for body in [self.body(picture), self.body(key), unknown] + parts:
            with self.assertRaises(Kept, msg=body):
                guard.check(body, self.session)

    def test_unknown_field_is_left_out(self):
        safe, _ = guard.check(self.body("hello", unknown_field=SECRET), self.session)
        self.assertEqual(safe, self.body("hello"))

    def test_local_model(self):
        class Gate:
            def __init__(self, **answer):
                self.answer = answer

            def review(self, texts):
                return self.answer
        for answer in ({"errors": ["no answer"]}, {"verdict": "keep_local"}, {"verdict": "something new"}, {"verdict": None}):
            with self.assertRaises(Kept, msg=answer):
                guard.check(self.body("hello there"), self.session, Gate(**answer))
        found = [{"kind": "person", "text": "Aino", "path": "messages[0].content", "start": 6, "end": 10, "source": "model"}]
        safe, report = guard.check(self.body("hello Aino"), self.session, Gate(verdict="anonymise", findings=found))
        self.assertNotIn("Aino", str(safe))
        self.assertEqual(report["verdict"], "anonymised")

    def test_same_levels_as_the_proxy(self):
        self.assertEqual(outgoing._LEVELS, set(reasoning.LEVELS) | set(reasoning.OFF))


if __name__ == "__main__":
    unittest.main()
