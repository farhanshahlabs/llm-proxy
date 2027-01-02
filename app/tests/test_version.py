"""The version stands in several files. All of them must say the same."""
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(ROOT)
sys.path.insert(0, ROOT)


def read(*path):
    with open(os.path.join(REPO, *path), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(os.path.exists(os.path.join(REPO, "VERSION")), "only app/ is here (in the container)")
class TestVersion(unittest.TestCase):
    def setUp(self):
        self.version = read("VERSION").strip()

    def test_program(self):
        self.assertRegex(self.version, r"^\d+\.\d+\.\d+$")
        self.assertIn(f'\nVERSION = "{self.version}"\n', read("app", "proxy.py"))

    def test_image_name(self):
        self.assertIn(f"image: localllmproxy:{self.version} ", read("docker-compose.yml"))
        for doc in ("DOCKER_SETUP.md", "UPDATING.md"):
            text = read("docs", doc)
            self.assertNotIn("localllmproxy:latest", text)
            commands = set(re.findall(r"^docker .*localllmproxy:(\d+\.\d+\.\d+)", text, re.M))
            self.assertEqual(commands, {self.version}, doc)

    def test_changelog(self):
        self.assertIn(f"\n## {self.version}\n", read("CHANGELOG.md"))


if __name__ == "__main__":
    unittest.main()
