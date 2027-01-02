"""The pages in a real browser: does everything line up, on a phone, a tablet and a desktop? And the parts one presses: Next in the live
queue, and pausing machines. Skips where there is no Chrome."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

KEY = "admin-key-for-tests-123"
ADMIN = {"X-Admin-Key": KEY}
TABS = ("now", "use", "clients", "machines", "models", "cost", "log")
SIZES = ((375, 812), (768, 1024), (820, 1180), (949, 1325), (1024, 768), (1325, 949))

# Everything that is out of line on the page, in words. The middle of a dot against the middle of the first line of its text, and so on.
MEASURE = r"""
const wrong = [], mid = r => (r.top + r.bottom) / 2, clean = t => t.replace(/\s+/g, ' ').trim().slice(0, 30);
const seen = e => { const r = e.getBoundingClientRect(); return r.width >= 1 && r.height >= 1 && getComputedStyle(e).visibility !== 'hidden'; };
const where = e => { const s = []; for (let p = e; p && p !== document.body && s.length < 3; p = p.parentElement) s.unshift(p.id ? '#' + p.id : p.tagName.toLowerCase() + (typeof p.className === 'string' && p.className ? '.' + p.className.trim().replace(/\s+/g, '.') : '')); return s.join(' '); };
const letter = (root, after) => { const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT); for (let n; (n = w.nextNode());) { if (!n.data.trim() || after && !(after.compareDocumentPosition(n) & 4)) continue; const r = document.createRange(), i = n.data.search(/\S/); r.setStart(n, i); r.setEnd(n, i + 1); const b = r.getBoundingClientRect(); if (b.width) return b; } };
// 1. dots and boxes to tick: beside the first line of their text, in its middle
const dots = [...document.querySelectorAll('.dot, label > input[type=checkbox]')].filter(seen);
dots.forEach(d => { const t = letter(d.parentElement, d); if (!t) { if (d.matches('.dot')) wrong.push('a dot without text: ' + where(d)); return; } const b = d.getBoundingClientRect(), off = mid(b) - mid(t), gap = t.left - b.right;
  if (Math.abs(off) > 1.5 || gap < 2 || gap > 14) wrong.push(`${off.toFixed(1)} px too low, ${gap.toFixed(0)} px beside "${clean(d.parentElement.textContent)}": ${where(d)}`); });
// 2. marks of clients: in the middle of the name
document.querySelectorAll('button.client, .inline-who, .slot').forEach(c => { const a = c.querySelector('.av'), t = a && a.nextElementSibling; if (!t || !seen(a)) return; const off = mid(a.getBoundingClientRect()) - mid(t.getBoundingClientRect()); if (Math.abs(off) > 1.5) wrong.push(`mark ${off.toFixed(1)} px beside the middle of "${clean(c.textContent)}"`); });
// 3. what stands in one row stands on one line
document.querySelectorAll('.acts, .addform, .authbar, .nav, .seg, .chain li, .ctl, .pausedline').forEach(c => { if (!seen(c)) return; const rows = []; [...c.children].filter(seen).forEach(x => { const r = x.getBoundingClientRect(), row = rows.find(q => r.top < q.bottom - 4 && r.bottom > q.top + 4); if (!row) rows.push(r); else if (Math.abs(mid(r) - mid(row)) > 1.5) wrong.push(`${(mid(r) - mid(row)).toFixed(1)} px beside its row: ${where(x)}`); }); });
if (innerWidth > 1200) document.querySelectorAll('td > select, td > .switch, td > button, td > .pill, td > .acts, td > .state').forEach(x => { if (!seen(x) || x.parentElement.children.length > 1) return; const s = getComputedStyle(x.parentElement), r = x.parentElement.getBoundingClientRect(), m = (r.top + parseFloat(s.paddingTop) + r.bottom - parseFloat(s.paddingBottom) - parseFloat(s.borderBottomWidth)) / 2, off = mid(x.getBoundingClientRect()) - m; if (Math.abs(off) > 1.5) wrong.push(`${off.toFixed(1)} px beside the middle of its row: ${where(x)}`); });
// 4. nothing sticks out of its card, or out of the page
document.querySelectorAll('.card, .figures, .lane, .band .in').forEach(c => { if (!seen(c)) return; const o = c.getBoundingClientRect(); c.querySelectorAll('table, button, select, input, .chip, .pill, .tag, .num').forEach(x => { if (!seen(x) || x.closest('.seg, #tabs')) return; const r = x.getBoundingClientRect(); if (r.right > o.right + 1 || r.left < o.left - 1) wrong.push(`${Math.round(r.right - o.right)} px out of its card: ${where(x)}`); }); });
if (document.documentElement.scrollWidth > innerWidth) wrong.push(`the page is ${document.documentElement.scrollWidth - innerWidth} px too wide`);
// 5. tables begin where the title of their card begins, and columns of numbers end on one line
if (innerWidth > 720) document.querySelectorAll('.card table').forEach(t => { const card = t.closest('.card'), h = card.querySelector(':scope > h2'), c = [...t.querySelectorAll('th')].find(seen) || t.querySelector('td'); if (!h || !seen(h) || !c || !seen(t)) return; const a = letter(h), b = letter(c); if (a && b && Math.abs(a.left - b.left) > 1.5) wrong.push(`a table begins ${(b.left - a.left).toFixed(0)} px beside "${clean(h.textContent)}"`); });
document.querySelectorAll('table').forEach(t => { if (!seen(t) || innerWidth <= 720) return; const ends = {}; t.querySelectorAll('td.r').forEach(d => { if (seen(d)) (ends[d.dataset.label] = ends[d.dataset.label] || new Set()).add(Math.round(d.getBoundingClientRect().right)); }); Object.entries(ends).forEach(([k, v]) => { if (Math.max(...v) - Math.min(...v) > 1) wrong.push(`the numbers under "${k}" end at ${[...v]}`); }); });
// 6. no word of ordinary length is cut in two
document.querySelectorAll('td, th, .client, .state, .bars .nm, button').forEach(e => { if (!seen(e)) return; const w = document.createTreeWalker(e, NodeFilter.SHOW_TEXT); for (let n; (n = w.nextNode());) for (const m of n.data.matchAll(/\p{L}{3,14}/gu)) { const r = document.createRange(); r.setStart(n, m.index); r.setEnd(n, m.index + m[0].length); const tops = new Set([...r.getClientRects()].filter(q => q.width).map(q => Math.round(q.top))); if (tops.size > 1) wrong.push(`"${m[0]}" is cut in two: ${where(e)}`); } });
return { dots: dots.length, wrong: [...new Set(wrong)] };
"""


@unittest.skipUnless(browser.find(), "needs Chrome or Chromium")
class BrowserCase(ProxyCase):
    machines = {"studio": {"models": [Q8, Q4], "loaded": Q8, "single": True}, "laptop": {"models": [Q4], "loaded": Q4, "single": True},
                "old-tower-in-the-basement": {"models": [Q4], "loaded": Q4}}
    config = {"default_chain": [Q8, Q4], "routes": {Q4: ["laptop", "old-tower-in-the-basement", "studio"]}, "name": "Home"}
    extra_env = {"LLM_PROXY_ADMIN_KEY": KEY, "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789"}

    def setUp(self):
        super().setUp()
        self.addCleanup(self.stop_browser)
        self.b = browser.Browser()
        self.url = f"http://127.0.0.1:{self.port}"

    def stop_browser(self):
        if hasattr(self, "b"):
            self.b.close()

    def admin(self, path, method="POST", **body):
        st, data, _ = self.req(method, path, body, headers=ADMIN)
        self.assertEqual(st, 200, data)
        return data

    def jobs(self):
        return self.req("GET", "/api/queue", headers=ADMIN)[1]["jobs"]

    def send(self, who, priority="normal", model=Q8):
        def run():
            try:
                self.chat(model, headers={"X-Client": who, "X-Priority": priority}, text="SLOW", timeout=200)
            except OSError:                      # the proxy was stopped at the end of the test
                pass
        n = len(self.jobs())
        threading.Thread(target=run, daemon=True).start()
        self.wait_for(lambda: len(self.jobs()) > n, msg=who + " in the queue")

    def busy(self, seconds):
        for m in ("studio", "laptop"):
            self.mode(m, delay=seconds)
        for who, priority in (("code-agent", "high"), ("kitchen-tablet", "normal"), ("home-assistant", "normal"), ("document-indexer-nightly-run", "background")):
            self.send(who, priority)
        self.send("notes-app", model=Q4)

    def sign_in(self):
        self.b.look(1280, 900)
        self.b.go(self.url + "/chat", "document.querySelector('#model option')")
        self.assertTrue(self.b.js(f"return (await fetch('/api/login', {{ method: 'POST', body: JSON.stringify({{ key: '{KEY}' }}) }})).ok"))

    def dashboard(self, size=(949, 1325), at=""):
        self.b.look(*size)
        self.b.go(self.url + "/dashboard" + at, "document.querySelector('#machineList td') && document.querySelector('#tiles .fig') && /\\d/.test(document.querySelector('#qSummary').textContent)")

    def text(self, css):
        return self.b.js(f"const e = document.querySelector({css!r}); return e ? e.innerText : null")

    def press(self, css):
        self.b.js(f"document.querySelector({css!r}).click()")


class TestInLine(BrowserCase):
    def test_everything_lines_up(self):
        for n in ("code-agent", "kitchen-tablet"):
            self.admin("/api/keys/create", name=n, weight=2)
        self.admin("/api/tags", tag="kitchen-tablet", max_per_hour=50)
        self.admin("/api/machines/settings", id="laptop", trust="limited")
        try:
            self.admin("/api/cloud/accounts", provider="openai", label="made up, keeps nothing at all", api_key="sk-made-up-0001")
        except AssertionError:
            pass                                 # needs the cryptography package: then without that row
        for m in ("studio", "laptop"):
            self.assertEqual(self.chat({"studio": Q8, "laptop": Q4}[m], headers={"X-Client": "home-assistant"})[0], 200)
        self.busy(150)
        self.admin("/api/machines/enable", id="old-tower-in-the-basement", enabled=False)
        self.admin("/api/queue/next", id=next(j["id"] for j in self.jobs() if j["tag"].startswith("document")))
        self.sign_in()
        wrong, dots = [], 0
        for size in SIZES:
            for page in ("dashboard", "dashboard#client=code-agent", "chat") + tuple("dashboard#" + t for t in TABS[1:]) + tuple("settings#" + t for t in ("overview", "accounts", "models", "trust", "privacy", "activity", "sharing", "history")):
                for dark in (False, True) if size == (949, 1325) else (False,):
                    self.b.look(*size, dark)
                    ready = {"dashboard": "document.querySelector('#recent td') && document.querySelector('#queue td')", "chat": "document.querySelector('#model option')"}.get(page.split("#")[0], "document.querySelector('#steps li')")
                    self.b.go(f"{self.url}/{page}", ready + (" && document.querySelector('#shBody .job')" if "client=" in page else ""))
                    self.b.js("document.querySelectorAll('details').forEach(d => { d.open = true; }); await new Promise(r => setTimeout(r, 250));")
                    found = self.b.js(MEASURE)
                    dots += found["dots"]
                    wrong += [f"{size[0]} px{', dark' if dark else ''}, {page}: {w}" for w in found["wrong"]]
        self.assertGreater(dots, 200)            # it did look at something
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong[:60]))
        self.assertEqual(self.b.errors, [])


class TestTabs(BrowserCase):
    shown = "return [...document.querySelectorAll('[data-tab]')].filter(t => t.offsetHeight).map(t => t.dataset.tab)"

    def fill(self):
        """An ordinary home: a dozen clients, keys, limits, and more requests than the lists show."""
        names = ["code-agent", "kitchen-tablet", "home-assistant", "notes-app", "photo-sorter", "StudioMac", "LaptopAgent", "web-builder"]
        for n in names:
            self.admin("/api/keys/create", name=n)
        for n in names[:5]:
            self.admin("/api/tags", tag=n, max_per_hour=50)
        for i in range(56):
            self.assertEqual(self.chat((Q8, Q4)[i % 2], headers={"X-Client": names[i % 8]})[0], 200)
        for i in range(10):
            for on in (False, True):
                self.admin("/api/machines/enable", id="laptop", enabled=on)

    def test_short_on_a_phone(self):
        self.fill()
        self.busy(150)
        for i in range(12):                                     # a long line
            self.send("photo-sorter")
        self.sign_in()
        long = {}
        for t in TABS:
            self.dashboard((375, 812), "#" + t)
            self.b.wait("document.querySelector('#recent td')")
            self.assertEqual(self.b.js(self.shown), [t])
            long[t] = round(self.b.js("return document.documentElement.scrollHeight") / 812, 1)
        self.assertLessEqual(max(long.values()), 5, long)
        self.dashboard((375, 812))                              # the state and the queue, without scrolling far
        order = self.b.js("return ['.scene', '#parts', '#queue'].map(q => document.querySelector(q).getBoundingClientRect().top)")
        self.assertEqual(order, sorted(order))
        self.assertLess(order[1], 812 * 1.5, "the line at the top pushes everything else away")
        # what is left out at first is one press away
        waiting = "return [...document.querySelectorAll('#queue tbody tr')].filter(r => r.offsetHeight).length"
        self.assertEqual(self.b.js(waiting), 10)
        self.b.press("document.querySelector('[data-all=queue]')")
        self.assertEqual(self.b.js(waiting), 17)
        self.dashboard((375, 812), "#log")
        self.b.wait("document.querySelectorAll('#recent tbody tr').length === 50")
        rows = "return [...document.querySelectorAll('#recent tbody tr')].filter(r => r.offsetHeight).length"
        self.assertEqual(self.b.js(rows), 10)
        self.b.press("document.querySelector('[data-all=recent]')")
        self.assertEqual(self.b.js(rows), 50)
        self.dashboard(at="#log")                               # a wide page shows them all
        self.b.wait("document.querySelectorAll('#recent tbody tr').length === 50")
        self.assertEqual(self.b.js(rows + " - document.querySelectorAll('button.more').length + [...document.querySelectorAll('button.more')].filter(b => !b.offsetHeight).length"), 50)
        self.assertEqual(self.b.errors, [])

    def test_addresses(self):
        self.assertEqual(self.chat(Q8, headers={"X-Client": "code-agent"})[0], 200)
        self.sign_in()
        for at, tab in [("", "now"), ("#nothing", "now"), ("#%", "now"), ("#keysApproved", "clients"), ("#costHero", "cost"), ("#cats", "models")] + [("#" + t, t) for t in TABS]:
            self.dashboard(at=at)
            self.assertEqual((at, self.b.js(self.shown)), (at, [tab]))
            self.assertEqual(self.b.js("return [...document.querySelectorAll('#parts [aria-current]')].map(a => a.hash)"), ["#" + tab])
        # a press, back, and the page of a client over the tab it was opened from
        self.dashboard()
        self.b.press("document.querySelector('#parts a[href=\"#use\"]')")
        self.b.wait("document.querySelector('#loadChart svg')")
        self.assertLess(abs(self.b.js("const b = document.querySelector('#loadChart'); return b.querySelector('svg').getBoundingClientRect().width - b.clientWidth")), 2)
        self.b.press("document.querySelector('#parts a[href=\"#clients\"]')")
        self.b.press("document.querySelector('#byTag .client')")
        self.b.wait("document.querySelector('#sheet').open && location.hash === '#client=code-agent'")
        self.b.press("document.querySelector('#shClose')")
        self.b.wait("!document.querySelector('#sheet').open && location.hash === '#clients'")
        self.assertEqual(self.b.js(self.shown), ["clients"])
        self.b.js("history.go(-3)")
        self.b.wait("location.hash === '#use'")
        self.b.wait("document.querySelector('[data-tab=use]').offsetHeight")
        # the time range is one for all tabs that depend on it
        self.b.press("document.querySelector('[data-range=\"7d\"]')")
        for t in ("clients", "machines", "models", "cost"):
            self.b.press(f"document.querySelector('#parts a[href=\"#{t}\"]')")
            self.assertEqual(self.b.js("return [...document.querySelectorAll('#rangeSeg [aria-pressed=true]')].filter(b => b.offsetHeight).map(b => b.dataset.range)"), ["7d"], t)
        self.assertEqual(self.b.errors, [])

    def test_a_new_tab_begins_at_its_top(self):
        self.fill()
        self.sign_in()
        self.dashboard((375, 812), "#clients")
        self.b.js("let y = -1; while (y !== scrollY) { y = scrollY; await new Promise(r => setTimeout(r, 300)); }")     # the browser glides to #clients first
        self.b.js("window.scrollTo({ top: 2000, behavior: 'instant' })")
        self.b.js("document.querySelector('#parts a[href=\"#cost\"]').click()")
        self.b.wait("document.querySelector('[data-tab=cost]').offsetHeight")
        top, bar = self.b.js("return ['[data-tab=cost]', '#parts'].map(q => document.querySelector(q).getBoundingClientRect()).map((r, i) => i ? r.bottom : r.top)")
        self.assertLess(abs(top - bar), 12)

    def test_signed_out(self):
        for at in ("#log", "#clients"):                         # not for visitors: they get the queue, and no empty page
            self.dashboard(at=at)
            self.assertEqual(self.b.js(self.shown), ["now"])
            self.assertEqual(self.b.js("return [...document.querySelectorAll('#parts a')].filter(a => a.offsetHeight).map(a => a.hash)"), ["#now", "#use", "#machines", "#models", "#cost"])
        self.b.js(f"await fetch('/api/login', {{ method: 'POST', body: JSON.stringify({{ key: '{KEY}' }}) }})")
        self.b.wait("document.querySelector('[data-tab=clients]').offsetHeight")      # after signing in it is where they wanted to go
        self.assertEqual(self.b.errors, [])


class TestNextButton(BrowserCase):
    def test_press_and_take_back(self):
        self.busy(60)
        self.sign_in()
        for size in ((949, 1325), (375, 812), (1325, 949)):
            self.dashboard(size)
            jid = next(j["id"] for j in self.jobs() if j["tag"] == "home-assistant")
            button = f"[data-keep=n{jid}]"
            self.assertEqual(self.text(button), "Next")
            self.assertEqual(self.b.js("return document.querySelectorAll('#queue button[data-keep^=n]').length"), 3)       # not on the two that run
            self.press(button)
            self.b.wait(f"document.querySelector('{button}').textContent === 'Undo next'")
            self.assertIn("home-assistant", self.text("#queue tr.next"))
            self.assertIn("next", self.text("#queue tr.next .state"))
            self.assertIn(f"You put home-assistant (#{jid}) first", self.text("#qNext"))
            self.b.wait("/home-assistant\\s*next/.test(document.querySelector('#scLine button').innerText)")               # at the top of the page too
            waiting = [j["tag"] for j in self.jobs() if j["state"] == "waiting"]
            self.assertEqual(waiting[0], "home-assistant")
            self.press(button)
            self.b.wait(f"document.querySelector('{button}').textContent === 'Next' && document.querySelector('#qNext').hidden")
        self.b.js("await fetch('/api/logout', { method: 'POST', body: '{}' })")
        self.admin("/api/queue/next", id=jid)
        self.dashboard()                         # a visitor: neither the button nor whose turn was moved
        self.assertEqual(self.b.js("return [document.querySelectorAll('#queue tbody tr').length, [...document.querySelectorAll('#queue button, #queue tr.next')].filter(x => x.offsetParent || x.matches('[data-keep^=n], .next')).length]"), [5, 0])
        self.assertNotIn("next", (self.text("#queue") + self.text("#scLine")).lower())
        self.assertTrue(self.b.js("return document.querySelector('#qNext').hidden"))
        self.assertEqual(self.b.errors, [])


class TestPausedMachines(BrowserCase):
    top = "return [...document.querySelectorAll('#scLanes .mname')].map(x => x.innerText.trim())"
    below = "return [...document.querySelectorAll('#mBody tr')].map(x => x.innerText.trim().split('\\n')[0].trim().split(' ')[0])"

    def pause(self, *names, on=False):
        for n in names:
            self.admin("/api/machines/enable", id=n, enabled=on)

    def test_none_some_all(self):
        self.sign_in()
        self.dashboard(at="#machines")
        self.assertEqual(self.b.js(self.top), ["studio", "laptop", "old-tower-in-the-basement"])
        self.assertTrue(self.b.js("return document.querySelector('#awayCount').hidden"))
        self.pause("studio")
        self.dashboard(at="#machines")
        self.assertEqual(self.b.js(self.top), ["laptop", "old-tower-in-the-basement"])
        self.assertEqual(self.b.js(self.below), ["laptop", "old-tower-in-the-basement", "Paused", "studio"])
        self.assertEqual(self.text("#awayCount").strip(), "1 paused")
        for path, key in (("/api/state", "machines"), ("/api/models/facts", "machines"), ("/api/share", "machines")):
            self.assertEqual([m["id"] for m in self.req("GET", path, headers=ADMIN)[1][key]], ["laptop", "old-tower-in-the-basement", "studio"], path)
        self.pause("laptop", "old-tower-in-the-basement")
        self.dashboard(at="#machines")
        self.assertEqual(self.b.js(self.top), [])
        self.assertIn("All 3 machines are paused.", self.text("#scLanes"))
        self.assertEqual(self.chat(Q8)[0], 404)                 # what that sentence says: a new request gets an error
        self.b.js("[...document.querySelectorAll('#mBody tr.off')].find(r => r.innerText.includes('laptop')).querySelector('.acts button').click()")          # Resume
        self.b.wait("document.querySelector('#scLanes .mname') && document.querySelector('#scLanes .mname').innerText.includes('laptop')")
        self.assertEqual(self.b.errors, [])

    def test_a_machine_that_still_works_is_seen_until_it_is_done(self):
        self.mode("studio", delay=4)
        self.send("code-agent")
        self.pause("studio")
        self.sign_in()
        self.dashboard()
        self.assertEqual(self.b.js(self.top), ["laptop", "old-tower-in-the-basement", "studio"])
        self.assertIn("finishes what it began", self.text("#scLanes"))
        self.b.wait("document.querySelectorAll('#scLanes .mname').length === 2")


class TestStoppedMachines(BrowserCase):
    """A machine on which no model is loaded stands under Machines and not at the top. So does one that is gone for more than an hour."""
    top, below, pause = TestPausedMachines.top, TestPausedMachines.below, TestPausedMachines.pause
    row = "[...document.querySelectorAll('#mBody tr')].find(r => r.innerText.includes('%s'))"
    later = "const real = Date.now.bind(Date); Date.now = () => real() + 3700e3;"

    def machine(self, name):
        return [m for m in self.req("GET", "/api/state", headers=ADMIN)[1]["machines"] if m["id"] == name][0]

    def stop(self, name, **more):
        self.mode(name, state="stopped", loaded=None, **more)
        self.wait_for(lambda: self.machine(name)["state"] == "stopped", msg=name + " stopped")

    def events(self):
        return [str(e) for e in self.req("GET", "/api/stats?range=24h", headers=ADMIN)[1]["events"]]

    def test_stopped_is_below_and_can_be_started(self):
        self.sign_in()
        self.admin("/api/machines/settings", id="studio", api_key="machine-key-made-up")
        self.dashboard(at="#machines")
        self.assertEqual(self.b.js(self.top), ["studio", "laptop", "old-tower-in-the-basement"])
        self.stop("studio")
        self.b.wait("document.querySelectorAll('#scLanes .mname').length === 2")                     # without a reload
        self.assertEqual(self.b.js(self.top), ["laptop", "old-tower-in-the-basement"])
        self.assertNotIn("studio", self.text(".scene"))
        self.assertEqual(self.b.js(self.below), ["laptop", "old-tower-in-the-basement", "Not", "studio"])
        self.assertIn("Not running (1)", self.text("#mBody"))
        self.assertEqual(self.text("#awayCount").strip(), "1 stopped")
        self.assertTrue(any("studio is stopped" in e for e in self.events()))                         # and it is written down that it happened
        self.assertEqual(self.b.js("return [...document.querySelectorAll('#mBody button')].filter(x => x.textContent === 'Start').length"), 1)
        self.mode("studio", load="slow", delay=6)
        self.b.press(f"[...{self.row % 'studio'}.querySelectorAll('button')].find(x => x.textContent === 'Start')")
        self.b.wait("document.querySelector('#mMsg').textContent.includes('studio is starting')")
        self.b.wait("[...document.querySelectorAll('#scLanes .mstate')].some(x => x.textContent === 'starting')")             # it is back at the top while it loads
        self.b.wait(f"document.querySelectorAll('#scLanes .lane.off').length === 0 && {self.row % 'studio'}.innerText.includes('ready') && document.querySelector('#awayCount').hidden")
        self.assertEqual([self._req(self.ports["studio"], "GET", "/_hits")[1][k] for k in ("loads", "load_auth")], [1, "Bearer machine-key-made-up"])
        self.assertEqual(self.b.js(self.top), ["studio", "laptop", "old-tower-in-the-basement"])
        self.assertEqual(self.b.errors, [])

    def test_a_request_starts_it_as_the_page_says(self):
        self.stop("laptop")
        self.stop("old-tower-in-the-basement")
        self.stop("studio")
        self.sign_in()
        self.dashboard(at="#machines")
        self.assertEqual(self.b.js(self.top), [])
        self.assertIn("No machine is running: 3 stopped. A request for one of its models starts a stopped machine.", self.text("#scLanes"))
        self.assertEqual(self.chat(Q4)[0], 200)
        self.pause("laptop")
        self.b.wait("document.querySelector('#scLanes').innerText.includes('No machine is running: 2 stopped, 1 paused.')")
        self.assertEqual(self.text("#awayCount").strip(), "3 not running")
        self.assertEqual(self.b.js(self.below), ["Not", "studio", "old-tower-in-the-basement", "Paused", "laptop"])

    def test_gone_by_accident(self):
        """A machine that went away just now stays at the top and says so. After an hour it is under Machines, and the menu counts it in another colour."""
        self.sign_in()
        self.dashboard(at="#machines")
        self.stop_machine("laptop")
        self.b.wait("document.querySelector('#scLanes').innerText.includes('offline for')")
        self.assertEqual(self.b.js(self.top), ["studio", "laptop", "old-tower-in-the-basement"])
        self.assertTrue(self.b.js("return document.querySelector('#awayCount').hidden"))
        self.b.js(self.later)
        self.b.wait("document.querySelectorAll('#scLanes .mname').length === 2")
        self.b.wait("document.querySelector('#awayCount').textContent === '1 offline' && document.querySelector('#awayCount').matches('.warn')")
        self.b.wait("document.querySelector('#mBody').innerText.includes('Not running (1)')")
        self.assertEqual(self.b.js(self.below), ["studio", "old-tower-in-the-basement", "Not", "laptop"])
        self.assertNotIn("Start", self.b.js(f"return [...{self.row % 'laptop'}.querySelectorAll('button')].map(x => x.textContent)"))       # nothing there that could hear it
        self.assertEqual(self.b.errors, [])

    def test_the_rest_of_the_dashboard_keeps_working(self):
        """Hiding a stopped machine changes only the top section. The counts, the line, the queue and the machine list carry on,
        and the machine that is still working keeps its lane and its job with the data it had."""
        self.sign_in()
        self.mode("studio", delay=90)                     # long enough that the job is still running while a machine stops
        self.send("code-agent")                           # Q8 lives on studio only, and studio takes one request at a time
        self.send("kitchen-tablet")                       # so this one waits
        self.wait_for(lambda: sorted(j["state"] for j in self.jobs()) == ["running", "waiting"], msg="one running, one waiting")
        self.dashboard()
        self.wait_for(lambda: self.text("#scRun") == "1" and self.text("#scWait") == "1", msg="the counts on the page")
        self.assertEqual(self.b.js(self.top), ["studio", "laptop", "old-tower-in-the-basement"])
        self.assertEqual(self.b.js("return document.querySelectorAll('#scLanes .slot').length"), 1)        # the running job in its lane
        self.assertEqual(self.b.js("return document.querySelectorAll('#scLine .inline-who').length"), 1)    # the waiting client in the line

        self.mode("old-tower-in-the-basement", state="stopped")       # an idle machine stops; nothing runs on it
        self.wait_for(lambda: self.machine("old-tower-in-the-basement")["state"] == "stopped", msg="old-tower stopped")
        self.b.wait("document.querySelectorAll('#scLanes .mname').length === 2")

        self.assertEqual(self.b.js(self.top), ["studio", "laptop"])  # the top section keeps the machines still working
        self.assertEqual(self.b.js("return document.querySelectorAll('#scLanes .slot').length"), 1)        # and the job that was running, with its data
        self.assertEqual(self.b.js("return document.querySelectorAll('#scLine .inline-who').length"), 1)   # the waiting client is still in the line
        self.assertEqual(self.text("#scRun"), "1")
        self.assertEqual(self.text("#scWait"), "1")
        qsum = self.text("#qSummary") or ""
        self.assertIn("1 running", qsum)
        self.assertIn("1 waiting", qsum)
        self.assertEqual(self.b.js("return document.querySelectorAll('#queue tbody tr').length"), 2)
        qtext = self.text("#queue") or ""
        self.assertIn("code-agent", qtext)
        self.assertIn("kitchen-tablet", qtext)
        mbody = self.text("#mBody") or ""
        for name in ("studio", "laptop", "old-tower-in-the-basement"):
            self.assertIn(name, mbody)                                       # the machine list keeps every machine
        self.assertEqual(self.text("#awayCount").strip(), "1 stopped")
        self.assertEqual(self.b.errors, [])


if __name__ == "__main__":
    unittest.main()
