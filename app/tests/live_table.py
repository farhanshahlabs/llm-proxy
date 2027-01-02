"""Every control on every page, what it changes, and every place that shows it. test_live.py goes through this in a real browser: in the window
where it was changed, in a second window of the same page, and in the other pages, all without a reload.

One row: (name, page, what a person does, {place: what is true there afterwards}, {(other window, place): ...}). The places of the first list
are looked at in both windows of that page. Conditions are JavaScript; Q, A, T, row and btn are in HELPERS."""
from test_proxy import Q4, Q8

HELPERS = """
window.Q = s => document.querySelector(s); window.A = s => [...document.querySelectorAll(s)];
// On a tab that isn't open innerText runs all cells together, so there it is put together with spaces, as one sees it once it is open.
window.words = e => { const w = document.createTreeWalker(e, NodeFilter.SHOW_TEXT), all = []; while (w.nextNode()) all.push(w.currentNode.data); return all.join(' '); };
window.T = e => e ? (e.closest('[data-tab][hidden]') ? words(e) : e.innerText || e.textContent).replace(/\\s+/g, ' ').trim() : '';
window.row = (box, text) => A(box + ' tr').find(r => T(r).includes(text));
window.btn = (r, text) => r && [...r.querySelectorAll('button')].find(b => T(b) === text || b.getAttribute('aria-label') === text);
window.card = text => A('#trModels details').find(d => d.dataset.id === text);
window.sel = label => A('select').find(s => s.getAttribute('aria-label') === label);
window.step = text => A('#steps li').find(l => T(l).includes(text));
window.lanes = () => A('#scLanes .mname').map(T).join(' ');
window.chips = (box, text) => { const r = row(box, text); return r ? [...r.querySelectorAll('.chip')].map(c => T(c.querySelector('.state') || c)).join(' > ') : ''; };
"""
DASH, SETT, CHAT = "dashboard", "settings", "chat"
HERE = "here"            # only in the window where it was changed: its message, its emptied form

S8, S4 = Q8.split("/")[1], Q4.split("/")[1]
MACHINE = "row('#mBody', '%s')"


def press(what):
    return lambda w: w.press(what)


def choose(what, value):
    return lambda w: w.choose(what, value)


def answer(what, *answers):
    def do(w):
        w.answers[:] = list(answers)
        w.press(what)
    return do


def fill(button, **fields):
    """Fill in a form and press its button. Names of fields are ids; a list is chosen from, a box is ticked."""
    def do(w):
        for i, v in fields.items():
            e = f"Q('#{i}')"
            if w.js(f"return {e}.tagName") == "SELECT":
                w.choose(e, v)
            elif isinstance(v, bool):
                if w.js(f"return {e}.checked") != v:
                    w.press(e)
            else:
                w.type_text(e, v)
        w.press(button)
    return do


def several(*steps):
    def do(w):
        for s in steps:
            s(w)
    return do


def open_details(css):
    return lambda w: w.js(f"A('{css}').forEach(d => {{ d.open = true; }})")


DASHBOARD = [
    ("Machine: Pause", DASH, press("btn(%s, 'Pause')" % MACHINE % "tower"),
     {"its button": "btn(%s, 'Resume')" % MACHINE % "tower", "under Paused": "T(Q('#mBody')).includes('Paused (1)')", "top of the page": "!lanes().includes('tower')", "count in the menu": "T(Q('#awayCount')) === '1 paused'",
      "machine order": f"chips('#routes', '{S4}').includes('tower (paused)')", "category form": "T(Q('#cSwitch')).includes('tower (paused)')", "events": "T(Q('#events li')).includes('paused machine tower')"},
     {(SETT, "trust list"): "T(row('#trPlaces', 'tower')).includes('paused')", (SETT, "names for sharing"): "T(row('#shNames', 'tower')).includes('paused')"}),
    ("Machine: Resume", DASH, press("btn(%s, 'Resume')" % MACHINE % "tower"),
     {"its button": "btn(%s, 'Pause')" % MACHINE % "tower", "top of the page": "lanes().includes('tower')", "count in the menu": "Q('#awayCount').hidden"},
     {(SETT, "trust list"): "!T(row('#trPlaces', 'tower')).includes('paused')"}),
    ("Machine: requests at once", DASH, choose("sel('Requests at once for tower')", "4"),
     {"the list": "sel('Requests at once for tower').value === '4'", "free places at the top": "A('.lane').find(l => T(l).includes('tower')).querySelectorAll('.free').length === 4"}, {}),
    ("Machine: key set", DASH, several(press("btn(%s, 'Machine key')" % MACHINE % "tower"), lambda w: w.type_text("%s.querySelector('.mkey input')" % MACHINE % "tower", "made-up-key"), press("btn(%s, 'Save key')" % MACHINE % "tower")),
     {"label": "T(%s).includes('key set')" % MACHINE % "tower"}, {(HERE, "the form closes"): "!Q('#mBody .mkey')"}),
    ("Machine: key removed", DASH, several(press("btn(%s, 'Machine key')" % MACHINE % "tower"), press("%s.querySelector('.mkey input[type=checkbox]')" % MACHINE % "tower"), press("btn(%s, 'Save key')" % MACHINE % "tower")),
     {"label": "!T(%s).includes('key set')" % MACHINE % "tower"}, {}),
    ("Machine: Add", DASH, fill("Q('#mAdd')", mName="spare", mUrl="http://127.0.0.1:9"),
     {"the list": MACHINE % "spare", "top of the page": "lanes().includes('spare')", "category form": "T(Q('#cSwitch')).includes('spare')"},
     {(HERE, "the form is empty"): "!Q('#mName').value", (SETT, "trust list"): "row('#trPlaces', 'spare')", (SETT, "names for sharing"): "row('#shNames', 'spare')"}),
    ("Machine: Remove", DASH, press("btn(%s, 'Remove')" % MACHINE % "spare"),
     {"the list": "!%s" % MACHINE % "spare", "top of the page": "!lanes().includes('spare')"}, {(SETT, "trust list"): "!row('#trPlaces', 'spare')"}),
    ("Model: machine order, later", DASH, press(f"row('#routes', '{S4}').querySelector('.chip button[aria-label=Later]')"),
     {"the order": f"/laptop.* > .*studio.* > .*tower/.test(chips('#routes', '{S4}'))", "events": f"T(Q('#events li')).includes('machine order for {Q4}')"}, {(CHAT, "the model's machines"): "true"}),
    ("Model: machine order, earlier", DASH, press(f"row('#routes', '{S4}').querySelectorAll('.chip')[1].querySelector('button[aria-label=Earlier]')"),
     {"the order": f"/studio.* > .*laptop.* > .*tower/.test(chips('#routes', '{S4}'))"}, {}),
    ("Model: Disable", DASH, press(f"btn(row('#routes', '{S4}'), 'Disable')"),
     {"its button": f"btn(row('#routes', '{S4}'), 'Enable')", "the row is grey": f"row('#routes', '{S4}').classList.contains('off')", "models to choose for a category": f"![...Q('#cModels select').options].some(o => o.value === '{Q4}')"},
     {(CHAT, "list of models"): f"![...Q('#model').options].some(o => o.value === '{Q4}')", (SETT, "models and trust"): f"T(card('{Q4}')).includes('switched off')"}),
    ("Model: Enable", DASH, press(f"btn(row('#routes', '{S4}'), 'Enable')"),
     {"its button": f"btn(row('#routes', '{S4}'), 'Disable')", "models to choose for a category": f"[...Q('#cModels select').options].some(o => o.value === '{Q4}')"},
     {(CHAT, "list of models"): f"[...Q('#model').options].some(o => o.value === '{Q4}')"}),
    ("Category: add", DASH, several(lambda w: w.choose("Q('#cModels select')", Q8), fill("Q('#cSave')", cName="nightly", cPrio="normal", cDesc="for the night")),
     {"the list": "T(row('#cats', 'nightly')).includes('normal')", "label at the model": f"T(row('#routes', '{S8}')).includes('nightly')"},
     {(HERE, "the form is empty"): "!Q('#cName').value", (CHAT, "list of models"): "[...Q('#model').options].some(o => o.value === 'nightly' && o.textContent.includes('normal'))", (SETT, "lowest level for a category"): "row('#trCats', 'nightly')"}),
    ("Category: raise its priority", DASH, several(press("btn(row('#cats', 'nightly'), 'Edit')"), fill("Q('#cSave')", cPrio="interactive")),
     {"the list": "T(row('#cats', 'nightly')).includes('interactive')", "its place in the list": "T(Q('#cats tr:first-child')).includes('interactive')", "events": "T(Q('#events li')).includes('category nightly')"},
     {(CHAT, "list of models"): "[...Q('#model').options].some(o => o.value === 'nightly' && o.textContent.includes('interactive'))"}),
    ("Category: lower its priority", DASH, several(press("btn(row('#cats', 'nightly'), 'Edit')"), fill("Q('#cSave')", cPrio="background")),
     {"the list": "T(row('#cats', 'nightly')).includes('background')"}, {(CHAT, "list of models"): "[...Q('#model').options].some(o => o.value === 'nightly' && o.textContent.includes('background'))"}),
    ("Category: Delete", DASH, press("btn(row('#cats', 'nightly'), 'Delete')"),
     {"the list": "!row('#cats', 'nightly')"}, {(CHAT, "list of models"): "![...Q('#model').options].some(o => o.value === 'nightly')", (SETT, "lowest level for a category"): "!row('#trCats', 'nightly')"}),
    ("Default models: order", DASH, several(press("Q('#chain li:nth-child(2) button[aria-label=\"Move up\"]')"), press("Q('#chainSave')")),
     {"the list": f"Q('#chain select').value === '{Q4}'", "where requests go now": f"T(Q('#effective')).includes('{S4}')", "label at the model": f"T(row('#routes', '{S4}')).includes('default #1')"},
     {(CHAT, "Default"): f"T(Q('#model').options[0]).includes('{S4}')"}),
    ("Default models: back", DASH, several(press("Q('#chain li:nth-child(2) button[aria-label=\"Move up\"]')"), press("Q('#chainSave')")),
     {"the list": f"Q('#chain select').value === '{Q8}'", "where requests go now": f"T(Q('#effective')).includes('{S8}')"}, {}),
    ("Client tag: save a priority", DASH, fill("Q('#tSave')", tName="kitchen", tPrio="normal", tMax="2"),
     {"the list": "T(row('#tags', 'kitchen')).includes('normal')", "names under Control": "Q('#ovTags option[value=kitchen]')"}, {(HERE, "the form is empty"): "!Q('#tName').value"}),
    ("Client tag: raise its priority", DASH, several(press("btn(row('#tags', 'kitchen'), 'Edit')"), fill("Q('#tSave')", tPrio="high")),
     {"the list": "T(row('#tags', 'kitchen')).includes('high')"}, {}),
    ("Client tag: Remove", DASH, press("btn(row('#tags', 'kitchen'), 'Remove')"), {"the list": "!row('#tags', 'kitchen') || !btn(row('#tags', 'kitchen'), 'Remove')"}, {}),
    ("API key: Create", DASH, fill("Q('#kCreate')", kName="tablet", kWeight="2"),
     {"the list": "T(row('#keysApproved', 'tablet')).includes('2×')", "names under Control": "Q('#ovTags option[value=tablet]')"},
     {(HERE, "the new key"): "T(Q('#newKey')).includes('llm_')", (SETT, "clients allowed the cloud"): "row('#clBody', 'tablet')", (SETT, "lowest level for a key"): "row('#trKeys', 'tablet')"}),
    ("API key: Edit the weight", DASH, answer("btn(row('#keysApproved', 'tablet'), 'Edit')", "tablet", "3"), {"the list": "T(row('#keysApproved', 'tablet')).includes('3×')"}, {}),
    ("API key: Revoke", DASH, press("btn(row('#keysApproved', 'tablet'), 'Revoke')"),
     {"the list": "!row('#keysApproved', 'tablet')"}, {(SETT, "clients allowed the cloud"): "!row('#clBody', 'tablet')", (SETT, "lowest level for a key"): "!row('#trKeys', 'tablet')"}),
    ("Waiting key: Approve", DASH, answer("btn(row('#keysPending', 'new-app'), 'Approve')", "new-app"),
     {"no longer waiting": "!row('#keysPending', 'new-app')", "approved": "row('#keysApproved', 'new-app')"}, {(SETT, "clients allowed the cloud"): "row('#clBody', 'new-app')"}),
    ("Waiting key: Dismiss", DASH, press("btn(row('#keysPending', 'other-app'), 'Dismiss')"), {"the list": "!row('#keysPending', 'other-app')"}, {}),
    ("Control: Start a boost", DASH, fill("Q('#ovSave')", ovTag="code-agent", ovMode="boost", ovMin="20"),
     {"the list": "T(row('#ovBody', 'code-agent')).includes('boost')", "live queue": "T(row('#queue', 'code-agent')).includes('boost')"}, {}),
    ("Control: End", DASH, press("btn(row('#ovBody', 'code-agent'), 'End')"), {"the list": "!row('#ovBody', 'code-agent')", "live queue": "!T(row('#queue', 'code-agent')).includes('boost')"}, {}),
    ("Live queue: Next", DASH, press("btn(row('#queue', 'home-assistant'), 'Next')"),
     {"its button": "btn(row('#queue', 'home-assistant'), 'Undo next')", "the note": "T(Q('#qNext')).includes('home-assistant')", "top of the page": "T(Q('#scLine button')).includes('next')"}, {}),
    ("Live queue: Undo next", DASH, press("btn(row('#queue', 'home-assistant'), 'Undo next')"), {"its button": "btn(row('#queue', 'home-assistant'), 'Next')", "the note": "Q('#qNext').hidden"}, {}),
    ("Live queue: Cancel", DASH, press("btn(row('#queue', 'to-cancel'), 'Cancel')"), {"the list": "!row('#queue', 'to-cancel')", "top of the page": "!T(Q('#scLine')).includes('to-cancel')"}, {}),
    ("Cost: price of a model", DASH, choose(f"sel('Cloud price for {Q8}')", "$first"),
     {"the list": f"sel('Cloud price for {Q8}').value === window.first", "its cost": f"T(row('#pricing', '{S8}')).includes('$')", "total": "T(Q('#costHero')).startsWith('<$') || T(Q('#costHero')).startsWith('$0.')", "not priced": f"!T(Q('#costSub')).includes('{S8}')"}, {}),
    ("Price list: Add", DASH, several(open_details("[data-tab=cost] details"), fill("Q('#plAdd')", plName="made-up-1", plIn="1", plOut="2")),
     {"the list": "row('#priceList', 'made-up-1')", "choice at each model": f"[...sel('Cloud price for {Q8}').options].some(o => o.value === 'made-up-1')"}, {(HERE, "the form is empty"): "!Q('#plName').value"}),
    ("Price list: Compare", DASH, press("row('#priceList', 'made-up-1').querySelector('input')"), {"the box": "row('#priceList', 'made-up-1').querySelector('input').checked", "comparison": "T(Q('#compare')).includes('made-up-1')"}, {}),
    ("Price list: change a price", DASH, several(press("btn(row('#priceList', 'made-up-1'), 'Edit')"), fill("Q('#plAdd')", plIn="5")), {"the list": "T(row('#priceList', 'made-up-1')).includes('$5')"}, {}),
    ("Price list: Remove", DASH, press("btn(row('#priceList', 'made-up-1'), 'Remove')"), {"the list": "!row('#priceList', 'made-up-1')", "comparison": "!T(Q('#compare')).includes('made-up-1')"}, {}),
    ("Alerts: Save", DASH, fill("Q('#aSave')", aBack="7", aOff=False), {"the form": "Q('#aBack').value === '7' && !Q('#aOff').checked"}, {}),
]

CLIENT = [
    ("Client: First in line for 30 min", DASH, press("btn(Q('#shBody'), 'First in line for 30 min')"),
     {}, {(HERE, "the client's page"): "T(Q('#shBody')).includes('boost for another') && btn(Q('#shBody'), 'End it now')", (HERE, "Control behind it"): "T(row('#ovBody', 'code-agent')).includes('boost')",
          (DASH, "Control"): "T(row('#ovBody', 'code-agent')).includes('boost')", (DASH, "live queue"): "T(row('#queue', 'code-agent')).includes('boost')"}),
    ("Client: End it now", DASH, press("btn(Q('#shBody'), 'End it now')"),
     {}, {(HERE, "the client's page"): "btn(Q('#shBody'), 'Pause for 30 min')", (DASH, "Control"): "!row('#ovBody', 'code-agent')"}),
    ("Client: Pause for 30 min", DASH, press("btn(Q('#shBody'), 'Pause for 30 min')"), {}, {(HERE, "the client's page"): "T(Q('#shBody')).includes('pause for another')", (DASH, "Control"): "T(row('#ovBody', 'code-agent')).includes('pause')"}),
    ("Client: End the pause", DASH, press("btn(Q('#shBody'), 'End it now')"), {}, {(HERE, "the client's page"): "btn(Q('#shBody'), 'Pause for 30 min')"}),
]
CLIENT_WAITING = [
    ("Client: Next", DASH, press("btn(Q('#shBody .job'), 'Next')"), {}, {(HERE, "the client's page"): "btn(Q('#shBody .job'), 'Undo next')", (DASH, "live queue"): "btn(row('#queue', 'home-assistant'), 'Undo next')"}),
    ("Client: Undo next", DASH, press("btn(Q('#shBody .job'), 'Undo next')"), {}, {(HERE, "the client's page"): "btn(Q('#shBody .job'), 'Next')", (DASH, "live queue"): "btn(row('#queue', 'home-assistant'), 'Next')"}),
    ("Client: Cancel", DASH, press("btn(Q('#shBody .job'), 'Cancel')"), {}, {(HERE, "the client's page"): "!Q('#shBody .job')", (DASH, "live queue"): "!row('#queue', 'home-assistant')"}),
]

ACC = "row('#accBody', '%s')"
SETTINGS = [
    ("Cloud account: Add", "accounts", fill("Q('#aAdd')", aProv="openai", aLabel="made up A", aKey="sk-made-up-0001"),
     {"the list": ACC % "made up A", "setup steps": "T(step('Cloud account')).includes('2 added')", "account order of a model": "chips('#cmBody', 'gpt-6-luna').includes('made up A')", "trust list": "row('#trPlaces', 'made up A')"}, {(HERE, "the form is empty"): "!Q('#aKey').value"}),
    ("Cloud account: a second one", "accounts", fill("Q('#aAdd')", aProv="openai", aLabel="made up B", aKey="sk-made-up-0002"), {"the list": ACC % "made up B", "account order of a model": "/made up A > .*made up B/.test(chips('#cmBody', 'gpt-6-luna'))"}, {}),
    ("Cloud account: off", "accounts", press("%s.querySelector('input')" % ACC % "made up A"),
     {"the switch": "!%s.querySelector('input').checked" % ACC % "made up A", "its state": "T(%s).includes('switched off')" % ACC % "made up A", "dot in the account order": "Q('#cmBody') && A('#cmBody .chip').filter(c => T(c).includes('made up A')).every(c => !c.querySelector('.dot.on'))"}, {}),
    ("Cloud account: on", "accounts", press("%s.querySelector('input')" % ACC % "made up A"), {"the switch": "%s.querySelector('input').checked" % ACC % "made up A", "its state": "T(%s).includes('healthy')" % ACC % "made up A"}, {}),
    ("Cloud account: Replace key", "accounts", several(press("btn(%s, 'Replace key')" % ACC % "made up A"), lambda w: w.type_text("%s.querySelector('.inl input')" % ACC % "made up A", "sk-made-up-long-key-9999"), press("btn(%s, 'Save key')" % ACC % "made up A")),
     {"its last characters": "T(%s).includes('9999')" % ACC % "made up A"}, {(HERE, "the form closes"): "!Q('#accBody .inl')"}),
    ("Cloud account: Test", "accounts", press("btn(%s, 'Test')" % ACC % "local stand-in"), {"its state": "T(%s).includes('disabled by the provider')" % ACC % "local stand-in"}, {}),
    ("Cloud account: Reset", "accounts", press("btn(%s, 'Reset')" % ACC % "local stand-in"), {"its state": "T(%s).includes('healthy')" % ACC % "local stand-in"}, {}),
    ("Budget: Add limit", "accounts", fill("Q('#bAdd')", bLimit="25"), {"the list": "T(Q('#bBody')).includes('$25.00 per month')", "setup steps": "T(step('Spending limit')).includes('1 set')"}, {(HERE, "the form is empty"): "!Q('#bLimit').value"}),
    ("Budget: Delete", "accounts", press("btn(Q('#bBody'), 'Delete')"), {"the list": "T(Q('#bBody')).includes('No limits')", "setup steps": "!T(step('Spending limit')).includes('1 set')"}, {}),
    ("Cloud model: price", "models", several(lambda w: w.type_text("A('input').find(i => i.getAttribute('aria-label') === 'Input price for gpt-6-luna')", "77"), press("btn(row('#cmBody', 'gpt-6-luna'), 'Save')")),
     {"the field": "A('input').find(i => i.getAttribute('aria-label') === 'Input price for gpt-6-luna').value === '77'", "models and trust": "T(card('gpt-6-luna')).includes('$77')"}, {(HERE, "Save is off again"): "btn(row('#cmBody', 'gpt-6-luna'), 'Save').disabled"}),
    ("Cloud model: account order", "models", press("[...row('#cmBody', 'gpt-6-luna').querySelectorAll('.chip')].find(c => T(c).includes('made up A')).querySelector('button[aria-label=Later]')"), {"the order": "/made up B > .*made up A/.test(chips('#cmBody', 'gpt-6-luna'))"}, {}),
    ("Cloud model: off", "models", press("A('input').find(i => i.getAttribute('aria-label') === 'Use gpt-6-luna')"),
     {"the row is grey": "row('#cmBody', 'gpt-6-luna').classList.contains('off')", "models and trust": "T(card('gpt-6-luna')).includes('switched off')"}, {}),
    ("Cloud category: add", "models", several(lambda w: w.choose("Q('#ccModels select')", "gpt-6.2-sol"), fill("Q('#ccSave')", ccName="cloud-best", ccDesc="the best")),
     {"the list": "row('#ccatBody', 'cloud-best')", "lowest level for a category": "row('#trCats', 'cloud-best')"}, {(HERE, "the form is empty"): "!Q('#ccName').value"}),
    ("Cloud category: edit", "models", several(press("btn(row('#ccatBody', 'cloud-best'), 'Edit')"), fill("Q('#ccSave')", ccDesc="for hard questions")), {"the list": "T(row('#ccatBody', 'cloud-best')).includes('for hard questions')"}, {}),
    ("Trust: lowest level for a cloud category", "trust", choose("sel('Lowest trust level for cloud-best')", "limited"), {"the list": "sel('Lowest trust level for cloud-best').value === 'limited'"}, {}),
    ("Cloud category: Delete", "models", press("btn(row('#ccatBody', 'cloud-best'), 'Delete')"), {"the list": "!row('#ccatBody', 'cloud-best')", "lowest level for a category": "!row('#trCats', 'cloud-best')"}, {}),
    ("Trust: a machine", "trust", choose("sel('Trust level of tower')", "limited"), {"the list": "sel('Trust level of tower').value === 'limited'"}, {(DASH, "label at the machine"): "T(%s).includes('limited trust')" % MACHINE % "tower"}),
    ("Trust: an account", "trust", choose("sel('Trust level of made up A')", "limited"), {"the list": "sel('Trust level of made up A').value === 'limited'"}, {}),
    ("Trust: lowest level for a key", "trust", choose("sel('Lowest trust level for phone')", "trusted"), {"the list": "sel('Lowest trust level for phone').value === 'trusted'"}, {(DASH, "label at the key"): "T(row('#keysApproved', 'phone')).includes('only trusted')"}),
    ("Trust: lowest level for a category", "trust", choose("sel('Lowest trust level for chat')", "limited"), {"the list": "sel('Lowest trust level for chat').value === 'limited'"}, {(DASH, "label at the category"): "T(row('#cats', 'chat')).includes('limited trust or better')"}),
    ("Model: what it is good for", "trust", several(lambda w: w.js(f"card('{Q8}').open = true"), lambda w: w.type_text(f"card('{Q8}').querySelector('input')", "code and long texts"), press(f"btn(card('{Q8}'), 'Save')")),
     {"its line": f"T(card('{Q8}').querySelector('summary')).includes('code and long texts')"}, {}),
    ("Cloud account: Remove", "accounts", press("btn(%s, 'Remove')" % ACC % "made up B"),
     {"the list": "!%s" % ACC % "made up B", "setup steps": "T(step('Cloud account')).includes('2 added')", "account order of a model": "!chips('#cmBody', 'gpt-6-luna').includes('made up B')", "trust list": "!row('#trPlaces', 'made up B')"}, {}),
    ("Privacy: words to hide", "privacy", several(lambda w: w.type_text("Q('#gWords')", "Rosewood"), press("Q('#gSave')")), {"the field": "Q('#gWords').value === 'Rosewood'", "setup steps": "T(step('Words to always hide')).includes('1 words added') || T(step('Words to always hide')).includes('1 word added')"}, {(HERE, "the bar goes away"): "Q('#savebar').hidden"}),
    ("Privacy: a kind off", "privacy", several(press("Q('#gKinds input[value=phone]')"), press("Q('#gSave')")), {"the box": "!Q('#gKinds input[value=phone]').checked", "the warning": "T(Q('#gOff')).includes('Phone numbers')"}, {}),
    ("Privacy: checking model", "privacy", several(open_details("[data-tab=privacy] details"), lambda w: w.type_text("Q('#gModel')", "chat"), press("Q('#gSave')")), {"the field": "Q('#gModel').value === 'chat'", "setup steps": "T(step('Local model that checks')).includes('chat')"}, {}),
    ("Privacy: second look", "privacy", several(open_details("[data-tab=privacy] details"), lambda w: w.type_text("Q('#gSecond')", "best"), press("Q('#gSave')")), {"the field": "Q('#gSecond').value === 'best'"}, {(HERE, "the bar goes away"): "Q('#savebar').hidden"}),
    ("Client: cloud allowed", "activity", press("row('#clBody', 'phone').querySelector('input')"), {"the switch": "row('#clBody', 'phone').querySelector('input').checked", "setup steps": "T(step('Clients allowed')).includes('1 allowed')"}, {(DASH, "label at the key"): "T(row('#keysApproved', 'phone')).includes('cloud')"}),
    ("Cloud models: on", "overview", press("Q('#cloudOn')"), {"the switch": "Q('#cloudOn').checked", "its text": "T(Q('#cloudOnText')) === 'Cloud models on'", "ready": "T(Q('#readyText')).startsWith('Ready')"}, {}),
    ("Trial mode: on", "overview", press("Q('#tlOn')"), {"the switch": "Q('#tlOn').checked", "ready": "T(Q('#readyText')).startsWith('Trial mode')", "cloud models": "!Q('#cloudOn').checked", "its records": "T(Q('#tlState')).startsWith('Trial mode is on')"}, {}),
    ("Trial mode: local requests too", "activity", press("Q('#tlLocal')"), {"the switch": "Q('#tlLocal').checked"}, {}),
    ("Trial mode: off, cloud models on again", "overview", press("Q('#cloudOn')"), {"trial mode": "!Q('#tlOn').checked", "cloud models": "Q('#cloudOn').checked", "its records": "T(Q('#tlState')).startsWith('Trial mode is off')"}, {}),
    ("Cloud models: off", "overview", press("Q('#cloudOn')"), {"the switch": "!Q('#cloudOn').checked", "its text": "T(Q('#cloudOnText')) === 'Cloud models off'"}, {}),
    ("Sharing: on", "sharing", press("Q('#shOn')"), {"the switch": "Q('#shOn').checked", "its text": "T(Q('#shOnText')) === 'Sharing on'"}, {}),
    ("Sharing: Prometheus", "sharing", press("Q('#shProm')"), {"the switch": "Q('#shProm').checked"}, {}),
    ("Sharing: create a key", "sharing", fill("Q('#shKeyAdd')", shKeyName="Grafana"), {"the list": "row('#shKeys', 'Grafana')"}, {(HERE, "the new key"): "T(Q('#shNewKey')).includes('Copy it now')", (HERE, "the form is empty"): "!Q('#shKeyName').value"}),
    ("Sharing: delete a key", "sharing", press("btn(row('#shKeys', 'Grafana'), 'Delete')"), {"the list": "!row('#shKeys', 'Grafana')"}, {}),
    ("Sharing: name of a machine", "sharing", several(lambda w: w.type_text("row('#shNames', 'tower').querySelector('input')", "Cellar"), press("btn(row('#shNames', 'tower'), 'Save')")),
     {"others see": "T(row('#shNames', 'tower').children[1]) === 'Cellar'", "the field": "row('#shNames', 'tower').querySelector('input').value === 'Cellar'"}, {}),
    ("Sharing: MQTT broker", "sharing", fill("Q('#mqGo')", mqHost="127.0.0.1", mqPort="9"), {"the form": "Q('#mqHost').value === '127.0.0.1' && Q('#mqPort').value === '9'", "its button": "T(Q('#mqGo')) === 'Save' && !Q('#mqOff').hidden", "its state": "T(Q('#mqState')).startsWith('Not connected')"}, {}),
    ("Sharing: MQTT off", "sharing", press("Q('#mqOff')"), {"its button": "T(Q('#mqGo')) === 'Connect' && Q('#mqOff').hidden", "its state": "T(Q('#mqState')).startsWith('Not used')"}, {}),
    ("Theme", "overview", press("Q('#themeBtn')"), {"the page": "document.documentElement.dataset.theme === 'light'", "its button": "T(Q('#themeBtn')) === 'Theme: light'"}, {(DASH, "the page"): "document.documentElement.dataset.theme === 'light'", (CHAT, "the page"): "document.documentElement.dataset.theme === 'light'"}),
]
