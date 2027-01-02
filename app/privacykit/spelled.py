"""Values written so that no word looks like one: letter by letter ("S u n f l o w e r", "4-4-7-1-9-0-2-2", one sign per line).

find(text) -> [(start, end)] of whole runs of single signs. A run says nothing about what it spells, so it is hidden as it is,
unless it is one of the things people really write that way: a, b, c / 1 2 3 4 / x y z / rows of zeros and ones / a
puzzle of many rows / a headline like W A R N I N G. Standard library only.
"""
import re

_ONE = r"[^\W_]"
_RUN = re.compile(rf"(?<!{_ONE})(?<!{_ONE}[.,'’])(?:{_ONE}[^\S\r\n]{{0,2}}(?:[,.\-–—_/|·•*:;+~]|\r?\n|[^\S\r\n])[^\S\r\n]{{0,2}}){{3,120}}{_ONE}(?!{_ONE}|['’]{_ONE})")
_HEADLINES = frozenset("warning important attention note notice error info danger caution welcome summary contents chapter agenda invoice receipt chaos thanks tldr readme todo".split())
_ROWS = ("qwertyuiop", "asdfghjkl", "zxcvbnm", "azertyuiop", "qwertzuiop")     # of a keyboard
_NAMED = re.compile(r"(?i)(?<![^\W_])(?:number|code|pin|card|phone|call|tel|ssn|iban|account|id|password|passcode|secret|key|token|spell\w*|numero|koodi|salasana|nummer|nro|nr)\W{0,4}(?:\w+\W{1,3}){0,4}$")


def _steps(s):
    return sum(1 for a, b in zip(s, s[1:]) if ord(b) - ord(a) in (0, 1, -1)) / max(1, len(s) - 1)


def _even(text, a, b):
    """The stretches of a run with the same sign between all letters: whoever spells a word uses one. (1/8, 1/4, 3/8 has two.)"""
    places = [m.start() for m in re.finditer(_ONE, text[a:b])]
    gaps = []
    for x, y in zip(places, places[1:]):
        g = text[a + x + 1:a + y]
        gaps.append(g.strip(" \t\r") or " ")
    start = 0
    for i in range(1, len(gaps) + 1):
        if i == len(gaps) or gaps[i] != gaps[start]:
            if i - start >= 3:
                yield a + places[start], a + places[i] + 1, gaps[start]
            start = i


def find(text):
    runs = [(a, b, "".join(re.findall(_ONE, text[a:b])), gap) for m in _RUN.finditer(text) for a, b, gap in _even(text, m.start(), m.end())]
    out = []
    grid = sum(1 for r in runs if r[2].isdigit()) >= 3     # rows of a puzzle or a table
    for a, b, signs, gap in runs:
        low = signs.lower()
        listed = "," in gap or ";" in gap
        rows = [r for r in text[a:b].split("\n") if len(re.findall(_ONE, r)) >= 3]
        named = bool(_NAMED.search(text[max(0, a - 60):a]))
        if signs.isdigit():
            if len(signs) < (4 if named else 8) or _steps(signs) >= 0.75 or len(set(signs)) < (2 if named else 4):
                continue
            if not named and (listed or grid or len(rows) >= 3 or "." in gap):       # 1.3.6.1.5.5.7 names a standard
                continue
        else:
            if _steps(low) >= 0.6 or low in _HEADLINES or len(set(low)) < 3 or len(signs) < 5 and not named:
                continue
            if not named and (set(signs) <= set("ABCDEFGH") or any(low in r for r in _ROWS)):
                continue                                   # E A D G B E: notes and chords
            if gap == "|" and re.search(r"(?m)^[ \t]*\|[ \t]*$", text[text.rfind("\n", 0, a) + 1:a]):
                continue                                   # a row of a table
            if not named and "." in gap and low[:2] in ("eg", "ie", "am", "pm"):
                continue                                   # "e.g. 5.0.0"
            title = signs[0].isupper() and signs[1:].islower()
            mixed = any(c.isdigit() for c in signs) or not (signs.islower() or signs.isupper() or title)
            if not named and not mixed and not title and (listed or len(signs) < 5 or not set(low) & set("aeiouyäöåéü")):
                continue                                   # a, b, c, x, n in code or a formula
        out.append((a, b))
    return out
