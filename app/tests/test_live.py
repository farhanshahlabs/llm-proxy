"""Changes show at once: every control of live_table.py in a real browser, in the window where it was pressed, in a second one beside it and
on the other pages, without a reload. And what must not happen while pages renew themselves. Skips where there is no Chrome."""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser  # noqa: E402
import live_table as table  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402
from live_table import CHAT, DASH, HERE, SETT  # noqa: E402
from test_browser import ADMIN, KEY, BrowserCase  # noqa: E402
from test_proxy import Q4, Q8  # noqa: E402

AT_ONCE, SOON = 2.5, 6.0                         # seconds: in the window where it was changed, and everywhere else
READY = {DASH: "Q('#machineList td') && Q('#tiles .fig') && /\\d/.test(T(Q('#qSummary'))) && Q('#cats tr') && Q('#routes tr')",
         SETT: "Q('#steps li') && Q('#cmBody tr') && Q('#shNames tr') && Q('#trPlaces select') && Q('#gKinds input') && Q('#clBody tr')", CHAT: "Q('#model option')"}


class LiveCase(BrowserCase):
    machines = {"studio": {"models": [Q8, Q4], "loaded": Q8, "single": True}, "laptop": {"models": [Q4], "loaded": Q4, "single": True}, "tower": {"models": [Q4], "loaded": Q4}}
    config = {"default_chain": [Q8, Q4], "routes": {Q4: ["studio", "laptop", "tower"]}, "name": "Home"}

    def setUp(self):
        super().setUp()
        self.windows = []
        self.b.look(1280, 900)
        self.b.go(self.url + "/chat", "document.querySelector('#model option')")
        self.b.js(f"await fetch('/api/login', {{ method: 'POST', body: JSON.stringify({{ key: '{KEY}' }}) }})")

    def open(self, page, window=None, quick=False):
        """quick: the page asks for news five times as often. For windows that only have to show what was changed elsewhere: then the time is not spent
        on their next question. How soon that comes in reality, and how often they ask, is tested in TestNothingIsLost."""
        w = window or self.b.window()
        if quick:
            w.call("Page.addScriptToEvaluateOnNewDocument", source="const often = window.setInterval; window.setInterval = (f, ms, ...x) => often(f, ms >= 2000 ? ms / 5 : ms, ...x);")
        if w not in self.windows:
            self.windows.append(w)
            w.look(1280, 900)
            w.call("Page.addScriptToEvaluateOnNewDocument", source=table.HELPERS)
        w.go(f"{self.url}/{page}", READY[page.split("#")[0]])
        return w

    def sees(self, w, condition, seconds):
        try:
            w.wait(condition, seconds)
            return True
        except AssertionError:
            return False
        except RuntimeError:                     # a row that isn't there at all
            return False

    def walk(self, rows, me, others):
        """What doesn't show, in words. others: {page: window}; the one of the same page as `me` is the second window beside it."""
        page, wrong = DASH if "/dashboard" in me.js("return location.href") else SETT, []
        for name, where, do, both, more in rows:
            if page == SETT:
                me.js(f"location.hash = '#{where}'; await new Promise(r => setTimeout(r, 60))")
            do(me)
            begun = time.time()
            for place, condition in both.items():
                if not self.sees(me, condition, max(0.3, begun + AT_ONCE - time.time())):
                    wrong.append((name, "this window", place))
            for (w, place), condition in more.items():
                if w == HERE and not self.sees(me, condition, max(0.3, begun + AT_ONCE - time.time())):
                    wrong.append((name, "this window", place))
            for place, condition in both.items():
                if not self.sees(others[page], condition, max(0.3, begun + SOON - time.time())):
                    wrong.append((name, "second window", place))
            for (w, place), condition in more.items():
                if w != HERE and not self.sees(others[w], condition, max(0.3, begun + SOON - time.time())):
                    wrong.append((name, w, place))
            if self.progress:
                print(name, [x[1:] for x in wrong if x[0] == name] or "ok", flush=True)
            if self.reload:                      # an older version: every row begins with pages that show what is true
                for w in {id(w): w for w in [me, *others.values()]}.values():
                    at = w.js("return location.href.split('/').pop()")
                    self.open(at, w)
                    if at.startswith(DASH):
                        w.js(self.unfold)
                        if "client=" in at:
                            w.wait("btn(Q('#shBody'), 'Change limits')")
        return wrong

    progress = bool(os.environ.get("LLMPROXY_TEST_TABLE"))
    reload = False
    unfold = "A('[data-tab=cost] details').forEach(d => { d.open = true; })"

    def fill_queue(self):
        for m in self.machines:
            self.mode(m, delay=200)
        for m in ("new-app", "other-app"):       # keys that wait for approval
            self.assertEqual(self.chat(Q8, headers={"Authorization": f"Bearer {m}"})[0], 200)
        for who in ("code-agent", "home-assistant", "to-cancel"):
            self.send(who)


class TestTable(LiveCase):
    def test_dashboard(self):
        self.fill_queue()
        others = {p: self.open(p, quick=True) for p in (DASH, SETT, CHAT)}
        me = self.open(DASH, self.b)
        for w in (me, others[DASH]):
            w.js(self.unfold)
        first = me.js(f"return [...sel('Cloud price for {Q8}').options][1].value")
        rows = [(n, p, table.choose(f"sel('Cloud price for {Q8}')", first) if n == "Cost: price of a model" else do,
                 {k: v.replace("window.first", json.dumps(first)) for k, v in both.items()}, more) for n, p, do, both, more in table.DASHBOARD]
        wrong = self.walk(rows, me, others)
        me.wait("row('#queue', 'code-agent')")
        me.press("row('#queue', 'code-agent').querySelector('.client')")
        me.wait("Q('#shBody .job')")
        wrong += self.walk(table.CLIENT, me, others)
        me.press("Q('#shClose')")
        me.press("row('#queue', 'home-assistant').querySelector('.client')")
        me.wait("Q('#shBody .job') && btn(Q('#shBody .job'), 'Next')")
        wrong += self.walk(table.CLIENT_WAITING, me, others)
        self.assertEqual(wrong, [], "\n" + "\n".join(map(str, wrong)))
        self.assertEqual([w.errors for w in self.windows], [[]] * len(self.windows))

    def test_settings(self):
        provider = FakeProvider()
        provider.start()
        self.addCleanup(provider.stop)
        provider.script = [401] * 9
        self.admin("/api/keys/create", name="phone")
        try:
            self.admin("/api/cloud/accounts", provider="openai", label="local stand-in", api_key="sk-made-up-0003", base_url=provider.url + "/v1")
        except AssertionError:
            self.skipTest("needs the cryptography package")
        me, others = self.open(SETT, self.b), {p: self.open(p, quick=True) for p in (DASH, SETT, CHAT)}
        wrong = self.walk(table.SETTINGS, me, others)
        self.assertEqual(wrong, [], "\n" + "\n".join(map(str, wrong)))
        self.assertEqual([w.errors for w in self.windows], [[]] * len(self.windows))


# Every answer of the proxy to this page can be held back, or replaced by a refusal.
FETCH = """
const real = window.fetch; window.asked = []; window.slow = []; window.refuse = null; window.cut = false;
window.fetch = async (url, o) => {
  const what = ((o && o.method) || 'GET') + ' ' + url; asked.push(what);
  if (o && o.method && window.refuse) { const text = window.refuse; window.refuse = null; return new Response(JSON.stringify({ ok: false, error: text }), { status: 400, headers: { 'Content-Type': 'application/json' } }); }
  if (window.cut) throw new TypeError('no connection');
  const i = slow.findIndex(x => what.startsWith(x[0])), wait = i < 0 ? 0 : slow.splice(i, 1)[0][1], r = await real(url, o);
  if (wait) { const copy = await r.clone().text(); await new Promise(f => setTimeout(f, wait)); asked.push('late ' + what); return new Response(copy, { status: r.status, headers: r.headers }); }
  return r;
};
"""
TOWER = "row('#mBody', 'tower')"


class TestNothingIsLost(LiveCase):
    """What must not happen while a page renews itself."""

    def two(self, page=DASH, twice=True):
        a = self.open(page, self.b)
        b = self.open(page) if twice else None
        for w in filter(None, (a, b)):
            w.js(FETCH)
        return a, b

    def order(self):
        return [m["id"] for m in next(m for m in self.req("GET", "/api/state", headers=ADMIN)[1]["models"] if m["id"] == Q4)["machines"]]

    def tearDown(self):
        errors = [w.errors for w in self.windows]
        super().tearDown()
        self.assertEqual(errors, [[]] * len(errors))

    # ---- somebody is writing
    def test_a_field_keeps_its_text_and_the_cursor(self):
        a, _ = self.two(twice=False)
        a.press("btn(%s, 'Machine key')" % TOWER)
        a.js(self.unfold)
        fields = ("%s.querySelector('.mkey input')" % TOWER, "Q('#mName')", "Q('#tName')", "Q('#cDesc')", "Q('#aHook')", "Q('#plName')", "Q('#ovTag')")
        for n, field in enumerate(fields):
            a.type_text(field, "half a word")
            a.js(f"window.mine = {field}; mine.setSelectionRange(4, 6)")
            self.admin("/api/machines/settings", id="tower", concurrency=n + 1)            # the row, the lists around it, everything
            self.admin("/api/tags", tag="kitchen", max_in_flight=n + 1)
            self.admin("/api/alerts", queue_backlog=n + 20)
            self.admin("/api/price_list", **{"name": "made-up", "in": n, "out": n})
            self.admin("/api/default_chain", models=[Q4, Q8] if n % 2 else [Q8, Q4])
            a.wait(f"T(row('#tags', 'kitchen')).includes('{n + 1}') && T(Q('#effective')).includes('{(Q4 if n % 2 else Q8).split('/')[1]}')", SOON)
            time.sleep(0.4)
            self.assertEqual(a.js("return [document.activeElement === mine, mine.isConnected, mine.value, mine.selectionStart, mine.selectionEnd]"), [True, True, "half a word", 4, 6], field)
        # the row in which somebody wrote has waited; now it shows what was changed, and the text is still there
        a.wait("sel('Requests at once for tower').value === '7' || sel('Requests at once for tower').value === ''", SOON)
        self.assertEqual(a.js("return %s.querySelector('.mkey input').value" % TOWER), "half a word")

    def test_a_row_that_moves_takes_the_text_with_it(self):
        a, _ = self.two(twice=False)
        a.press("btn(%s, 'Machine key')" % TOWER)
        a.type_text("%s.querySelector('.mkey input')" % TOWER, "half a key")
        self.admin("/api/machines/enable", id="tower", enabled=False)
        a.wait("T(Q('#awayCount')) === '1 paused'", SOON)
        self.assertTrue(a.js("return document.activeElement.value === 'half a key'"))
        a.press("Q('#machines')")                # somewhere else
        a.wait("%s.classList.contains('off') && %s.querySelector('.mkey input').value === 'half a key'" % (TOWER, TOWER), SOON)

    def test_the_admin_key_is_not_wiped_while_it_is_typed(self):
        a, _ = self.two(twice=False)
        a.js("await fetch('/api/logout', { method: 'POST', body: '{}' })")
        a.wait("Q('#authbar input')", 8)
        a.type_text("Q('#authbar input')", "half of the k")
        time.sleep(6)                            # 4.7.0 emptied it with every load
        self.assertTrue(a.js("return document.activeElement === Q('#authbar input') && Q('#authbar input').value === 'half of the k'"))

    # ---- something is open
    def test_an_open_list_stays_open(self):
        """A browser without a window closes the list by itself after a moment, so the page is told that it is still open: once in the way of new
        browsers (:open), once as in older ones, where the page goes by the press."""
        fields = {DASH: (("sel('Requests at once for tower')", "sel('Requests at once for tower').value === '3'"),
                         ("Q('#cModels select')", f"![...Q('#cModels select').options].some(o => o.value === '{Q4}')"),
                         (f"sel('Cloud price for {Q8}')", f"[...sel('Cloud price for {Q8}').options].some(o => o.value === 'made-up')")),
                  CHAT: (("Q('#model')", f"![...Q('#model').options].some(o => o.value === '{Q4}')"),)}
        windows = [(self.open(DASH, self.b), DASH, True), (self.open(CHAT), CHAT, True), (self.open(DASH), DASH, False), (self.open(CHAT), CHAT, False)]
        for w, page, knows in windows:
            if not knows:
                w.call("Page.addScriptToEvaluateOnNewDocument", source="const can = CSS.supports; CSS.supports = (...x) => /open/.test(x[0]) ? false : can.apply(CSS, x);")
                self.open(page, w)
            w.js("const m = Element.prototype.matches; Element.prototype.matches = function (s) { return s === ':open' ? this === window.mine : m.call(this, s); }")
        for turn in range(3):                    # one list in each window at the same time, so that the waiting is done once for all
            now = [(w, knows, *fields[page][turn]) for w, page, knows in windows if turn < len(fields[page])]
            for w, knows, field, _ in now:
                w.reveal(field)
                if knows:
                    w.press(field)
                w.js(f"window.mine = {field}; window.was = mine.outerHTML; mine.focus()")
                if not knows:
                    w.js("mine.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })); mine.dispatchEvent(new PointerEvent('pointerup', { bubbles: true }))")
            self.admin("/api/machines/settings", id="tower", concurrency=3)
            self.admin("/api/models/enable", model=Q4, enabled=False)
            self.admin("/api/price_list", **{"name": "made-up", "in": 1, "out": 1})
            time.sleep(SOON - 1)
            for w, *_ in now:
                w.js("document.body.dispatchEvent(new KeyboardEvent('keyup', { key: 'a', bubbles: true })); document.body.dispatchEvent(new PointerEvent('pointerup', { bubbles: true }))")
            time.sleep(1)                        # neither time nor anything else that happens on the page closes it
            for w, knows, field, new in now:
                self.assertEqual(w.js("return [mine.isConnected, mine.outerHTML === was, document.activeElement === mine]"), [True, True, True], (knows, field))
                w.js("const m = mine; window.mine = null; m.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); m.dispatchEvent(new KeyboardEvent('keyup', { key: 'Escape', bubbles: true }))")
                w.wait(new, 1)                   # closed: at once, not with the next question
            self.admin("/api/machines/settings", id="tower", concurrency=0)
            self.admin("/api/models/enable", model=Q4, enabled=True)
            self.admin("/api/price_list", method="DELETE", name="made-up")
            for w, _, _, new in now:
                w.wait(f"!({new})", SOON)

    def test_the_page_of_a_client_and_what_is_unfolded_stay(self):
        self.mode("studio", delay=200)
        self.send("code-agent")
        a, b = self.two()
        a.press("row('#queue', 'code-agent').querySelector('.client')")
        a.wait("Q('#shBody .job')")
        a.js("Q('#sheet').scrollTop = 200; window.at = Q('#sheet').scrollTop")
        self.open(SETT + "#trust", b)
        b.js(f"card('{Q8}').open = true")
        self.admin("/api/overrides", tag="code-agent", mode="boost", minutes=30)
        self.admin("/api/models/facts", model=Q8, good_for="code")
        a.wait("T(Q('#shBody')).includes('boost for another')", SOON)
        b.wait(f"T(card('{Q8}')).includes('code')", SOON)
        self.assertEqual(a.js("return [Q('#sheet').open, Math.abs(Q('#sheet').scrollTop - at) < 2]"), [True, True])
        self.assertTrue(b.js(f"return card('{Q8}').open"))

    # ---- the page stays where it is
    def test_the_page_does_not_jump(self):
        a, _ = self.two(twice=False)
        for part, writes in (("#aHook", False), ("#cName", False), ("#costHero", False), ("#aHook", True)):
            a.reveal(f"Q('{part}')")
            if writes:                           # then it is their field that stays, whatever grows in the part of the page they see
                a.type_text(f"Q('{part}')", "https://")
            a.js(f"Q('{part}').scrollIntoView({{ block: 'center', behavior: 'instant' }}); await new Promise(f => setTimeout(f, 200)); "
                 f"window.mark = {json.dumps(writes)} ? Q('{part}') : A('[data-tab] h2, [data-tab] tr, [data-tab] li, [data-tab] label').find(e => {{ const r = e.getBoundingClientRect(); return r.height && r.top >= 0; }}); window.at = mark.getBoundingClientRect().top")
            self.admin("/api/machines", name="spare", url="http://127.0.0.1:9")            # a row more, above: in the band at the top, which grows, and in the list
            self.admin("/api/tags", tag="kitchen", max_in_flight=1)
            a.wait("row('#mBody', 'spare') && btn(row('#tags', 'kitchen'), 'Edit')", SOON)
            time.sleep(0.5)
            self.assertTrue(a.js("return mark.isConnected"), part)
            self.assertLess(abs(a.js("return mark.getBoundingClientRect().top - at")), 3, (part, writes))
            self.admin("/api/machines", method="DELETE", id="spare")
            self.admin("/api/tags", method="DELETE", tag="kitchen")
            a.wait("!row('#mBody', 'spare')", SOON)

    # ---- the order of things
    def test_a_late_answer_does_not_bring_back_what_was(self):
        a, _ = self.two(twice=False)
        a.js("slow.push(['GET /api/state', 3000])")
        a.wait("asked.filter(x => x === 'GET /api/state').length === 1", 8)                  # the page has just asked, and hears it in 3 seconds
        time.sleep(0.3)
        a.press("btn(%s, 'Pause')" % TOWER)
        a.wait("btn(%s, 'Resume')" % TOWER, AT_ONCE)
        back = a.js("let n = 0; const end = Date.now() + 9000; while (!asked.includes('late GET /api/state') && Date.now() < end || Date.now() < end - 6500) { if (!btn(row('#mBody', 'tower'), 'Resume')) n++; await new Promise(f => setTimeout(f, 20)); } "
                    "await new Promise(f => setTimeout(f, 300)); if (!btn(row('#mBody', 'tower'), 'Resume')) n++; return [asked.includes('late GET /api/state'), n]")
        self.assertEqual(back, [True, 0])

    def test_two_quick_presses_are_two_steps(self):
        a, _ = self.two(twice=False)
        self.assertEqual(self.order(), ["studio", "laptop", "tower"])
        chip = f"[...row('#routes', '{Q4}').querySelectorAll('.chip')].find(c => T(c).includes('tower'))"
        for pause, delay in ((0, 400), (0, 0), (0.3, 0)):                                     # a slow proxy, a quick one, and the page renewed between the two
            a.js(f"slow.push(['POST /api/routes', {delay}])")
            at = a.point(chip + ".querySelector('[aria-label=Earlier]')")
            for n in (1, 2):
                a.mouse("mousePressed", *at, count=n)
                a.mouse("mouseReleased", *at, count=n)
                time.sleep(pause)
            a.wait(f"/^1? ?tower.* > .*studio.* > .*laptop/.test(chips('#routes', '{Q4}'))", 4)
            time.sleep(0.5)
            self.assertEqual(self.order(), ["tower", "studio", "laptop"], (pause, delay))
            self.admin("/api/routes", model=Q4, order=["studio", "laptop", "tower"])
            a.wait(f"/studio.* > .*laptop.* > .*tower/.test(chips('#routes', '{Q4}'))", SOON)
            time.sleep(0.8)

    def test_two_windows_move_and_tick_at_the_same_time(self):
        a, b = self.two()
        for w, n in ((a, 0), (b, 1)):
            w.js("A('[data-tab=cost] details').forEach(d => { d.open = true; })")
        names = a.js("return A('#priceList input').filter(x => !x.checked).map(x => x.getAttribute('aria-label'))")[:2]
        for w, n in ((a, names[0]), (b, names[1])):                                          # b doesn't know yet what a did
            w.js(f"A('#priceList input').find(x => x.getAttribute('aria-label') === '{n}').click()")
        for w in (a, b):
            w.wait(" && ".join(f"A('#priceList input').find(x => x.getAttribute('aria-label') === '{n}').checked" for n in names), SOON)
        kept = self.req("GET", "/api/state", headers=ADMIN)[1]["compare"]
        self.assertTrue(all(n.replace("Compare ", "") in kept for n in names), kept)

    # ---- forms that aren't saved yet
    def test_a_form_that_is_being_filled_in_is_left_alone_and_says_it(self):
        a, b = self.two()
        b.type_text("Q('#aBack')", "11")
        b.press("Q('#aWait')")
        table.fill("Q('#aSave')", aBack="77")(a)
        b.wait("T(Q('.elsewhere')).includes('Changed in another window meanwhile')", SOON)
        self.assertEqual(b.js("return Q('#aBack').value"), "11")
        b.press("Q('#aSave')")
        b.wait("T(Q('#aMsg')).startsWith('Not saved yet')", AT_ONCE)
        self.assertEqual(self.req("GET", "/api/state", headers=ADMIN)[1]["alerts"]["queue_backlog"], 77)
        b.press("Q('#aSave')")                   # once more: now it is meant
        b.wait("T(Q('#aMsg')) === 'Saved.' && Q('.elsewhere').hidden", AT_ONCE)
        a.wait("Q('#aBack').value === '11'", SOON)
        b.type_text("Q('#aBack')", "12")
        table.fill("Q('#aSave')", aBack="78")(a)
        b.wait("btn(Q('.elsewhere'), 'Show the other version')", SOON)
        b.press("btn(Q('.elsewhere'), 'Show the other version')")
        b.wait("Q('#aBack').value === '78' && Q('.elsewhere').hidden", AT_ONCE)

    def test_saving_over_a_change_that_the_page_has_not_heard_of(self):
        a, _ = self.two(twice=False)
        a.type_text("Q('#aBack')", "11")
        a.js("slow.push(['GET /api/queue', 3000], ['GET /api/state', 3000]); await new Promise(f => setTimeout(f, 2100))")
        self.admin("/api/alerts", queue_backlog=77)
        a.press("Q('#aSave')")
        a.wait("T(Q('#aMsg')).includes('somebody changed this in another window')", 6)
        self.assertEqual(self.req("GET", "/api/state", headers=ADMIN)[1]["alerts"]["queue_backlog"], 77)
        self.assertEqual(a.js("return Q('#aBack').value"), "11")

    def test_the_forms_of_the_settings_page(self):
        a, b = self.two(SETT + "#privacy")
        b.type_text("Q('#gWords')", "Rosewood\nHalf a na")
        b.press("Q('#gKeys') && Q('#gKinds input[value=iban]')")                              # out of the field, still not saved
        self.admin("/api/cloud/gatekeeper", privacy={"extra_words": ["Virtanen"]})
        a.wait("Q('#gWords').value === 'Virtanen'", SOON)
        b.wait("T(Q('#savebar')).includes('Changed in another window meanwhile')", SOON)
        self.assertEqual(b.js("return Q('#gWords').value"), "Rosewood\nHalf a na")
        b.press("Q('#gSave')")
        b.wait("T(Q('#saveText')).startsWith('Not saved yet')", AT_ONCE)
        self.assertEqual(self.req("GET", "/api/cloud/gatekeeper", headers=ADMIN)[1]["privacy"]["extra_words"], ["Virtanen"])
        b.press("Q('#gSave')")
        a.wait("Q('#gWords').value === 'Rosewood\\nHalf a na'", SOON)
        # a price and a note that are written, not saved
        b.js("location.hash = '#models'")
        price = "A('input').find(i => i.getAttribute('aria-label') === 'Input price for gpt-6-luna')"
        b.type_text(price, "5")
        b.press("Q('#cmBody')")
        self.admin("/api/cloud/models/price", model="gpt-6-luna", price={"in": 9, "out": 9})
        self.admin("/api/cloud/models/enable", model="gpt-6.2-sol", enabled=False)
        b.wait("row('#cmBody', 'gpt-6.2-sol').classList.contains('off') && T(row('#cmBody', 'gpt-6-luna')).includes('Changed elsewhere meanwhile, there it is now: 9')", SOON)
        self.assertEqual(b.js(f"return {price}.value"), "5")
        b.press("btn(row('#cmBody', 'gpt-6-luna'), 'Save')")
        b.wait("T(Q('#cmMsg')).startsWith('Not saved yet')", AT_ONCE)
        b.press("btn(row('#cmBody', 'gpt-6-luna'), 'Save')")
        a.wait(f"{price}.value === '5'", SOON)
        # straight from the field to Save: the row has waited with the news, and it is said all the same
        b.type_text(price, "6")
        self.admin("/api/cloud/models/price", model="gpt-6-luna", price={"in": 8, "out": 9})
        a.wait(f"{price}.value === '8'", SOON)
        time.sleep(0.5)
        self.assertEqual(b.js("return [document.activeElement.value, T(row('#cmBody', 'gpt-6-luna')).includes('Changed elsewhere')]"), ["6", False])
        b.press("btn(row('#cmBody', 'gpt-6-luna'), 'Save')")
        b.wait("T(Q('#cmMsg')).startsWith('Not saved yet') && T(row('#cmBody', 'gpt-6-luna')).includes('there it is now: 8')", AT_ONCE)
        self.assertEqual(a.js(f"return {price}.value"), "8")
        b.js("location.hash = '#sharing'")
        b.type_text("row('#shNames', 'tower').querySelector('input')", "Cellar")
        self.admin("/api/share/names", id="tower", name="Attic")
        a.wait("T(row('#shNames', 'tower')).includes('Attic')", SOON)
        time.sleep(0.5)
        b.key("Enter", 13)
        b.wait("T(Q('#shNameMsg')).startsWith('Not saved yet')", AT_ONCE)
        self.assertEqual(b.js("return document.activeElement.value"), "Cellar")
        b.key("Enter", 13)
        a.wait("T(row('#shNames', 'tower').children[1]) === 'Cellar'", SOON)
        b.js(f"location.hash = '#trust'; card('{Q8}').open = true")
        b.type_text(f"card('{Q8}').querySelector('textarea')", "half a note")
        self.admin("/api/models/facts", model=Q4, good_for="short answers")
        self.admin("/api/models/facts", model=Q8, trust="limited")
        b.wait(f"T(card('{Q4}')).includes('short answers')", SOON)
        self.assertTrue(b.js(f"return document.activeElement === card('{Q8}').querySelector('textarea') && document.activeElement.value === 'half a note'"))

    # ---- the proxy says no
    def test_a_refused_change_goes_back_and_says_why(self):
        a, b = self.two()
        self.open(SETT, b)
        b.js(FETCH)
        for how, says in (("refuse = 'Not today.'", "Not today."), ("cut = true", "The proxy did not answer")):
            for w, where, do, message, before in (
                    (a, "", table.choose("sel('Requests at once for tower')", "4"), "#mMsg", "sel('Requests at once for tower').value === '0'"),
                    (a, "", table.press("btn(%s, 'Pause')" % TOWER), "#mMsg", "btn(%s, 'Pause') && !btn(%s, 'Pause').disabled" % (TOWER, TOWER)),
                    (a, "", table.press(f"row('#routes', '{Q4}').querySelector('[aria-label=Later]')"), "#rMsg", f"/studio.* > .*laptop/.test(chips('#routes', '{Q4}'))"),
                    (a, "", table.choose(f"sel('Cloud price for {Q8}')", "$first"), "#pMsg", f"sel('Cloud price for {Q8}').value === ''"),
                    (b, "overview", table.press("Q('#cloudOn')"), "#stMsg", "!Q('#cloudOn').checked"), (b, "sharing", table.press("Q('#shOn')"), "#shMsg", "!Q('#shOn').checked"),
                    (b, "models", table.press("A('input').find(i => i.getAttribute('aria-label') === 'Use gpt-6-luna')"), "#cmMsg", "A('input').find(i => i.getAttribute('aria-label') === 'Use gpt-6-luna').checked"),
                    (b, "trust", table.choose("sel('Trust level of tower')", "limited"), "#trMsg", "sel('Trust level of tower').value === 'trusted'")):
                if "Cloud price" in before:
                    do = table.choose(f"sel('Cloud price for {Q8}')", w.js(f"return [...sel('Cloud price for {Q8}').options][1].value"))
                w.js(f"{f'location.hash = {json.dumps(chr(35) + where)};' if where else ''} Q('{message}').textContent = ''; window.{how}")
                do(w)
                w.wait(f"T(Q('{message}')).includes('{says}')", AT_ONCE)
                w.wait(before, 1)
                w.js("window.cut = false")
        st = self.req("GET", "/api/state", headers=ADMIN)[1]
        self.assertTrue(all(m["enabled"] and not m["concurrency"] for m in st["machines"]))

    # ---- quietly
    WATCH = "window.seen = 0; window.ran = 0; new MutationObserver(l => l.forEach(m => { if (m.target.classList.contains('changed')) { seen++; ran += m.target.getAnimations({ subtree: true }).filter(x => x.animationName === 'changed').length; } })).observe(document.body, { subtree: true, attributes: true, attributeFilter: ['class'] })"

    def test_what_changed_shows_for_a_moment_but_not_without_movement(self):
        a, b = self.two()
        b.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
        for w in (a, b):
            w.reveal("Q('#mBody')")
            w.js(self.WATCH)
        self.admin("/api/machines/settings", id="tower", concurrency=3)
        for w in (a, b):
            w.wait("sel('Requests at once for tower').value === '3' && seen > 0", SOON)
        self.assertGreater(a.js("return ran"), 0)
        self.assertEqual(b.js("return ran"), 0)

    # ---- without asking more often
    def test_an_open_page_asks_no_more_than_before(self):
        a, b = self.two()
        self.open(SETT, b)
        b.js(FETCH)
        a.js("asked.length = 0; " + self.WATCH)
        time.sleep(16)
        n = {k: a.js(f"return asked.filter(x => x.startsWith('GET /api/{k}')).length") for k in ("queue", "state", "stats")}
        self.assertLessEqual(n["queue"], 9, n)                                                # 4.7.0: every 2, 5 and 15 seconds
        self.assertLessEqual(n["state"], 4, n)
        self.assertLessEqual(n["stats"], 2, n)
        self.assertGreaterEqual(min(n["queue"] - 5, n["state"] - 1, n["stats"] - 1), 0, n)      # and it does ask
        self.assertLessEqual(b.js("return asked.length"), 4, b.js("return asked"))              # 4.7.0: 2 every 20 seconds, 3 with sharing
        self.assertEqual(a.js("return seen"), 0)                                              # nothing changed: nothing is marked, whatever the times on the page do

    def test_signing_in_and_out_shows_in_the_other_windows(self):
        a, b = self.two()
        self.open(SETT, b)
        a.press("btn(Q('#authbar'), 'Sign out')")
        a.wait("Q('#authbar input')", AT_ONCE)
        b.wait("!Q('#signin').hidden && Q('#main').hidden", SOON)
        a.type_text("Q('#authbar input')", KEY)
        a.press("btn(Q('#authbar'), 'Sign in')")
        a.wait("btn(Q('#authbar'), 'Sign out')", AT_ONCE)
        b.wait("Q('#signin').hidden && !Q('#main').hidden", SOON)
        b.wait("btn(Q('#steps'), 'Sign out everywhere')", SOON)
        b.press("btn(Q('#steps'), 'Sign out everywhere')")                                 # asks first; ends the sign-in of other browsers too
        b.wait("!Q('#signin').hidden && Q('#main').hidden", AT_ONCE)
        a.wait("Q('#authbar input')", SOON)

    def test_the_proxy_is_started_again(self):
        a, b = self.two()
        self.open(SETT, b)
        self.proxy.terminate()
        self.proxy.wait(10)
        self.proxy = __import__("subprocess").Popen([sys.executable, self.program], env=self.env, stdout=-3, stderr=-3)
        self.wait_for(lambda: self.ok_get("/api/state"), msg="proxy up again")
        a.wait("!Q('#banner').classList.contains('show')", 10)
        for w in (a, b):                         # a new start: everybody signs in again
            w.js(f"await fetch('/api/login', {{ method: 'POST', body: JSON.stringify({{ key: '{KEY}' }}) }}); localStorage.setItem('live-auth', Math.random())")
        self.admin("/api/machines/enable", id="tower", enabled=False)
        a.wait("btn(%s, 'Resume')" % TOWER, 12)
        b.wait("T(row('#trPlaces', 'tower')).includes('paused')", 12)


if __name__ == "__main__":
    unittest.main()
