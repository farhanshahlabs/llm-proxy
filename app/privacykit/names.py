"""A name that was found once, in the other forms it takes: with endings ("Saras", "Saralle"), in Finnish with a changed stem
("Mikko" - "Mikon", "Virtanen" - "Virtasella"), and glued to other words ("SaraPhone", "sara2", "saranpuhelin").

forms(name, text) -> the words of the text that hold the name, whole. A word is hidden as a whole, because the rest of
it ("Phone") next to a gap says little and a name cut out of the middle can't be put back safely everywhere.

Short names are ordinary letters in many words ("Mark" in "market"), so for them only endings, capital letters, digits and
a list of things people name after themselves count. A name of six letters is found inside any word.
"""
import re

_WORD = re.compile(r"[^\W_]+")
_VOWELS = "aeiouyäöåéü"
_WEAK = [("kk", "k"), ("pp", "p"), ("tt", "t"), ("nt", "nn"), ("nk", "ng"), ("mp", "mm"), ("lt", "ll"), ("rt", "rr"), ("t", "d"), ("p", "v"), ("k", "")]
_CASE = (r"(?:n|t|a|ä|ta|tä|ssa|ssä|sta|stä|lla|llä|lle|lta|ltä|na|nä|ksi|tta|ttä|ni|si|nsa|nsä|mme|nne|en|in|on|an|än|un|yn|hin|seen|"
         r"ten|ien|jen|iden|ita|itä|ja|jä|ia|iä|ille|illa|illä|ilta|iltä|issa|issä|ista|istä)")
_TAIL = r"(?:kin|kaan|kään|ko|kö|han|hän|pa|pä|s)?"
_THINGS = ("phone|iphone|ipad|pad|laptop|macbook|mac|pc|computer|tablet|watch|tv|room|bedroom|bed|car|bike|wifi|net|home|house|place|light|lamp|camera|cam|desk|office|door|"
           "speaker|sonos|echo|kindle|printer|nas|server|calendar|mail|email|birthday|puhelin|huone|auto|kone|koti|talo|valo|lamppu|kello|läppäri|kalenteri|sänky|pyörä|"
           "rum|bil|dator|mobil|telefon|zimmer|handy|haus")


def stems(name):
    """The name and its Finnish stems, in small letters."""
    n = name.casefold()
    out = {n}
    if n.endswith("nen") and len(n) > 5:
        out |= {n[:-3] + "se", n[:-3] + "s", n[:-3] + "si"}
        return out
    if n[-1] in _VOWELS:
        body = n.rstrip(_VOWELS) if n[-2:-1] in _VOWELS and n[-1] == n[-2] else n[:-1]
        end = n[len(body):]
        for strong, weak in _WEAK:
            if body.endswith(strong) and len(body) > len(strong) + 1:
                out.add(body[:-len(strong)] + weak + end)
                break
        if end == "i":
            out |= {s[:-1] + "e" for s in set(out)}        # Sari - Sarien, Matti - Matteja
    elif n.endswith("s"):
        out |= {n[:-1] + "kse", n[:-1] + n[-2], n + "i"}   # Markus - Markuksen, Tuomas - Tuomaan
    else:
        out.add(n + "i")                                   # Martin - Martinille
    return out


def _tests(name):
    """(small letters, function(word, inside an identifier) -> does this word hold the name in another form)."""
    base = name.casefold()
    s = "|".join(sorted(map(re.escape, stems(name)), key=len, reverse=True))
    b = re.escape(base)
    title = re.escape(name[:1].upper() + name[1:].lower() if name.islower() or name.isupper() else name)
    ending = re.compile(rf"(?:{s}){_CASE}{_TAIL}|{b}(?:kin|kaan|kään|ko|kö|han|hän)")              # Mikolle, Mikkokin
    in_id = re.compile(rf"(?:{s}){_CASE}?s?")                                                       # light.mikon_huone
    thing = re.compile(rf"(?:{s})(?:n|s)?(?:{_THINGS})(?:{_CASE})?\d{{0,4}}")                       # saranphone
    digit = re.compile(rf"{b}s?\d.*")                                                               # sara2
    camel = re.compile(rf"{title}s?[A-ZÅÄÖ].*|.*[a-zåäö0-9]{title}(?![a-zåäö]).*")                  # SaraPhone, roomSara

    def test(word, inside):
        low = word.casefold()
        if low == base:
            return False
        if len(base) >= 6 and base in low:
            return True
        if len(word) > 80:
            return False
        if digit.fullmatch(low) or camel.fullmatch(word):
            return True
        if len(base) < 4:
            return False
        return bool((word[0].isupper() or len(base) >= 5) and ending.fullmatch(low) or inside and in_id.fullmatch(low) or thing.fullmatch(low))
    return base, test


def forms(name, text):
    """The words of the text that hold the name in another form than the name itself."""
    tests = []
    parts = {name, *re.split(r"[\s,]+", name)}
    # "Oskars room" beside light.oskar_lamp: the name without the ending, where it stands as a word of its own
    bare = {p[:-1] for p in parts if len(p) > 4 and p[-1] == "s" and re.search(rf"(?i)(?<![^\W_]){re.escape(p[:-1])}(?![^\W_])", text)}
    for part in parts | bare:
        part = part.strip(".,;:'\"()")
        if len(part.replace("-", "")) >= 3 and part.replace("-", "").isalpha():
            tests.append(_tests(part))
    out, seen = set(), set()
    for m in _WORD.finditer(text) if tests else ():
        word = m.group(0)
        a, b = m.span()
        inside = text[a - 1:a] in ("_", ".", "-") or text[b:b + 1] in ("_", "-")
        if (word, inside) in seen:
            continue
        seen.add((word, inside))
        low = word.casefold()
        if any(low == p.casefold() for p in bare) or any(base[:3] in low and test(word, inside) for base, test in tests):
            out.add(word)
    return out
