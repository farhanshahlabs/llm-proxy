"""The proxy says it when other computers can't reach it, and doesn't say it when they can."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_proxy import Q8, ROOT, ProxyCase  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}


class OnlyHereCase(ProxyCase):
    machines = {"m1": {"models": [Q8], "loaded": Q8}}
    config = {"default_chain": [Q8]}

    def said(self, headers=None):
        return self.req("GET", "/api/state", headers=headers)[1]["only_here"]


class TestThisComputerOnly(OnlyHereCase):
    extra_env = {"LLM_PROXY_PUBLISHED_ON": "127.0.0.1", "LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"]}

    def test_it_says_so_and_how_to_open_it(self):
        for headers in (None, ADMIN):                       # also signed out: who reads it is on this computer
            text = self.said(headers)
            self.assertIn("Other computers can't reach this proxy", text)
            self.assertIn("PROXY_BIND=0.0.0.0", text)

    def test_names_of_this_computer_prove_nothing(self):
        for host in ("localhost:8333", "127.0.0.1:8333", "[::1]:8333", "host.docker.internal:8333", "llm-proxy:8000", "app.localhost"):
            self.assertTrue(self.said({"Host": host}), host)

    def test_a_request_from_elsewhere_proves_it_wrong(self):
        self.assertIsNone(self.said({"Host": "192.168.77.5:8333"}))
        self.assertIsNone(self.said())

    def test_a_name_in_the_network_too(self):
        self.assertIsNone(self.said({"Host": "nas.lan:8333"}))


class TestOpen(OnlyHereCase):
    extra_env = {"LLM_PROXY_PUBLISHED_ON": "0.0.0.0"}

    def test_nothing_is_said(self):
        self.assertIsNone(self.said())


class TestDirectInstall(OnlyHereCase):                      # the tests start it on 127.0.0.1
    def test_it_names_the_other_setting(self):
        self.assertIn("listen_host", self.said())
        self.assertNotIn("PROXY_BIND", self.said())


class TestFiles(unittest.TestCase):
    def test_the_page_shows_it(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn('id="onlyHere"', page)
        self.assertRegex(page, r"\$\('#onlyHere'\)\.textContent = ST\.only_here")

    @unittest.skipUnless(os.path.exists(os.path.join(ROOT, "..", "docker-compose.yml")), "only app/ is here (in the container)")
    def test_the_container_is_told_what_the_port_is_bound_to(self):
        with open(os.path.join(ROOT, "..", "docker-compose.yml"), encoding="utf-8") as f:
            compose = f.read()
        self.assertEqual(re.search(r'LLM_PROXY_PUBLISHED_ON: "(.*?)"', compose)[1], re.search(r'- "(.*?):\$\{PROXY_PORT', compose)[1])


if __name__ == "__main__":
    unittest.main()
