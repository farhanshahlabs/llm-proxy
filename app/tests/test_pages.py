"""The three pages: one look, readable colours, nothing from other sites, and no script that looks for an element that isn't there.
How they behave in a browser was tried by hand; that needs one, and these tests don't."""
import os
import re
import unittest

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGES = ("dashboard.html", "settings.html", "chat.html")


def read(name):
    with open(os.path.join(APP, name), encoding="utf-8") as f:
        return f.read()


def light(colour):
    v = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    x, y = sorted((light(a), light(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


class TestStyle(unittest.TestCase):
    def setUp(self):
        self.css = read("style.css")
        roots = re.findall(r":root[^{]*\{([^}]*)\}", self.css)
        self.assertEqual(len(roots), 3)                    # light, dark by the device, dark by the switch
        self.sets = [dict(re.findall(r"--([\w\-]+):\s*(#[0-9a-f]{6})\b", r)) for r in roots]

    def test_both_ways_to_dark_are_the_same(self):
        self.assertEqual(self.sets[1], self.sets[2])

    def test_text_can_be_read(self):
        ground = ("page", "surface", "sunken")
        pairs = {"ink": ground, "ink2": ground, "muted": ground, "accent-text": ground + ("accent-wash",), "good-text": ground, "warn-text": ground, "crit-text": ground,
                 "on-accent": ("accent",), "on-band": ("band", "lane"), "on-band2": ("band", "lane"), "on-band-crit": ("band",)}
        for name, own in (("light", self.sets[0]), ("dark", dict(self.sets[0], **self.sets[1]))):
            for text, backs in pairs.items():
                for back in backs:
                    self.assertGreaterEqual(contrast(own[text], own[back]), 4.5, f"{name}: {text} on {back}")

    def test_calm(self):
        self.assertIn("prefers-reduced-motion: reduce", self.css)
        self.assertNotIn("-gradient(", self.css)

    def test_thumbs(self):
        """At phone size everything that can be pressed is at least 40 px high. Measured in Chrome at 375 px; this keeps the rules."""
        phone = self.css[self.css.index("@media (max-width: 720px)"):]
        for what in ("button, select, input:not([type=checkbox])", "label.switch, label:has(> input[type=checkbox])", "table.rt td a"):
            rule = phone[phone.index(what):]
            self.assertRegex(rule[:rule.index("}")], r"min-height: 4[4-9]px", what)
        for page in PAGES:                                 # a box to tick stands in a label: the whole of it can be pressed
            self.assertEqual(re.findall(r"<(?:td|div|p|span)[^>]*><input type=\"checkbox\"", read(page)), [], page)

    def test_signed_out_no_empty_boxes(self):
        page = read("dashboard.html")
        self.assertIn("body.out .inside { display: none", self.css)
        for part in ("clients", "log"):
            self.assertIn(f'<h2 class="part inside" id="{part}">', page)

    def test_every_colour_exists(self):
        names = set(re.findall(r"--([\w\-]+):", self.css))
        for text in [self.css] + [read(p) for p in PAGES]:
            used = set(re.findall(r"var\(--([\w\-]+)", text)) | set(re.findall(r"cssv\('--([\w\-]+)'\)", text))
            self.assertEqual(used - names - {"c", "size", "s"}, set())


class TestPages(unittest.TestCase):
    def test_one_style(self):
        for p in PAGES:
            t = read(p)
            self.assertIn('<link rel="stylesheet" href="/style.css">', t, p)
            self.assertEqual(re.findall(r'<nav class="nav".*?</nav>', t, re.S)[0].count("<a "), 3, p)
            self.assertEqual(t.count('aria-current="page"'), 1, p)
            self.assertIn('name="viewport" content="width=device-width', t, p)

    def test_nothing_from_other_sites(self):
        for p in PAGES:
            t = read(p)
            self.assertEqual(re.findall(r'<(?:script|img|iframe|link|source)[^>]+(?:src|href)="(?!/style\.css|/live\.js|data:)[^"]*"', t), [], p)
            self.assertNotRegex(t, r"@import|url\(")

    def test_scripts_find_their_elements(self):
        for p in PAGES:
            t = read(p)
            ids = re.findall(r'\bid="([\w\-]+)"', re.sub(r"<script>.*?</script>", "", t, flags=re.S))
            self.assertEqual(sorted(ids), sorted(set(ids)), p)
            made = set(re.findall(r"\.id = '([\w\-]+)'", t))
            self.assertEqual(set(re.findall(r"\$\('#([\w\-]+)'\)", t)) - set(ids) - made, set(), p)
            for target in re.findall(r'<a href="#([\w\-]+)"', t):
                self.assertIn(target, ids)

    def test_every_change_shows_without_a_reload(self):
        """Every address to which a page sends something. Those that change a setting are sent through act() or submit(), which show in every place
        what the proxy says then, and have a row in live_table.py (the certificate: test_https_machines.py, a restored backup: test_backup.py, Start: test_browser.py, new words and asking first: test_ask_first.py). A new one belongs there and here."""
        changes = {"/api/machines", "/api/machines/enable", "/api/machines/settings", "/api/machines/certificate", "/api/machines/start", "/api/routes", "/api/models/enable", "/api/categories", "/api/default_chain", "/api/tags", "/api/alerts", "/api/price_list", "/api/pricing", "/api/compare",
                   "/api/keys", "/api/keys/create", "/api/keys/approve", "/api/keys/update", "/api/overrides", "/api/queue/next", "/api/queue/cancel", "/api/cloud/enable", "/api/cloud/trial", "/api/cloud/firsts", "/api/cloud/ask", "/api/cloud/gatekeeper", "/api/cloud/accounts",
                   "/api/cloud/accounts/update", "/api/cloud/accounts/test", "/api/cloud/models/price", "/api/cloud/models/order", "/api/cloud/models/enable", "/api/cloud/categories", "/api/cloud/categories/trust", "/api/categories/trust",
                   "/api/cloud/budgets", "/api/models/facts", "/api/share/names", "/api/share/mqtt", "/api/restore/apply"}
        others = {"/api/login", "/api/logout", "/api/alerts/test", "/api/cloud/preview", "/api/cloud/selftest", "/api/import/apply", "/api/restore/check", "/api/problems/seen"}
        found = set()
        for p in PAGES:
            t = read(p)
            for m in re.finditer(r"(?:api\(|trustDo\((?:c\.cloud \? '[\w/]+' : )?)'(/api/[\w/]+)', (?!'#)", t):
                found.add(m.group(1))
                line = t[t.rfind("\n", 0, m.start()) + 1:t.index("\n", m.end())]
                if m.group(1) in changes:
                    self.assertRegex(line, r"\b(act|submit|submitRow|trustDo|send)\(|=> (\{ const b|\{ const x|\{$)|return api|if \(!v\.password", p + ": " + m.group(1))
            found |= {"/api/cloud/categories/trust"} if "'/api/cloud/categories/trust'" in t else set()
        self.assertEqual(found, changes | others)

    def test_the_text_about_budgets_is_true(self):
        """What test_budget.py shows: a request that would go over a limit is refused with 429, no local model answers in its place."""
        text = read("settings.html")
        self.assertIn("A request that would go over a limit is refused", text)
        self.assertNotRegex(text, r"limit is answered by a local model")

    def test_no_picture_letters_as_icons(self):
        for p in PAGES:
            self.assertEqual(re.findall("[\U0001F300-\U0001FAFF]", read(p)), [], p)


if __name__ == "__main__":
    unittest.main()
