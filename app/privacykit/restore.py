"""Putting the real values back into cloud replies (the reverse of sanitize.anonymise_request).

The cloud model only ever saw placeholders (`__SECRET_1__`, `person_2`) and stand-ins (`192.0.2.1`,
`02:00:00:00:00:01`, `user1@example.com`). Its reply is restored before the client sees it, so pi/OpenCode write the
right values to disk.

- Streams: a placeholder can be split over several chunks ("__SEC" + "RET_1__"), so a StreamRestorer holds back any
  tail that could still become one, and also a complete match until the next character shows it really ends there
  (`192.0.2.1` followed by `0` is a different address). The output is identical for every way the input is split.
- Longest match wins (`192.0.2.10` before `192.0.2.1`); stand-ins must not sit inside a longer token (left and right
  boundary rules per shape).
- MAC and IPv6 stand-ins are matched without case: models sometimes change it.
- Tool-call arguments are JSON text: there the real value is JSON-escaped (a password with `"` or `\\` must come out
  as `\\"` / `\\\\`), so the client's JSON parser gets the right characters.
- With `links` (links.py) a placeholder in a web address that the value has nothing to do with stays as it is. For that the
  end of the address has to be known, and in tool calls the end of the arguments: they are held back from the first
  placeholder on (a file without private values still streams).
- A placeholder-shaped token the vault never issued (the model invented `__SECRET_9__`) is left as it is and
  reported in `unknown_placeholders`.
"""
import copy
import ipaddress
import json
import re

from . import links as links_mod

# Placeholder shape the vault issues (upper-case kind, number). Only this shape is reported as "unknown":
# lower-case `name_2` text is far too common on its own.
PLACEHOLDER_SHAPE = re.compile(r"__[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+__")
_UNKNOWN_TAIL = 80

_MAC = re.compile(r"^[0-9A-Fa-f]{2}(?:([:-])[0-9A-Fa-f]{2})(?:\1[0-9A-Fa-f]{2}){4,6}$")
_ID = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*_\d+$")
_HEX = set("0123456789abcdefABCDEF")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_WORD_RE = re.compile(r"[A-Za-z0-9_]")


def _shape(key):
    """How a mapping key must be matched: (boundary type, case-insensitive)."""
    if key.startswith("__") and key.endswith("__"):
        return "ph", False
    if _MAC.match(key):
        return "mac", True
    try:
        version = ipaddress.ip_address(key).version
        return ("v4", False) if version == 4 else ("v6", True)
    except ValueError:
        pass
    if "@" in key:
        return "email", False
    if _ID.match(key):
        return "id", False
    return "other", False


def _left_ok(btype, prev):
    if not prev or btype in ("ph", "other"):
        return True
    if btype == "v4":
        return not (prev.isdigit() or prev == ".")
    if btype in ("v6", "mac"):
        return prev not in _HEX and prev != ":"
    if btype == "email":
        return not (_WORD_RE.match(prev) or prev in ".%+-")
    if btype == "id":
        return not _ALNUM_RE.match(prev)
    return True


def _right_ok(btype, after, final):
    """True/False, or None when more characters are needed to decide."""
    if btype in ("ph", "other"):
        return True
    if not after:
        return True if final else None
    c = after[0]
    if btype == "v4":
        if c.isdigit():
            return False
        if c == ".":
            if len(after) < 2:
                return True if final else None
            return not after[1].isdigit()
        return True
    if btype in ("v6", "mac"):
        if c in _HEX:
            return False
        if c == ":":
            if len(after) < 2:
                return True if final else None
            return after[1] not in _HEX
        return True
    if btype == "email":
        if _WORD_RE.match(c) or c == "-":
            return False
        if c == ".":
            if len(after) < 2:
                return True if final else None
            return not _ALNUM_RE.match(after[1])
        return True
    if btype == "id":
        return not c.isdigit()
    return True


class _Entry:
    __slots__ = ("key", "cmp", "length", "real", "btype", "ci")

    def __init__(self, key, real):
        self.key = key
        self.btype, self.ci = _shape(key)
        self.cmp = key.lower() if self.ci else key
        self.length = len(key)
        self.real = real


class _Table:
    """The mappings, indexed by first character, longest key first."""

    def __init__(self, mappings, links=None):
        self.mappings = dict(mappings or {})
        self.links = links
        self.index = {}
        starters = set()
        for key, real in self.mappings.items():
            if not key or not isinstance(real, str):
                continue
            e = _Entry(key, real)
            self.index.setdefault(key[0].lower(), []).append(e)
            starters.add(key[0])
            if e.ci:
                starters.add(key[0].lower())
                starters.add(key[0].upper())
        for entries in self.index.values():
            entries.sort(key=lambda e: -e.length)
        self.starter = re.compile("[" + "".join(re.escape(c) for c in sorted(starters)) + "]") if starters else None

    def key_at(self, buf, j, length):
        seg = buf[j:j + length]
        return seg if seg in self.mappings else next((k for k in self.mappings if k.lower() == seg.lower()), seg)

    def match_at(self, buf, j, prev, final, json_escape):
        """At buf[j]: (length, replacement), False (no placeholder starts here) or None (hold: undecided yet)."""
        rest = len(buf) - j
        left = prev[-1:]
        if json_escape and len(prev) == 2 and prev[0] == "\\":
            left = ""                     # after an escape like \n: a boundary
        for e in self.index.get(buf[j].lower(), ()):
            if rest < e.length:
                if final:
                    continue
                seg = buf[j:]
                if e.cmp.startswith(seg.lower() if e.ci else seg):
                    return None
                continue
            seg = buf[j:j + e.length]
            if (seg.lower() if e.ci else seg) != e.cmp:
                continue
            if not _left_ok(e.btype, left):
                continue
            ok = _right_ok(e.btype, buf[j + e.length:j + e.length + 2], final)
            if ok is None:
                return None
            if ok:
                real = json.dumps(e.real, ensure_ascii=False)[1:-1] if json_escape else e.real
                return e.length, real
        return False


_TOKEN_END = re.compile(r"[\s\"'`<>|]")


def _in_link(token, buf, j, length, final):
    """The web address around buf[j:j+length], "" when there is none, None when its end isn't there yet. token: the text
    that came before buf since the last blank or quote."""
    ends = list(_TOKEN_END.finditer(buf, 0, j))
    before = buf[ends[-1].end():j] if ends else token + buf[:j]
    if ":" not in before and "/" not in before and "www." not in before.lower():
        return ""
    start = links_mod.START.search(before)
    if start is None:
        return ""
    m = _TOKEN_END.search(buf, j + length)
    if m is None and not final and len(buf) - j < 4000:
        return None
    return before[start.start():] + buf[j:m.start() if m else len(buf)]


def _restore(table, buf, prev, final, json_escape, token="", stop=False):
    """Core matcher shared by restore_text and StreamRestorer: (output, characters consumed, last 2 input chars).
    stop=True ends before the first placeholder."""
    if table.starter is None:
        return buf, len(buf), (prev + buf)[-2:]
    out = []
    i, n = 0, len(buf)
    while i < n:
        m = table.starter.search(buf, i)
        if not m:
            out.append(buf[i:])
            i = n
            break
        j = m.start()
        if j > i:
            out.append(buf[i:j])
            i = j
        p2 = buf[j - 2:j] if j >= 2 else (prev + buf[:j])[-2:]
        res = table.match_at(buf, j, p2, final, json_escape)
        if res is None:
            break
        if res is False:
            out.append(buf[j])
            i = j + 1
        elif stop:
            break
        else:
            if table.links is not None and not json_escape:
                link = _in_link(token, buf, j, res[0], final)
                if link is None:
                    break
                if link and not table.links.ok(link, table.key_at(buf, j, res[0])):
                    res = (res[0], buf[j:j + res[0]])
            elif table.links is not None and not table.links.ok_in_call(token + buf, len(token) + j, len(token) + j + res[0], table.key_at(buf, j, res[0])):
                res = (res[0], buf[j:j + res[0]])
            out.append(res[1])
            i = j + res[0]
    return "".join(out), i, (prev + buf[:i])[-2:]


def find_unknown(text, mappings):
    """Placeholder-shaped tokens in `text` that are not in `mappings` (the model made them up)."""
    if not text or "__" not in text:
        return set()
    return {t for t in PLACEHOLDER_SHAPE.findall(text) if t not in mappings}


class StreamRestorer:
    """Restores one stream of text (one choice's content, reasoning, or one tool call's arguments).

    feed(text) returns what is safe to emit now; flush() returns the rest at the end. The concatenated output is
    the same for any split of the input. json_escape=True for JSON text (tool-call arguments).
    case_insensitive_kinds is accepted for the shared interface; the kind of each key is recognised by its shape
    (MAC and IPv6 stand-ins are always compared without case)."""

    def __init__(self, mappings, json_escape=False, case_insensitive_kinds=("mac", "ipv6")):
        self._table = mappings if isinstance(mappings, _Table) else _Table(mappings)
        self.json_escape = json_escape
        self.case_insensitive_kinds = tuple(case_insensitive_kinds)
        self._buf = ""
        self._prev = ""
        self._tail = ""
        self._token = ""               # what came before _buf since the last blank; for tool calls everything
        self._holding = False
        self.unknown_placeholders = set()

    def _watch(self, text):
        s = self._tail + text
        last = 0
        if "__" in s:
            for m in PLACEHOLDER_SHAPE.finditer(s):
                if m.group(0) not in self._table.mappings:
                    self.unknown_placeholders.add(m.group(0))
                last = m.end()
        self._tail = s[max(last, len(s) - _UNKNOWN_TAIL):]

    def feed(self, text):
        if not text:
            return ""
        self._watch(text)
        self._buf += text
        if self._holding:
            return ""
        in_call = self.json_escape and self._table.links is not None
        out, used, self._prev = _restore(self._table, self._buf, self._prev, False, self.json_escape, self._token, stop=in_call)
        self._remember(self._buf[:used])
        self._buf = self._buf[used:]
        if in_call and self._buf and self._table.starter is not None:
            hit = self._table.match_at(self._buf, 0, self._prev, True, True)
            self._holding = isinstance(hit, tuple) and len(self._buf) > hit[0]
        return out

    def _remember(self, used):
        if self._table.links is None:
            return
        if self.json_escape:
            self._token += used
            return
        ends = list(_TOKEN_END.finditer(used))
        self._token = (used[ends[-1].end():] if ends else self._token + used)[-4000:]

    def flush(self):
        if not self._buf:
            return ""
        out, used, self._prev = _restore(self._table, self._buf, self._prev, True, self.json_escape, self._token)
        self._remember(self._buf)
        self._buf, self._holding = "", False
        return out

    @property
    def pending(self):
        return len(self._buf)


def restore_text(text, mappings, json_escape=False):
    """Restore a complete text."""
    if not isinstance(text, str) or not text:
        return text
    table = mappings if isinstance(mappings, _Table) else _Table(mappings)
    return _restore(table, text, "", True, json_escape)[0]


def restore_obj(obj, mappings, unknown=None):
    """Restore a non-streamed reply (chat.completion): content (string or parts), reasoning / reasoning_content,
    tool_calls[].function.arguments (JSON-escaped) and the legacy function_call. Returns a new object; `obj` is not
    changed. Placeholder-shaped tokens that were never issued are added to the set `unknown` when given."""
    table = mappings if isinstance(mappings, _Table) else _Table(mappings)
    out = copy.deepcopy(obj)

    def fix(text, json_escape=False):
        if not isinstance(text, str):
            return text
        if unknown is not None:
            unknown.update(find_unknown(text, table.mappings))
        return restore_text(text, table, json_escape)

    choices = out.get("choices") if isinstance(out, dict) else None
    for ch in choices if isinstance(choices, list) else []:
        if not isinstance(ch, dict):
            continue
        if isinstance(ch.get("text"), str):
            ch["text"] = fix(ch["text"])
        for name in ("message", "delta"):
            msg = ch.get(name)
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = fix(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        part["text"] = fix(part["text"])
            for field in ("reasoning", "reasoning_content", "refusal"):
                if isinstance(msg.get(field), str):
                    msg[field] = fix(msg[field])
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    fn["arguments"] = fix(fn["arguments"], json_escape=True)
            fc = msg.get("function_call")
            if isinstance(fc, dict) and isinstance(fc.get("arguments"), str):
                fc["arguments"] = fix(fc["arguments"], json_escape=True)
    return out


_TEXT_FIELDS = ("reasoning_content", "reasoning", "content")


class SSERestorer:
    """Restores a stream of OpenAI `chat.completion.chunk` dicts.

    One StreamRestorer per (choice index, field, tool index): delta.content, delta.reasoning(_content) and
    delta.tool_calls[i].function.arguments (JSON-escaped). Held-back text goes out with the next event of the same
    field; when a choice moves on to another field (reasoning -> content, tool 0 -> tool 1) the previous field is
    flushed into that event, and everything is flushed at the choice's finish_reason or in finish() ([DONE]).
    Events are copied, never changed in place."""

    def __init__(self, mappings):
        self._table = mappings if isinstance(mappings, _Table) else _Table(mappings)
        self._restorers = {}         # (choice, field, tool index) -> StreamRestorer
        self._active = {}            # choice -> key of the field being streamed
        self._last = None

    @property
    def unknown_placeholders(self):
        found = set()
        for r in self._restorers.values():
            found |= r.unknown_placeholders
        return found

    def _get(self, key):
        r = self._restorers.get(key)
        if r is None:
            r = self._restorers[key] = StreamRestorer(self._table, json_escape=(key[1] == "tool"))
        return r

    @staticmethod
    def _put(delta, key, text):
        """Append flushed `text` of field `key` to `delta`."""
        if not text:
            return
        _choice, field, tool = key
        if field != "tool":
            cur = delta.get(field)
            delta[field] = (cur if isinstance(cur, str) else "") + text
            return
        calls = delta.get("tool_calls")
        if not isinstance(calls, list):
            calls = delta["tool_calls"] = []
        for tc in calls:
            if isinstance(tc, dict) and tc.get("index", 0) == tool:
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    fn = tc["function"] = {}
                cur = fn.get("arguments")
                fn["arguments"] = (cur if isinstance(cur, str) else "") + text
                return
        calls.append({"index": tool, "function": {"arguments": text}})

    def _switch(self, choice, key, delta):
        prev = self._active.get(choice)
        if prev is not None and prev != key:
            self._put(delta, prev, self._get(prev).flush())
        self._active[choice] = key

    def _flush_choice(self, choice, delta):
        for key in sorted((k for k in self._restorers if k[0] == choice), key=lambda k: (k[1] == "tool", k[2] or 0)):
            self._put(delta, key, self._restorers[key].flush())
        self._active.pop(choice, None)

    def event(self, ev):
        """One upstream event in, the events to send out (normally exactly one)."""
        if not isinstance(ev, dict):
            return [ev]
        self._last = ev
        choices = ev.get("choices")
        if not isinstance(choices, list) or not choices:
            return [ev]
        out = copy.deepcopy(ev)
        for ch in out["choices"]:
            if not isinstance(ch, dict):
                continue
            idx = ch.get("index", 0)
            delta = ch.get("delta")
            if not isinstance(delta, dict):
                delta = None
            if delta is not None:
                for field in _TEXT_FIELDS:
                    text = delta.get(field)
                    if isinstance(text, str) and text:
                        key = (idx, field, None)
                        self._switch(idx, key, delta)
                        delta[field] = self._get(key).feed(text)   # _switch only writes other fields
                calls = delta.get("tool_calls")
                if isinstance(calls, list):
                    for tc in list(calls):
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        args = fn.get("arguments") if isinstance(fn, dict) else None
                        if not isinstance(args, str) or not args:
                            continue
                        key = (idx, "tool", tc.get("index", 0))
                        self._switch(idx, key, delta)
                        fn["arguments"] = self._get(key).feed(args)
            if ch.get("finish_reason"):
                if delta is None:
                    delta = ch["delta"] = {}
                self._flush_choice(idx, delta)
        return [out]

    def finish(self):
        """At the end of the stream ([DONE]): an extra chunk with whatever is still held back, or nothing."""
        pending = {}
        for key, r in self._restorers.items():
            text = r.flush()
            if text:
                pending.setdefault(key[0], []).append((key, text))
        self._active.clear()
        if not pending:
            return []
        last = self._last or {}
        chunk = {"id": last.get("id", "chatcmpl-restore"), "object": "chat.completion.chunk",
                 "created": last.get("created", 0), "model": last.get("model", ""), "choices": []}
        for idx in sorted(pending):
            delta = {}
            for key, text in sorted(pending[idx], key=lambda kt: (kt[0][1] == "tool", kt[0][2] or 0)):
                self._put(delta, key, text)
            chunk["choices"].append({"index": idx, "delta": delta, "finish_reason": None})
        return [chunk]
