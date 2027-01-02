/* How the pages show changes without a reload. One set of rules for dashboard, settings and chat:

   ask()      one request; it never throws, and brings the mark of what the proxy knew (X-Rev).
   source()   one thing the page shows. An answer to a question asked before a change, or before a newer answer, is dropped.
   change()   everything that changes a setting goes through here, one after the other: a second quick press works with what the first one
              did. Afterwards the page shows what the proxy says, never a guess, also when it refused.
   list()     draws rows. Only rows that differ are replaced; what somebody has typed, the cursor, what is unfolded and the place of the page stay.
              A row in which somebody writes, or whose list is open, waits until they are done.
   form()     a form with a Save button. It follows changes made elsewhere until somebody starts to fill it in. From then on it is left alone,
              says that the setting was changed, and asks once more before it replaces that. */
window.Live = (function () {
  'use strict';
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

  // ---------------------------------------------------------------- requests, in their order
  async function ask(url, body, method, more) {
    const o = more || {}, plain = body === undefined && !method, headers = plain ? {} : { 'Content-Type': 'application/json' }; if (o.seen) headers['X-Seen'] = o.seen;
    let r, d = null;
    try { r = await fetch(url, plain ? { signal: o.signal } : { method: method || 'POST', headers, body: JSON.stringify(body || {}), signal: o.signal }); }
    catch (e) { return { ok: false, status: 0, data: { error: 'The proxy did not answer.' }, rev: null, stopped: e.name === 'AbortError' }; }
    try { d = await r.json(); } catch (e) { }
    return { ok: r.ok && d !== null && d.ok !== false, status: r.status, data: d, rev: r.headers.get('X-Rev') };
  }
  const reason = (r, otherwise) => { const e = r.data && (r.data.error || r.data.message); return (e && (e.message || e)) || (otherwise || 'Could not save') + (r.status ? ` (HTTP ${r.status}).` : '.'); };

  let clock = 0, wall = 0, running = 0, waiting = 0, line = Promise.resolve();
  function source(get, take) {
    let shown = 0;
    return async function () {
      const at = ++clock, r = await get();
      if (at < shown || at < wall || running) return Object.assign(r, { late: true });
      shown = at; take(r); return r;
    };
  }
  // run() is called when its turn comes, so it must look up then what it changes. refresh(r) loads what the page shows. With again, a change that
  // means the same whatever stands there now (one place earlier, tick this too) is thought out once more if somebody else was quicker; a function
  // says whether that is so. With apart (it takes seconds: a machine is asked whether it answers) nothing else waits for it.
  function change(run, refresh, o) {
    const again = o && o.again;
    if (o && o.apart) return run().then(async r => { wall = ++clock; await refresh(r); soon(); return r; });
    waiting++;
    const turn = async () => { running++; wall = ++clock; try { return await run() || { ok: true, status: 0, data: {} }; } catch (e) { return { ok: false, status: 0, data: { error: String(e.message || e) } }; } finally { running--; wall = ++clock; } };
    const p = line.then(async () => {
      waiting--; let r = await turn(); await refresh(r);
      if (again && !waiting && r.status === 409 && r.data && r.data.changed_elsewhere && (again === true || again())) { r = await turn(); await refresh(r); }
      return r;
    });
    line = p.catch(() => { }).then(soon); return p;
  }
  const idle = () => line;

  // ---------------------------------------------------------------- is somebody in the middle of something?
  const TEXT = e => !!e && (e.tagName === 'TEXTAREA' || e.tagName === 'INPUT' && !/^(checkbox|radio|button|submit|file|range|color)$/.test(e.type));
  const KNOWS_OPEN = window.CSS && CSS.supports && CSS.supports('selector(select:open)');
  let held = false, unfolded = null, composing = false;
  const isOpen = e => !!e && e.tagName === 'SELECT' && (KNOWS_OPEN ? e.matches(':open') : unfolded === e);
  const on = (names, f) => names.split(' ').forEach(n => addEventListener(n, f, true));
  on('pointerdown', e => { held = Date.now(); const s = e.target.closest && e.target.closest('select'); unfolded = s && s !== unfolded ? s : null; });
  const letGo = () => setTimeout(() => { held = false; soon(); }, 0);
  on('pointerup pointercancel', letGo); on('blur', e => { if (e.target === window) letGo(); });
  on('pointermove', e => { if (!e.buttons) { if (held && Date.now() - held > 500) letGo(); if (unfolded) { unfolded = null; soon(); } } });          // an open list swallows the pointerup; a browser makes moves of its own, also during a press
  on('change', () => { unfolded = null; letGo(); }); on('focusout', () => { unfolded = null; soon(); });
  on('keydown', e => { const s = e.target; if (s.tagName === 'SELECT') unfolded = /^(Enter|Escape|Tab)$/.test(e.key) ? null : / |ArrowDown|ArrowUp/.test(e.key) ? s : unfolded; });
  on('keyup', () => soon());
  on('compositionstart', () => { composing = true; }); on('compositionend', () => { composing = false; soon(); });
  const hold = () => held || composing || running > 0 || waiting > 0;

  // ---------------------------------------------------------------- the page stays where it is, whatever grows or shrinks above
  // What stands at the top of the window stays there; while somebody writes, their field does. The browsers' own way is switched off in style.css: Safari
  // has none, and the others give up when a row is replaced.
  let depth = 0;
  function still(draw) {
    if (depth || !window.scrollY) { depth++; try { draw(); } finally { depth--; } return; }
    const act = document.activeElement, top = e => e.getBoundingClientRect().top, seen = e => { const r = e.getBoundingClientRect(); return r.height && r.bottom > 0 && r.top < innerHeight; };
    const marks = [...document.querySelectorAll('main > *, .card, .card h2, .card tr, .card .addform, .part')].filter(e => { const y = top(e); return y >= 0 && y < innerHeight && seen(e); }).slice(0, 12);
    if (TEXT(act) && seen(act)) marks.unshift(act);
    const at = marks.map(e => [e, top(e)]); depth++; try { draw(); } finally { depth--; }
    const kept = at.find(([e]) => e.isConnected && e.getBoundingClientRect().height), by = kept ? top(kept[0]) - kept[1] : 0; if (Math.abs(by) >= 1) window.scrollBy({ top: by, behavior: 'instant' });
  }

  // ---------------------------------------------------------------- what had to wait is drawn as soon as they are done
  const late = new Map(); let timer = null;                                                     // what to draw -> may it be drawn now?
  function soon() { if (late.size && !timer) timer = setTimeout(() => { timer = null; if (hold()) return; const all = [...late].filter(([, free]) => free()).map(([f]) => f); all.forEach(f => late.delete(f)); if (all.length) still(() => all.forEach(f => f())); }, 0); }
  // Draws now, or as soon as it disturbs nobody. The same function given twice is drawn once, with what is known then.
  function when(free, draw) { if (hold() || !free()) { late.set(draw, free); return false; } late.delete(draw); still(draw); return true; }

  // ---------------------------------------------------------------- lists
  const always = () => true;
  const fieldsOf = n => [...n.querySelectorAll('input,select,textarea,button')];
  const valueOf = e => e.tagName === 'BUTTON' ? e.disabled : e.type === 'checkbox' || e.type === 'radio' ? e.checked : e.value;
  const isDraft = e => e.tagName !== 'BUTTON' && (TEXT(e) || !!e.closest('[data-form]'));     // counts only after a press on Save; everything else at once
  const dirtyIn = n => n._saved ? [] : fieldsOf(n).filter(e => isDraft(e) && '_was' in e && valueOf(e) !== e._was);
  function remember(n) { fieldsOf(n).forEach(e => { e._was = valueOf(e); }); n._looks = n.outerHTML + JSON.stringify(fieldsOf(n).map(e => e._was)); }
  const nameOf = e => e.dataset.keep || e.getAttribute('aria-label') || e.tagName + ' ' + (e.tagName === 'SELECT' ? '' : e.textContent);
  const CAN = 'input,select,textarea,button,a[href],summary';
  function counterpart(e, from, to) {
    const mine = [...from.querySelectorAll(CAN)], there = [...to.querySelectorAll(CAN)], nr = mine.filter(x => nameOf(x) === nameOf(e)).indexOf(e), named = there.filter(x => nameOf(x) === nameOf(e));
    return named[nr] || named[0] || (mine.length === there.length ? there[mine.indexOf(e)] : null);
  }
  // Name of a row, and what of it is a setting: when that differs, the row shows for a moment that it was changed.
  function row(node, key, what) { node._key = String(key); node._what = what === undefined ? undefined : JSON.stringify(what); return node; }
  function flash(node) { node.classList.remove('changed'); void node.offsetWidth; node.classList.add('changed'); setTimeout(() => node.classList.remove('changed'), 1600); }

  function patch(box) {
    const act = document.activeElement, before = new Map(), next = box.cloneNode(false), todo = [], first = !box._drawn; let wait = false;
    if (first) box.textContent = '';
    [...box.children].forEach(n => before.set(n._key, n));
    box._make(next);
    const busy = n => !box._now && n.contains(act) && (TEXT(act) && !n._saved || isOpen(act)), names = new Set();
    const want = [...next.children].map((n, i) => {
      if (n._key === undefined) n._key = '#' + i; while (names.has(n._key)) n._key += '+'; names.add(n._key); remember(n);
      const o = before.get(n._key); if (!o) { if (!first && n._what !== undefined && box._news !== false) todo.push(() => flash(n)); return n; }
      const same = o._looks === n._looks;
      if (busy(o)) { if (!same) wait = true; return o; }
      if (same && !o._saved && fieldsOf(o).every(e => isDraft(e) || dirtyIn(o).length && e.tagName === 'BUTTON' || valueOf(e) === e._was)) return o;
      if (o._what !== n._what) todo.push(() => flash(n));
      if (o.tagName === 'DETAILS') n.open = o.open; else { const a = o.querySelectorAll('details'), b = n.querySelectorAll('details'); if (a.length === b.length) a.forEach((d, j) => { b[j].open = d.open; }); }
      dirtyIn(o).forEach(e => {                                                                  // written and not saved: it moves into the new row
        const f = counterpart(e, o, n); if (!f || f.tagName !== e.tagName) return;
        const theirs = f._was !== e._was, value = valueOf(e); if (theirs || o._clash) { n._clash = true; n._warned = !theirs && o._warned; }
        if (f.type === 'checkbox') f.checked = value; else f.value = value;
        if (theirs) { const now = f.tagName === 'SELECT' ? ([...f.options].find(x => x.value === f._was) || {}).textContent : f._was === true ? 'on' : f._was === false ? 'off' : f._was; (f.closest('label') || f).insertAdjacentElement('afterend', el('div', 'elsewhere', `Changed elsewhere meanwhile, there it is now: ${now === '' ? 'empty' : now}`)); }
        else { const said = (e.closest('label') || e).nextElementSibling; if (said && said.classList.contains('elsewhere')) (f.closest('label') || f).insertAdjacentElement('afterend', said.cloneNode(true)); }
        todo.push(() => f.dispatchEvent(new Event('input', { bubbles: true })));
      });
      if (o.contains(act) && act !== o) {
        const f = counterpart(act, o, n); let s = null; try { s = TEXT(act) ? [act.selectionStart, act.selectionEnd] : null; } catch (e) { }
        if (f) todo.push(() => { f.focus({ preventScroll: true }); if (s && s[0] != null) try { f.setSelectionRange(s[0], s[1]); } catch (e) { } });
      }
      return n;
    });
    let prev = null;                                                                             // gone, but somebody writes in it: it stays until they are done
    [...box.children].forEach(n => { if (!names.has(n._key) && busy(n)) { want.splice(prev ? want.findIndex(x => x._key === prev) + 1 : 0, 0, n); wait = true; } prev = names.has(n._key) ? n._key : prev; });
    const stay = new Set(want); [...box.children].forEach(n => { if (!stay.has(n)) n.remove(); });
    const place = (nodes, end) => { for (let i = nodes.length - 1; i >= 0; i--) { if (nodes[i].parentNode !== box || nodes[i].nextSibling !== end) box.insertBefore(nodes[i], end); end = nodes[i]; } };
    const p = want.findIndex(n => n.parentNode === box && n.contains(act));                       // moving the row with the cursor would lose it: the others move around it
    if (p < 0) place(want, null); else { place(want.slice(p + 1), null); place(want.slice(0, p), want[p]); }
    box._drawn = true; todo.forEach(f => f()); return !wait;
  }
  // make(box) puts the rows into an empty box. news: false = a new row is nothing special (requests come and go).
  function list(box, make, o) {
    box._make = make; if (o && 'news' in o) box._news = o.news;
    box._draw = box._draw || (() => { if (!patch(box)) late.set(box._draw, always); });
    when(always, box._draw);
  }
  // Before something written in a row is sent: a row in which somebody writes waits with what is new, and that has to be seen first.
  function upToDate(box) { if (!late.has(box._draw)) return; box._now = true; late.delete(box._draw); still(box._draw); box._now = false; }
  // After a change that was made in it: what is written there is saved, so the row may be drawn anew although the cursor is still in it.
  const find = (box, key) => [...box.children].find(n => n._key === String(key));
  const saved = node => { const n = node && (node._key !== undefined ? node : node.closest('tr, details, li')); if (n) { n._saved = true; n._clash = false; } };
  // False the first time, and says it: what is written would replace what somebody else has saved meanwhile.
  function sure(holder, tell) { if (!holder._clash || holder._warned) return true; holder._warned = true; tell('Not saved yet: this was changed elsewhere meanwhile, see beside it. Press again to put yours in its place.'); return false; }

  // The choices of a list: [value, text]. An open list is left alone until it is closed. What is chosen stays, or if it is gone, `keep` is chosen.
  function options(sel, choices, keep) {
    const f = sel._options = sel._options || (() => {
      const have = [...sel.options], c = sel._choices, was = sel.value;
      if (have.length === c.length && have.every((o, i) => o.value === c[i][0])) have.forEach((o, i) => { if (o.textContent !== c[i][1]) o.textContent = c[i][1]; });
      else { sel.textContent = ''; c.forEach(([v, t, l]) => { const o = el('option', null, t); o.value = v; if (l) o.label = l; sel.appendChild(o); }); }
      const v = c.some(x => x[0] === was) || sel._keep === undefined ? was : sel._keep; if (sel.tagName === 'SELECT') { sel.value = v; if (sel.selectedIndex < 0 && c.length) sel.selectedIndex = 0; }
      if (sel._after) sel._after();
    });
    sel._choices = choices; sel._keep = keep; when(() => !isOpen(sel), f);
  }

  // ---------------------------------------------------------------- forms with a Save button
  // o.root: its element. o.read(): what is filled in. o.write(value): fill it in. o.at: the message about a change elsewhere stands before this.
  function form(o) {
    const j = JSON.stringify; let base, drawn = null, mark = null, mine = false, next = null, note = null;
    const dirty = () => drawn !== null && j(o.read()) !== drawn, said = text => { if (!note && !text) return; if (!note) { note = el('div', 'elsewhere'); note.setAttribute('role', 'status'); o.at().before(note); } note.textContent = text; note.hidden = !text; };
    const f = {
      _clash: false, _warned: false, dirty, read: o.read, get seen() { return mark; },
      set(value, rev) { o.write(value); base = j(value); drawn = j(o.read()); if (rev !== undefined) mark = rev; mine = false; next = null; f._clash = false; said(''); if (o.changed) o.changed(); },
      // What the proxy says now. value null: it isn't there any more.
      news(value, rev) { next = [value, rev]; when(() => dirty() || drawn === null || j(value) === base || !(TEXT(document.activeElement) && o.root().contains(document.activeElement)), settle); },
      // Before a request: false if it has to be said first that somebody else changed it.
      ready(tell) { return sure(f, tell); },
      // It was saved as it stood in `sent`. What was typed since then stays.
      saved(sent) { drawn = j(sent); mine = true; f._clash = false; said(''); }
    };
    function settle() {
      if (!next) return; const [value, rev] = next, v = j(value); next = null;
      if (!dirty()) { if (mine || v !== base || drawn === null) { const again = drawn !== null && !mine; f.set(value, rev); if (again) flash(o.root()); } else mark = rev; mine = false; return; }
      if (v !== base && !mine) {
        f._clash = true; f._warned = false; said(value === null ? 'Deleted in another window meanwhile. What you filled in is still here. ' : 'Changed in another window meanwhile. What you filled in is still here. ');
        const b = el('button', 'small', value === null ? 'Clear the form' : 'Show the other version'); b.type = 'button'; b.addEventListener('click', () => { f.set(value, rev); if (o.taken) o.taken(value); }); note.appendChild(b);
      }
      base = v; mark = rev; mine = false; if (o.changed) o.changed();
    }
    return f;
  }

  // One place earlier, one place later: with the new order another row lies under the mouse. Whoever presses twice quickly at the same place means the
  // same thing twice, not the one that has just moved there. For things with a name, `what` is that name; in a draft it is their place, which moves too.
  let quick = null;
  function again(e, list, what, by) {
    const now = Date.now(), same = quick && e.clientX + e.clientY > 0 && quick.list === list && quick.by === by && now - quick.at < 700 && Math.abs(quick.x - e.clientX) < 6 && Math.abs(quick.y - e.clientY) < 6;
    const it = same ? quick.what : what; quick = { list, by, what: typeof it === 'number' ? it + by : it, at: now, x: e.clientX, y: e.clientY }; return it;
  }

  // ---------------------------------------------------------------- windows of the same browser
  function tell(what) { try { localStorage.setItem('live-' + what, String(Date.now())); } catch (e) { } }
  function hear(what, f) { addEventListener('storage', e => { if (e.key === what || e.key === 'live-' + what) f(); }); }
  function shown(f) { document.addEventListener('visibilitychange', () => { if (!document.hidden) f(); }); }

  return { again, ask, find, upToDate, reason, source, change, idle, when, list, row, saved, sure, options, form, flash, hold, isOpen, tell, hear, shown };
})();
