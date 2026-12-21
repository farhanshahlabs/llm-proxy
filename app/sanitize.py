"""The privacy helper: finds secrets and personal data in a chat request by code, before anything goes to a cloud model.

Code finds what has a recognisable shape or sits under a telling key name; the local gatekeeper model (gatekeeper.py)
only adds what code can't see (names and addresses in sentences). This module:

- scan_text(text): patterns (IP and MAC addresses, e-mail, phone numbers, URLs with user:password, JWTs incl. Home
  Assistant long-lived tokens, provider API keys, PEM private keys, card numbers with Luhn, IBANs with checksum,
  serial numbers, GPS coordinates, Wi-Fi keys, long random strings) and structure (the value of any key named like
  `password`, `token`, `ssid`, `latitude` ... in YAML, JSON, INI, .env, URL queries, HTTP headers, CLI flags);
- scan_request(body): every text part of an OpenAI chat request, plus the verdict (send / anonymise / keep_local);
- anonymise_request(body, session, findings): a copy of the request with every finding replaced by its placeholder
  (vault.py), longest first;
- final_check(body): one more pass over the outgoing request; whatever it still recognises keeps the request local.

Decisions (when unsure, hide; but don't mangle ordinary text):

- Loopback (127.x), 0.0.0.0, netmasks, multicast and the documentation ranges (192.0.2/24, 198.51.100/24,
  203.0.113/24, 2001:db8::/32, *.example.com) are not personal and never reported: the vault uses the documentation
  ranges for its stand-ins, so final_check must not trip over them. MACs starting 02:00:00 are the vault's stand-ins.
  Private and public addresses are both hidden.
- A dotted quad right after `v`, `version`, `build`, `firmware` ... is a version number, not an address.
- UUIDs (8-4-4-4-12) are random identifiers with no secret value (Home Assistant uses them everywhere) and are sent.
  Bare hex strings are hidden unless labelled as a hash or a Home Assistant registry id on the same line
  (`commit`, `sha256`, `hash`, `device_id`, `entry_id`, `unique_id`, `id` ...): then they are sent.
- Long strings made only of word-like pieces (`light.bedroom_ceiling`, `test_restore_200_trials`, file paths) are
  not "random".
- Generic values under identity keys (`ssid: Home`, `username: admin`) are not hidden: they identify nobody, and
  replacing "Home" everywhere would mangle "Home Assistant". Secrets are hidden even when short.
- Values are replaced wherever they appear, but only as whole tokens (not inside a longer word or number).
- `!secret name` references, Jinja templates, ${ENV} references and code (`token = get_token()`,
  `password=self.password`, `password: str`) are not values.
- keep_local (the request must not leave at all): PEM private keys; Home Assistant secrets.yaml contents (a tool
  result whose call named secrets.yaml, grep output from it, a text that shows it, or a tool call writing it);
  .storage/auth* contents. A sentence that only mentions secrets.yaml is fine.

Standard library only. Thread-safe (no shared mutable state).
"""
import copy
import ipaddress
import json
import math
import re
import shlex

KINDS = ("secret", "ip", "mac", "email", "phone", "url_credentials", "jwt", "api_key", "private_key", "card",
         "iban", "serial", "gps", "wifi_psk", "person", "address", "custom", "structured")

DEFAULT_SETTINGS = {
    "kinds": {k: True for k in KINDS},   # detector on/off per kind of finding
    "structure": True,                   # key-name based detection (YAML/JSON/INI ...)
    "entropy": True,                     # long random-looking strings
    "entropy_min_length": 20,
    "extra_words": [],                   # always hidden (e.g. family names), whole words, any case
    "extra_secret_keys": [],             # more key names whose values are secrets
    "keep_local_private_keys": True,     # a PEM private key anywhere -> keep_local
    "keep_local_ha_secrets": True,       # Home Assistant secrets.yaml / .storage/auth* -> keep_local
}

# Lower number wins when two detectors report exactly the same span.
_PRIORITY = {"private_key": 0, "url_credentials": 1, "jwt": 2, "api_key": 3, "wifi_psk": 4, "email": 5, "mac": 6,
             "ip": 7, "iban": 8, "card": 9, "phone": 10, "gps": 11, "serial": 12, "custom": 13, "secret": 14,
             "structured": 15, "person": 16, "address": 17}

# Gatekeeper-model and word-list kinds are replaced in any letter case (Sara / sara in light.sara_room).
CASE_INSENSITIVE_KINDS = ("person", "address", "custom")

PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+__")
_PLACEHOLDER_FULL = re.compile(r"^__[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+__$")


def _settings(settings):
    s = copy.deepcopy(DEFAULT_SETTINGS)
    if settings:
        for k, v in settings.items():
            if k == "kinds" and isinstance(v, dict):
                s["kinds"].update(v)
            else:
                s[k] = v
    return s


def _on(s, kind):
    return bool(s["kinds"].get(kind, True))


# ---------------------------------------------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------------------------------------------

def _luhn(digits):
    total, odd = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if odd:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        odd = not odd
    return total % 10 == 0


def _card_prefix_ok(d):
    n2, n3, n4 = int(d[:2]), int(d[:3]), int(d[:4])
    return (d[0] == "4" or 51 <= n2 <= 55 or 2221 <= n4 <= 2720 or n2 in (34, 37) or d.startswith("6011")
            or n2 == 65 or 644 <= n3 <= 649 or n2 == 35 or 300 <= n3 <= 305 or n2 in (36, 38, 39) or n2 == 62)


_IBAN_LEN = {"AD": 24, "AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "EE": 20,
             "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GI": 23, "GL": 18, "GR": 27, "HR": 21, "HU": 28,
             "IE": 22, "IS": 26, "IT": 27, "LI": 21, "LT": 20, "LU": 20, "LV": 21, "MC": 27, "MT": 31, "NL": 18,
             "NO": 15, "PL": 28, "PT": 25, "RO": 24, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "TR": 26, "UA": 29}


def _iban_ok(compact):
    if len(compact) < 15 or len(compact) > 34:
        return False
    rearranged = compact[4:] + compact[:4]
    try:
        num = "".join(str(int(c, 36)) for c in rearranged)
    except ValueError:
        return False
    return int(num) % 97 == 1


def _entropy(s):
    counts = {}
    for c in s:
        counts[c] = counts.get(c, 0) + 1
    n = float(len(s))
    return -sum((v / n) * math.log2(v / n) for v in counts.values())


# A word-like piece: words (lower, Capitalised or UPPER, 2+ letters) and short digit runs, e.g. sizeEndCentDir64Locator.
_WORDLIKE = re.compile(r"^(?:[A-Z]?[a-z]{2,}|[A-Z]{2,}(?![a-z])|\d{1,4})+$")
_SEGMENTS = re.compile(r"[_\-/+=.]+")


def _password_like(tok):
    """A token that reads like a password rather than an English word: 6+ characters mixing letters with digits or
    symbols, or with upper case after the first letter (Sunflower77, wIqulpwIKa, 3CCT_nK#EBJM; not reset, Kitchen)."""
    if len(tok) < 6 or _PLACEHOLDER_FULL.match(tok) or _TEMPLATE.search(tok):
        return False
    if tok.startswith(("http", "/", "./", "~")) or re.match(r"^[A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)+$", tok):
        return False                                       # URLs, paths, attribute access
    letters = any(c.isalpha() for c in tok)
    digits = any(c.isdigit() for c in tok)
    symbols = any(not c.isalnum() for c in tok)
    inner_upper = any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)
    if not letters:
        return False
    if tok.startswith("_") or "/" in tok or re.match(r"^[a-z]+(?:[_\-][a-z]+)+$", tok):
        return False                                       # _private names, and/or, field_names, kebab-words
    if not digits and _identifier_like(tok):
        return False                                       # CamelCase code names (HTTPPasswordMgr)
    return digits or inner_upper or (symbols and bool(re.search(r"[A-Za-z0-9][^A-Za-z0-9]+[A-Za-z0-9]", tok)))


def _sequential(token):
    """Alphabet constants ("ABCDEFGHIJ...", "0123456789abcdef") are not random."""
    steps = sum(1 for x, y in zip(token, token[1:]) if ord(y) - ord(x) == 1)
    return steps >= 0.6 * (len(token) - 1)


def _path_like(token):
    """URL/file paths: '/'-separated short pieces, at least one a plain word (msdn.com/en-us/library/17w5ykft)."""
    parts = [p for p in token.split("/") if p]
    return (len(parts) >= 2 and all(len(p) < 16 for p in parts)
            and any(re.match(r"^[a-z]{4,}$", p) or _identifier_like(p) for p in parts if len(p) > 3))


def _identifier_like(token):
    """True for tokens made of word-like pieces: snake_case, kebab-case, camelCase, paths, version tags."""
    for seg in _SEGMENTS.split(token):
        if not seg or len(seg) <= 3:
            continue
        if not _WORDLIKE.match(seg):
            return False
    return True


# ---------------------------------------------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------------------------------------------

_PEM_PRIVATE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
                          r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)")
_PEM_PUBLIC = re.compile(r"-----BEGIN (?:CERTIFICATE|PUBLIC KEY|RSA PUBLIC KEY|CERTIFICATE REQUEST|PGP PUBLIC KEY "
                         r"BLOCK)-----[\s\S]*?(?:-----END [A-Z ]+-----|\Z)")
_DATA_URI = re.compile(r"data:[\w/+.\-]+;base64,[A-Za-z0-9+/=\s\\n]+")

_URL_CREDS = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,20}://([^\s:/@\"'<>]{1,128}):([^\s/@\"'<>]{1,256})@")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")

_API_KEYS = [
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|or-v1-|live-)?[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{40,255})")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("aws_key_id", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
    ("stripe_key", re.compile(r"\b[srp]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("proxy_key", re.compile(r"\bllm_[A-Za-z0-9_\-]{32}(?![A-Za-z0-9_\-])")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}(?![A-Za-z0-9_\-])")),
]
_SECRET_URLS = [
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]+")),
    ("discord_webhook", re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+")),
]
_HA_WEBHOOK = re.compile(r"/api/webhook/([A-Za-z0-9_\-]{6,})")
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+([A-Za-z0-9._~+/\-]{16,}=*)")
_CURL_USER = re.compile(r"(?<![\w\-])(?:-u|--user|--proxy-user)(?:[ \t]+|=)([\"']?)([^\s:\"']{1,64}):([^\s\"']{1,128})\1")
# `password Sunflower77`, `the password is Sunflower77`: a key word, no separator, then a password-like token.
_WORD_SECRET = re.compile(r"(?i)\b(?:password|passwd|passphrase|pwd|psk|wifi key|pin code)[ \t]+(?:(?:is|was|=|:)[ \t]+)?"
                          r"([^\s\"'`<>()\[\]{},;]{6,64})")
_HOME_HOST = re.compile(r"(?i)(?<![\w.\-])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+(?:duckdns\.org|ui\.nabu\.casa|"
                        r"ddns\.net|no-ip\.(?:org|biz|com)|dyndns\.org|myfritz\.net|synology\.me|dynv6\.net|"
                        r"freeddns\.org|ts\.net)\b")

_EMAIL = re.compile(r"(?<![\w.+\-])[A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}"
                    r"[A-Za-z0-9])?\.)+[A-Za-z]{2,24}(?![\w\-])")
_EMAIL_SKIP_DOMAIN = re.compile(r"(?i)(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost)$")
_EMAIL_SKIP_LOCAL = ("noreply", "no-reply", "donotreply", "do-not-reply")

_MAC = re.compile(r"(?<![0-9A-Fa-f:\-])[0-9A-Fa-f]{2}([:\-])[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}"
                  r"(?:\1[0-9A-Fa-f]{2}\1[0-9A-Fa-f]{2})?(?![0-9A-Fa-f]|\1[0-9A-Fa-f])")
_MAC_DOTTED = re.compile(r"(?<![\w.])[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}(?![\w.])")

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(r"(?<![\w.])" + _OCTET + r"(?:\." + _OCTET + r"){3}(?![\w]|\.\d)")
_VERSION_BEFORE = re.compile(r"(?i)(?:\b(?:version|ver|release|build|firmware|fw|sw|v)\s*[:=]?\s*[\"']?|"
                             r"[A-Za-z][\-_]|[A-Za-z]/)$")
_IP_DASHED = re.compile(r"(?<![\w.\-])(?:[a-z]+-)?((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:-(?:25[0-5]|2[0-4]\d|1\d\d|"
                        r"[1-9]?\d)){3})(?=\.[a-z])")
_IPV6 = re.compile(r"(?<![\w:.%])(?=[0-9A-Fa-f]*:[0-9A-Fa-f]*:)[0-9A-Fa-f:]{2,39}"
                   r"(?:(?<=:)(?:\d{1,3}\.){3}\d{1,3})?(?:%[A-Za-z0-9_.\-]{1,16})?")

_PHONE_INTL = re.compile(r"(?<![\w+])(?:\+|00)[1-9]\d{0,2}[ \-.]?(?:\(\d{1,4}\)[ \-.]?)?\d{1,4}"
                         r"(?:[ \-.]?\d{1,4}){1,5}(?![\w])")
_PHONE_NATIONAL = re.compile(r"(?<![\w+\-./:,])(?:\(0\d{1,4}\)[ \-]?|0\d{1,4}[ \-/])\d{2,8}(?:[ \-]\d{2,8}){0,3}"
                             r"(?![\w]|[\-./:]\d)")
_PHONE_MOBILE_FI = re.compile(r"(?<![\w+\-./:,])0(?:4\d|50)\d{6,8}(?![\w]|[\-./:]\d)")
_PHONE_US = re.compile(r"(?<![\w\-.])(?:\(\d{3}\)\s?\d{3}-\d{4}|\d{3}-\d{3}-\d{4})(?![\w\-])")
_DATE_LIKE = re.compile(r"^\d{1,4}[ \-/]\d{1,2}[ \-/]\d{1,4}$")

_CARD = re.compile(r"(?<![\d\-.])\d(?:[ \-]?\d){12,18}(?![\d])")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")

_GPS_PAIR = re.compile(r"(?<![\w.\-])(-?\d{1,2}\.(\d{4,15}))\s*,\s*(-?\d{1,3}\.(\d{4,15}))(?!\w|\.\d)")
_GPS_CONTEXT = re.compile(r"(?i)(?:\b(?:lat|lon|lng|latitude|longitude|coord\w*|gps|geo\w*|location|position|"
                          r"home|zone|map|center|centre|where|address|at|located|near|place|pin)\b|@)[^\n]{0,40}$")
_GPS_DMS = re.compile(r"\d{1,3}°\s?\d{1,2}['′]\s?\d{1,2}(?:\.\d+)?(?:\"|″|'')\s?[NSEW]"
                      r"(?:[ ,]+\d{1,3}°\s?\d{1,2}['′]\s?\d{1,2}(?:\.\d+)?(?:\"|″|'')\s?[NSEW])?")

_WIFI_QR = re.compile(r"WIFI:((?:[A-Za-z]:(?:\\.|[^;\\])*;)+);?")
_WIFI_FIELD = re.compile(r"([A-Za-z]):((?:\\.|[^;\\])*);")

_SERIAL = re.compile(r"(?i)\b(?:serial(?:[ _\-]?(?:no|nr|number|num))?|s/n|sn)\s*[:=#]\s*[\"']?"
                     r"([A-Za-z0-9][A-Za-z0-9\-]{4,40})")
_ZIGBEE_IEEE = re.compile(r"(?<![\w])0x[0-9a-fA-F]{16}(?![0-9a-fA-F])")

_TOKEN = re.compile(r"[A-Za-z0-9+/_\-]{20,}={0,2}")
_ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_ONLY = re.compile(r"^[0-9a-fA-F]+$")
_HEX_LABEL = re.compile(r"(?i)(?:\b(?:commit|sha\d*|hash|digest|checksum|rev|revision|ref|integrity|etag|md5|merge|"
                        r"parent|tree|object|blob|device_id|deviceid|entity_id|config_entry(?:_id)?|entry_id|"
                        r"unique_id|area_id|context_id|user_id|parent_id|id|uuid|guid|nonce|salt|tx|txid|block)"
                        r"\b|[@/]sha\d+:|\bsha\d+[-:])")


def _add(spans, start, end, kind, source):
    spans.append((start, end, kind, source))


def _scan_patterns(text, s, spans, covered):
    on = lambda k: _on(s, k)  # noqa: E731

    # Areas that are never scanned for random strings: image data, public certificates.
    for m in _DATA_URI.finditer(text):
        covered.append((m.start(), m.end()))
    for m in _PEM_PUBLIC.finditer(text):
        covered.append((m.start(), m.end()))

    if on("private_key"):
        for m in _PEM_PRIVATE.finditer(text):
            _add(spans, m.start(), m.end(), "private_key", "pattern:pem_private_key")
    if on("url_credentials"):
        for m in _URL_CREDS.finditer(text):
            if _PLACEHOLDER_FULL.match(m.group(2)):
                continue
            _add(spans, m.start(1), m.end(2), "url_credentials", "pattern:url_credentials")
    if on("jwt"):
        for m in _JWT.finditer(text):
            _add(spans, m.start(), m.end(), "jwt", "pattern:jwt")
    if on("api_key"):
        for name, rx in _API_KEYS:
            for m in rx.finditer(text):
                tok = m.group(0)
                if name in ("openai_key", "proxy_key"):
                    tail = tok.split("-", 1)[-1] if name == "openai_key" else tok[4:]
                    if not re.search(r"\d", tail) or _identifier_like(tail):
                        continue
                _add(spans, m.start(), m.end(), "api_key", "pattern:" + name)
    if on("secret"):
        for name, rx in _SECRET_URLS:
            for m in rx.finditer(text):
                _add(spans, m.start(), m.end(), "secret", "pattern:" + name)
        for m in _HA_WEBHOOK.finditer(text):
            if not _PLACEHOLDER_FULL.match(m.group(1)):
                _add(spans, m.start(1), m.end(1), "secret", "pattern:ha_webhook")
        for m in _BEARER.finditer(text):
            tok = m.group(1)
            if PLACEHOLDER_RE.search(tok) or re.match(r"^[a-z_]+$", tok):
                continue
            _add(spans, m.start(1), m.end(1), "secret", "pattern:bearer")
        for m in _CURL_USER.finditer(text):            # curl -u admin:pw / --user admin:pw
            user, pw = m.group(2), m.group(3)
            if not _PLACEHOLDER_FULL.match(pw) and not _TEMPLATE.search(pw) and pw not in ("$PASS", "-"):
                _add(spans, m.start(3), m.end(3), "secret", "pattern:curl_user")
                if user.lower() not in _GENERIC_IDENTITY and not _PLACEHOLDER_FULL.match(user):
                    _add(spans, m.start(2), m.end(2), "structured", "pattern:curl_user")
        for m in _WORD_SECRET.finditer(text):
            tok = m.group(1).rstrip(".:!?")
            if _password_like(tok):
                _add(spans, m.start(1), m.start(1) + len(tok), "secret", "pattern:password_word")
        for m in _HOME_HOST.finditer(text):
            _add(spans, m.start(), m.end(), "secret", "pattern:home_hostname")
    if on("wifi_psk"):
        for m in _WIFI_QR.finditer(text):
            base = m.start(1)
            for f in _WIFI_FIELD.finditer(m.group(1)):
                if f.group(1) in "PS" and f.group(2) and not _PLACEHOLDER_FULL.match(f.group(2)):
                    kind = "wifi_psk" if f.group(1) == "P" else "structured"
                    _add(spans, base + f.start(2), base + f.end(2), kind, "pattern:wifi_qr")
    if on("email"):
        for m in _EMAIL.finditer(text):
            local, _, domain = m.group(0).partition("@")
            if _EMAIL_SKIP_DOMAIN.search(domain) or local.lower() in _EMAIL_SKIP_LOCAL:
                continue
            if local == "git" and text[m.end():m.end() + 1] == ":":
                continue
            _add(spans, m.start(), m.end(), "email", "pattern:email")
    if on("mac"):
        for m in _MAC.finditer(text):
            v = m.group(0).lower().replace("-", ":")
            if v.startswith("02:00:00:") or set(v.replace(":", "")) in ({"0"}, {"f"}):
                continue
            _add(spans, m.start(), m.end(), "mac", "pattern:mac")
        for m in _MAC_DOTTED.finditer(text):
            if re.search(r"\d", m.group(0)) and re.search(r"[a-fA-F]", m.group(0)):
                _add(spans, m.start(), m.end(), "mac", "pattern:mac")
    if on("ip"):
        for m in _IPV4.finditer(text):
            if _skip_ipv4(text, m):
                continue
            _add(spans, m.start(), m.end(), "ip", "pattern:ipv4")
        for m in _IP_DASHED.finditer(text):               # 85-76-123-45.elisa-mobile.fi, ip-10-0-0-5.ec2...
            first = int(m.group(1).split("-")[0])
            if first not in (0, 127) and first < 224:
                _add(spans, m.start(1), m.end(1), "ip", "pattern:ipv4_dashed")
        for m in _IPV6.finditer(text):
            cand = m.group(0)
            end = m.end()
            while cand and cand[-1] in ":." and not cand.endswith("::"):
                cand = cand[:-1]
                end -= 1
            if end < len(text) and (text[end].isalnum() or text[end] == "_"):
                continue
            if _ipv6_ok(cand):
                _add(spans, m.start(), m.start() + len(cand), "ip", "pattern:ipv6")
    if on("iban"):
        for m in _IBAN.finditer(text):
            hit = _iban_span(m)
            if hit:
                _add(spans, hit[0], hit[1], "iban", "pattern:iban")
    if on("card"):
        for m in _CARD.finditer(text):
            raw = m.group(0)
            digits = re.sub(r"\D", "", raw)
            seps = set(re.findall(r"[ \-]", raw))
            if not 13 <= len(digits) <= 19 or len(seps) > 1 or len(set(digits)) < 2:
                continue
            if _card_prefix_ok(digits) and _luhn(digits):
                _add(spans, m.start(), m.end(), "card", "pattern:card")
    if on("phone"):
        for rx, name in ((_PHONE_INTL, "phone_intl"), (_PHONE_NATIONAL, "phone_national"),
                         (_PHONE_MOBILE_FI, "phone_national"), (_PHONE_US, "phone_us")):
            for m in rx.finditer(text):
                raw = m.group(0).rstrip(" .-")
                digits = re.sub(r"\D", "", raw)
                if name == "phone_intl" and raw.startswith("00"):
                    digits = digits[2:]
                    if not re.search(r"[ \-.]", raw):
                        continue
                if not 8 <= len(digits) <= 15 or len(set(digits)) < 3 or _DATE_LIKE.match(raw):
                    continue
                _add(spans, m.start(), m.start() + len(raw), "phone", "pattern:" + name)
    if on("gps"):
        for m in _GPS_PAIR.finditer(text):
            lat, lon = float(m.group(1)), float(m.group(3))
            if abs(lat) > 90 or abs(lon) > 180 or (abs(lat) < 1 and abs(lon) < 1):
                continue
            # A pair of decimals is a place only when the text says so nearby, or when it is phone-GPS precise.
            precise = len(m.group(2)) >= 6 and len(m.group(4)) >= 6
            if precise or _GPS_CONTEXT.search(text[max(0, m.start() - 60):m.start()]):
                _add(spans, m.start(), m.end(), "gps", "pattern:gps")
        for m in _GPS_DMS.finditer(text):
            _add(spans, m.start(), m.end(), "gps", "pattern:gps_dms")
    if on("serial"):
        for m in _SERIAL.finditer(text):
            v = m.group(1).rstrip("-")
            if re.search(r"\d", v) and not _PLACEHOLDER_FULL.match(v):
                _add(spans, m.start(1), m.start(1) + len(v), "serial", "pattern:serial")
        for m in _ZIGBEE_IEEE.finditer(text):
            _add(spans, m.start(), m.end(), "serial", "pattern:zigbee_ieee")


_WELL_KNOWN_V4 = {"10.0.0.0", "172.16.0.0", "192.168.0.0", "100.64.0.0", "169.254.0.0", "192.0.0.0", "198.18.0.0"}


def _skip_ipv4(text, m):
    v = m.group(0)
    o = [int(x) for x in v.split(".")]
    if o[0] in (0, 127) or o[0] >= 224 or v.startswith(("192.0.2.", "198.51.100.", "203.0.113.")):
        return True
    if o[0] == 255 or v in _WELL_KNOWN_V4 or o[3] == 0:  # netmasks, network addresses (host part 0)
        return True
    before = text[max(0, m.start() - 24):m.start()]
    if _VERSION_BEFORE.search(before.split("\n")[-1]):
        return True
    return False


def _ipv6_ok(cand):
    if cand.count(":") < 2 or _MAC.match(cand):
        return False                                       # MACs (incl. 8-byte Zigbee ids) are the MAC detector's
    try:
        addr = ipaddress.IPv6Address(cand.split("%", 1)[0])
    except ValueError:
        return False
    if addr.is_unspecified or addr.is_loopback or addr in ipaddress.IPv6Network("2001:db8::/32"):
        return False
    groups = [g for g in cand.split("%", 1)[0].split(":") if g]
    if len(groups) < 3 and not (len(groups) == 2 and cand.lower().startswith(("fe80", "fd", "fc"))):
        return False
    value = int(addr)
    inverted = (~value) & ((1 << 128) - 1)
    if value and (inverted & (inverted + 1)) == 0:
        return False                                       # a netmask (ffff:ffff:...:fff0)
    if addr.ipv4_mapped is not None and int(addr.ipv4_mapped) == 0:
        return False
    return True


def _iban_span(m):
    raw = m.group(0)
    compact = raw.replace(" ", "")
    want = _IBAN_LEN.get(compact[:2])
    lengths = [want] if want else list(range(min(len(compact), 34), 14, -1))
    for n in lengths:
        if n and n <= len(compact) and _iban_ok(compact[:n]):
            # map n compact characters back to a span in raw
            count, end = 0, 0
            for i, ch in enumerate(raw):
                if ch != " ":
                    count += 1
                if count == n:
                    end = i + 1
                    break
            if end < len(raw) and raw[end] != " ":
                continue                                  # would cut a group in the middle
            return m.start(), m.start() + end
    return None


# ---------------------------------------------------------------------------------------------------------------
# Structure: values of telling key names
# ---------------------------------------------------------------------------------------------------------------

# name -> kind. SUFFIX names also match `<anything>_<name>` (wifi_password, mqtt_token, alarm_code).
_SUFFIX_KEYS = {
    "password": "secret", "pass": "secret", "passwd": "secret", "pwd": "secret", "passphrase": "secret",
    "passcode": "secret", "secret": "secret", "token": "secret", "api_key": "secret", "apikey": "secret", "access_key": "secret",
    "secret_key": "secret", "private_key": "secret", "client_secret": "secret", "encryption_key": "secret",
    "auth_key": "secret", "webhook_id": "secret", "pin": "secret", "code": "secret",
    "psk": "wifi_psk", "wpa_passphrase": "wifi_psk", "ssid": "structured", "username": "structured",
    "latitude": "gps", "longitude": "gps", "serial_number": "serial", "mac_address": "mac",
}
_EXACT_KEYS = {
    "appid": "secret", "app_key": "secret", "authorization": "secret", "cookie": "secret",
    "x_auth_token": "secret", "elevation": "gps", "altitude": "gps", "lat": "gps",
    "lon": "gps", "lng": "gps", "user": "structured", "login": "structured", "user_name": "structured",
    "external_url": "structured", "internal_url": "structured", "serial": "serial", "sn": "serial", "mac": "mac",
    "bssid": "mac", "wifi_key": "wifi_psk",
}
_NUMERIC_KEYS = {"pin", "code"}           # these only count when the value is a number (alarm code, PIN)
_GENERIC_IDENTITY = {"home", "admin", "administrator", "root", "user", "users", "pi", "guest", "homeassistant",
                     "default", "test", "ubuntu", "mqtt", "me", "myself", "none", "username", "your_username",
                     "<username>", "string", "str", "wifi", "ha", "hass", "nobody", "anonymous", "postgres",
                     "ssid", "your_ssid", "my_ssid", "mosquitto"}
_TYPE_NAMES = {"str", "string", "int", "integer", "number", "float", "bool", "boolean", "bytes", "any", "object",
               "none", "null", "undefined", "secretstr", "char", "text", "varchar", "optional", "required"}
_SKIP_VALUES = {"", "null", "none", "nil", "true", "false", "yes", "no", "on", "off", "~", "undefined", "n/a",
                "redacted", "<redacted>", "[redacted]", "hidden", "changeme?"}

_KEY_SEP = re.compile(r"(?<![\w\-.$])([\"']?)(-{0,2}[A-Za-z_][\w.\-]{0,62}?)\1[ \t]*(=>|:(?![:=])|=(?![=>~]))[ \t]*")
_CLI_FLAG = re.compile(r"(?<![\w\-])--([A-Za-z][\w\-]{1,40})[ \t]+(?![\-])([\"'][^\"'\n]+[\"']|[^\s\"'|;&]+)")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_CODE_REF = re.compile(r"^[A-Za-z_$][\w$]*(?:(?:\.|\?\.|->|::)[A-Za-z_$][\w$]*)+(?:[(\[].*)?$")
_TEMPLATE = re.compile(r"^(?:\{\{|\{%|\$\{|\$\(|%\(|<%|\$[A-Za-z_]\w*$|%[A-Za-z_]\w*%$|<[A-Za-z_ \-]+>$)"
                       r"|%[sdrif]|\{\d*\}")
_TYPING = re.compile(r"^(?:Optional|Union|List|Dict|Set|Tuple|Literal|Annotated|Mapping|Sequence)\[")
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")


def _norm_key(key):
    key = key.lstrip("-")
    return re.sub(r"[.\-\s]+", "_", _CAMEL.sub("_", key)).lower().strip("_")


def _key_kind(norm, extra):
    """(kind, matched name) for a normalised key, or (None, None)."""
    if norm in extra:
        return "secret", norm
    if norm in _EXACT_KEYS:
        return _EXACT_KEYS[norm], norm
    if norm in _SUFFIX_KEYS:
        return _SUFFIX_KEYS[norm], norm
    parts = norm.split("_")
    for i in range(1, len(parts)):
        tail = "_".join(parts[i:])
        if tail in _SUFFIX_KEYS:
            if tail in ("code", "pin") and parts[i - 1] in ("country", "status", "error", "language", "lang",
                                                             "exit", "return", "response", "http", "zip", "post",
                                                             "postal", "area", "gpio", "led", "reset", "data"):
                return None, None
            return _SUFFIX_KEYS[tail], tail
        if tail in extra:
            return "secret", tail
    return None, None


def _read_value(text, p, line_start):
    """Value after a separator at p: (start, end) of the raw value text, or None."""
    n = len(text)
    if p >= n:
        return None
    c = text[p]
    if c in "\"'":
        q, i = c, p + 1
        while i < n:
            ch = text[i]
            if ch == "\\" and q == '"':
                i += 2
                continue
            if ch == q:
                if q == "'" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                return (p + 1, i) if i > p + 1 else None
            if ch == "\n":
                return None
            i += 1
        return None
    if c in "|>{[!&*\n\r#":
        return None
    if line_start:
        e = text.find("\n", p)
        e = n if e < 0 else e
        val = text[p:e]
        cut = re.search(r"\s+#", val)
        if cut:
            val = val[:cut.start()]
        val = val.rstrip().rstrip(",;").rstrip()
        return (p, p + len(val)) if val else None
    m = re.compile(r"[^\s,;&#)}\]\"'<>]+").match(text, p)
    return (p, m.end()) if m else None


def _value_ok(value, kind, name, key_raw, quoted):
    v = value.strip()
    low = v.lower()
    if low in _SKIP_VALUES or len(v) > 2000:
        return False
    if _PLACEHOLDER_FULL.match(v) or _TEMPLATE.search(v):
        return False
    if set(v) <= set("*xX•.-_ ") and len(v) >= 1:
        return False
    if not quoted:
        if _CODE_REF.match(v) or "(" in v or _TYPING.match(v):
            return False
        first = re.split(r"[\s=\[|,;]", low, 1)[0].rstrip("?")
        if first in _TYPE_NAMES or _norm_key(v) == _norm_key(key_raw):
            return False                                   # `password: str = ""`, `password=password`
        if name in ("user", "login") and re.match(r"^[A-Z][A-Za-z0-9]*$", v):
            return False                                   # `user: User` (a class name in code)
    if kind in ("secret", "wifi_psk") and name not in _NUMERIC_KEYS and len(v) < 4:
        return False                                       # too short to matter; replacing it would mangle text
    if name in _NUMERIC_KEYS:
        compact = re.sub(r"[\s\-]", "", v)
        return bool(re.match(r"^[0-9*#]{4,12}$", compact))
    if kind == "gps":
        if not _NUMBER.match(v) or float(v) == 0:
            return False
        if name in ("elevation", "altitude"):
            return len(v.lstrip("-")) >= 3                 # "25" is common text; replacing it everywhere corrupts
        return bool(re.search(r"\.\d{2,}$", v))           # latitude/longitude with real precision
    if kind in ("structured", "mac", "serial"):
        if low in _GENERIC_IDENTITY:
            return False
        if name in ("external_url", "internal_url"):
            host = re.sub(r"^[a-z]+://", "", low).split("/")[0].split(":")[0]
            if host in ("localhost", "127.0.0.1", "homeassistant.local", "homeassistant", "0.0.0.0", ""):
                return False
    return True


_STOP_WORDS = {"the", "a", "an", "to", "for", "of", "with", "is", "are", "be", "this", "that", "used", "use", "if",
               "and", "or", "in", "on", "it", "not", "your", "you", "will", "when", "which"}


def _prose(value):
    """A sentence, not a value: 4+ words with ordinary little words in it ("The password for the account.")."""
    words = value.split()
    if len(words) < 4:
        return False
    return sum(1 for w in words if w.lower().strip(".,:;()\"'") in _STOP_WORDS) >= 1


def _scan_structure(text, s, spans):
    extra = {_norm_key(k) for k in (s.get("extra_secret_keys") or []) if isinstance(k, str) and k.strip()}
    for m in _KEY_SEP.finditer(text):
        key_raw = m.group(2)
        kind, name = _key_kind(_norm_key(key_raw), extra)
        if kind is None or not _on(s, kind):
            continue
        p = m.end()
        line_begin = text.rfind("\n", 0, m.start()) + 1
        prefix = text[line_begin:m.start()]
        line_start = bool(re.match(r"^[ \t]*(?:-[ \t]+)?(?:export[ \t]+)?$", prefix)) and m.group(3) != "=>"
        if prefix.rstrip().endswith(("?", "&")) or text[m.start() - 1:m.start()] in ("?", "&"):
            line_start = False
        fstring = False
        if p + 1 < len(text) and text[p] in "fFrRbBuU" and text[p + 1] in "\"'":
            fstring = text[p] in "fF"                      # Python string prefix: f"...", b'...'
            p += 1
        span = _read_value(text, p, line_start)
        if not span:
            continue
        a, b = span
        quoted = text[p] in "\"'"
        value = text[a:b]
        if fstring and "{" in value:
            continue
        if not quoted and not line_start and re.match(r"^[A-Za-z_]+$", value):
            continue                                       # prose "secret: never", kwargs "password=user"
        if not quoted and line_start and re.search(r"\s=\s", value):
            continue                                       # code: `username: password = None`
        if not quoted and m.group(3) == "=" and (prefix[:1] in (" ", "\t") or re.search(r"[\[\]+]| or | and ", value)):
            continue                                       # indented `x = expression`: code, not INI/.env
        if _prose(value):
            continue
        if name == "authorization" or (kind == "secret" and re.match(r"(?i)^(?:bearer|basic|token)\s+\S", value)):
            sp = re.match(r"(?i)^(?:bearer|basic|token)\s+", value)
            if sp:
                a += sp.end()
                value = text[a:b]
        if not _value_ok(value, kind, name, key_raw, quoted):
            continue
        # trim surrounding blanks inside quotes
        lead = len(value) - len(value.lstrip())
        trail = len(value) - len(value.rstrip())
        a, b = a + lead, b - trail
        if b > a:
            _add(spans, a, b, kind, "structure:" + name)
    for m in _CLI_FLAG.finditer(text):
        kind, name = _key_kind(_norm_key(m.group(1)), extra)
        if kind is None or kind in ("gps", "structured", "mac", "serial") or not _on(s, kind):
            continue
        a, b = m.start(2), m.end(2)
        if text[a] in "\"'":
            a, b = a + 1, b - 1
        value = text[a:b]
        if len(value) < 6 or re.match(r"^[a-z]+$", value):
            continue                                       # `--token to use`: prose, not a value
        if b > a and _value_ok(value, kind, name, m.group(1), text[m.start(2)] in "\"'"):
            _add(spans, a, b, kind, "structure:" + name)


# ---------------------------------------------------------------------------------------------------------------
# Random-looking strings
# ---------------------------------------------------------------------------------------------------------------

def _scan_entropy(text, s, spans, covered):
    min_len = int(s.get("entropy_min_length") or 20)
    for m in _TOKEN.finditer(text):
        a, b = m.start(), m.end()
        tok = m.group(0)
        # trim padding/path edges
        stripped = tok.lstrip("/-_+=")
        a += len(tok) - len(stripped)
        tok = stripped.rstrip("/-_+")
        b = a + len(tok)
        if len(tok) < min_len:
            continue
        if _overlaps(a, b, covered):
            continue
        if _UUID.match(tok) or _ULID.match(tok) or PLACEHOLDER_RE.search(tok) or tok.isdigit():
            continue
        if _identifier_like(tok) or _sequential(tok) or ("/" in tok and _path_like(tok)):
            continue
        has_digit = any(c.isdigit() for c in tok)
        has_alpha = any(c.isalpha() for c in tok)
        if not has_alpha:
            continue
        if _HEX_ONLY.match(tok):
            line_end = text.find("\n", b)
            line = text[max(text.rfind("\n", 0, a) + 1, a - 80):min(b + 80, len(text) if line_end < 0 else line_end)]
            if _HEX_LABEL.search(line.replace(tok, " ")):
                continue
            if not has_digit or _entropy(tok) < 2.8:
                continue
            _add(spans, a, b, "secret", "pattern:high_entropy")
            continue
        mixed_case = any(c.islower() for c in tok) and any(c.isupper() for c in tok)
        if not has_digit and not (mixed_case and len(tok) >= 30):
            continue
        if _entropy(tok) < min(3.5, 0.8 * math.log2(len(tok))):
            continue
        _add(spans, a, b, "secret", "pattern:high_entropy")


def _overlaps(a, b, ranges):
    for x, y in ranges:
        if a < y and x < b:
            return True
    return False


# ---------------------------------------------------------------------------------------------------------------
# scan_text
# ---------------------------------------------------------------------------------------------------------------

def _scan_spans(text, s):
    spans, covered = [], []
    if not text or not isinstance(text, str):
        return spans
    _scan_patterns(text, s, spans, covered)
    if s.get("structure", True):
        _scan_structure(text, s, spans)
    if _on(s, "custom"):
        for word in s.get("extra_words") or []:
            if not isinstance(word, str) or not word.strip():
                continue
            rx = re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(word.strip()) + r"(?![A-Za-z0-9])")
            for m in rx.finditer(text):
                _add(spans, m.start(), m.end(), "custom", "word_list")
    if s.get("entropy", True) and _on(s, "secret"):
        taken = covered + [(a, b) for a, b, _k, _s in spans]
        _scan_entropy(text, s, spans, taken)
    return _resolve(spans)


def _resolve(spans):
    """Drop spans inside another span; for identical spans keep the highest-priority kind; merge partial overlaps."""
    if not spans:
        return []
    spans = sorted(spans, key=lambda x: (x[0], -(x[1] - x[0]), _PRIORITY.get(x[2], 50)))
    out = []
    for sp in spans:
        if out:
            a, b, k, src = out[-1]
            if sp[0] >= a and sp[1] <= b:
                continue                                   # contained (or identical, lower priority)
            if sp[0] < b:                                  # partial overlap: one finding covering both
                best = min((out[-1], sp), key=lambda x: _PRIORITY.get(x[2], 50))
                out[-1] = (a, max(b, sp[1]), best[2], best[3])
                continue
        out.append(sp)
    return out


def scan_text(text, settings=None):
    """Findings in one text: [{"kind", "text", "source"}], one per distinct text (first detector by priority)."""
    s = _settings(settings)
    return _dedupe([(text[a:b], k, src) for a, b, k, src in _scan_spans(text, s)])


def _dedupe(items):
    best = {}
    for txt, kind, src in items:
        if not txt.strip():
            continue
        cur = best.get(txt)
        if cur is None or _PRIORITY.get(kind, 50) < _PRIORITY.get(cur[0], 50):
            best[txt] = (kind, src)
    return [{"kind": k, "text": t, "source": src} for t, (k, src) in best.items()]


# ---------------------------------------------------------------------------------------------------------------
# Walking a request
# ---------------------------------------------------------------------------------------------------------------

_SKIP_KEYS = {"model", "stream", "n", "seed", "temperature", "top_p", "top_k", "min_p", "max_tokens",
              "max_completion_tokens", "presence_penalty", "frequency_penalty", "repetition_penalty", "logit_bias",
              "logprobs", "top_logprobs", "stream_options", "parallel_tool_calls", "reasoning_effort", "role",
              "type", "id", "tool_call_id", "index", "image_url", "input_audio", "file", "image", "audio",
              "cache_control"}


def _map_request(body, fn):
    """Copy of `body` with fn(path, text, light) applied to every string in it (see the module docstring).

    Nothing is left out except base64 `data:` URIs (images, files: images.py handles those). The request's own
    structural fields (`id`, `tool_call_id`, `role`, `type`, `model` ...) are scanned "light" (patterns and key
    names, no random-string check, not given to the gatekeeper), since tool-call ids are random by design. That only
    applies at the request's own level: inside tool-call arguments and `metadata` every string is a full text part
    whatever its key is called (`{"file": {"content": ...}}`, `{"id": "ghp_..."}`). Tool-call arguments are
    JSON-decoded and their strings handled one by one."""

    def walk(obj, path, parent_key=None, structural=True, light=False):
        if isinstance(obj, str):
            if obj.startswith("data:") and ";base64," in obj[:100]:
                return obj
            return fn(path, obj, light)
        if isinstance(obj, list):
            return [walk(v, "%s[%d]" % (path, i), None, structural, light) for i, v in enumerate(obj)]
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                p = "%s.%s" % (path, k) if path else str(k)
                if structural and k == "arguments" and isinstance(v, str) and parent_key in ("function",
                                                                                            "function_call"):
                    out[k] = args(v, p)
                elif structural and path == "" and k == "metadata":
                    out[k] = walk(v, p, k, False)
                elif structural and k in _SKIP_KEYS and isinstance(v, str):
                    out[k] = walk(v, p, k, structural, True)
                else:
                    out[k] = walk(v, p, k, structural, light)
            return out
        return obj

    def args(raw, path):
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return fn(path, raw)
        if not isinstance(decoded, (dict, list, str)):
            return raw
        new = walk(decoded, path, None, False)
        if new == decoded:
            return raw                                     # unchanged: keep the client's exact text
        return json.dumps(new, ensure_ascii=False)

    return walk(body, "")


def _texts(body, with_light=False):
    """[(path, text)] of every text part; with_light=True: [(path, text, light)]."""
    found = []

    def fn(path, text, light):
        found.append((path, text, light) if with_light else (path, text))
        return text

    _map_request(body, fn)
    return found


_AUTH_CONTENT = re.compile(r"\"key\"\s*:\s*\"auth(?:_provider\.homeassistant)?\"")
_GREP_SECRETS = re.compile(r"(?im)^[^\n:]*secrets\.yaml:(?:\d+:)?\s*\w+\s*:\s*\S")
_SECRET_LINE = re.compile(r"^[a-z0-9_]+:[ \t]+(?!!secret)\S")
_PATH_FIELDS = ("path", "file_path", "filePath", "filename", "file", "target_file", "targetFile", "absolute_path",
                "absolutePath", "uri")
_LISTING_PROGRAMS = {"ls", "find", "stat", "test", "wc", "du", "file", "touch", "chmod", "chown", "[", "fd"}
_NAME_OPTIONS = {"-name", "-iname", "-path", "-ipath", "--exclude", "--exclude-from", "--include", "-not", "!"}
_CMD_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
_CMD_WRITES = re.compile(r"(?:>>?|\btee\b(?:\s+-a)?)\s*\S*secrets\.yaml|\bsed\s+-i\b.*secrets\.yaml")
_WRITE_KEYS = ("content", "new_string", "newString", "old_string", "oldString", "patch", "diff", "edits",
               "new_str", "old_str", "file_text")


def _sensitive_path(path):
    """secrets.yaml (by file name) or a Home Assistant .storage/auth* file."""
    p = path.strip().strip("\"'")
    base = re.split(r"[\\/]", p)[-1].lower()
    return base == "secrets.yaml" or bool(re.search(r"(?i)(?:^|[\\/])\.storage[\\/]+auth[\w.]*$", p))


def _command_touches(cmd):
    """True when a shell command names secrets.yaml / .storage/auth* as a file argument (cat, grep, cp, ...), not
    when it only lists or excludes it (ls, find -name, --exclude=)."""
    for part in _CMD_SPLIT.split(cmd):
        try:
            tokens = shlex.split(part)
        except ValueError:
            tokens = part.split()
        if not tokens:
            continue
        prog = re.split(r"[\\/]", tokens[0])[-1]
        if prog in ("sudo", "env") and len(tokens) > 1:
            tokens = tokens[1:]
            prog = re.split(r"[\\/]", tokens[0])[-1]
        if prog in _LISTING_PROGRAMS:
            continue
        for i, tok in enumerate(tokens[1:], 1):
            if tok.startswith("-") or tokens[i - 1] in _NAME_OPTIONS:
                continue
            if _sensitive_path(tok.lstrip("<>")):
                return True
    return False


def _call_touches(raw):
    """(reads or writes a sensitive file, the call's own arguments carry its content) for tool-call arguments."""
    try:
        args = json.loads(raw)
    except (ValueError, TypeError):
        return False, False
    if not isinstance(args, dict):
        return False, False
    by_path = any(isinstance(args.get(k), str) and _sensitive_path(args[k]) for k in _PATH_FIELDS)
    paths = args.get("paths")
    if isinstance(paths, list):
        by_path = by_path or any(isinstance(x, str) and _sensitive_path(x) for x in paths)
    cmd = args.get("command") if isinstance(args.get("command"), str) else args.get("cmd")
    by_cmd = isinstance(cmd, str) and _command_touches(cmd)
    writes = (by_path and any(k in args for k in _WRITE_KEYS)) or (by_cmd and bool(_CMD_WRITES.search(cmd)))
    return by_path or by_cmd, writes


def _shows_secrets_yaml(text):
    """grep output from secrets.yaml, or a header line ending in secrets.yaml directly followed by its
    `name: value` lines. A sentence that only mentions the file does not count."""
    if _GREP_SECRETS.search(text):
        return True
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if "secrets.yaml" not in line:
            continue
        head = line.strip().rstrip(":").strip(" \t`\"'*#=<>")
        if not head.lower().endswith("secrets.yaml"):
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].strip().startswith("```"):
            j += 1
        if j < len(lines) and _SECRET_LINE.match(lines[j]):
            return True
    return False


def _shows_auth_file(text):
    return bool(_AUTH_CONTENT.search(text)) or ('"refresh_tokens"' in text and '"jwt_key"' in text)


def _keep_local_reasons(body, s, texts):
    reasons = []
    if s.get("keep_local_private_keys", True) and _on(s, "private_key"):
        for path, text in texts:
            if "PRIVATE KEY" in text and _PEM_PRIVATE.search(text):
                reasons.append("private key in %s" % path)
    if not s.get("keep_local_ha_secrets", True):
        return reasons
    msgs = body.get("messages") if isinstance(body, dict) else None
    calls = {}
    for i, msg in enumerate(msgs if isinstance(msgs, list) else []):
        if not isinstance(msg, dict):
            continue
        for j, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") if isinstance(tc, dict) else None
            raw = fn.get("arguments") if isinstance(fn, dict) else None
            if not isinstance(raw, str):
                continue
            sensitive, writes = _call_touches(raw)
            if tc.get("id"):
                calls[tc["id"]] = (sensitive, fn.get("name"))
            if writes:
                reasons.append("Home Assistant secrets/auth file written in messages[%d].tool_calls[%d]" % (i, j))
        if msg.get("role") == "tool" and calls.get(msg.get("tool_call_id"), (False,))[0]:
            reasons.append("Home Assistant secrets/auth file content in messages[%d] (result of %s)"
                           % (i, calls[msg.get("tool_call_id")][1] or "a tool call"))
    for path, text in texts:
        if "secrets.yaml" in text and _shows_secrets_yaml(text):
            reasons.append("Home Assistant secrets.yaml content in %s" % path)
        elif ('"key"' in text or "jwt_key" in text) and _shows_auth_file(text):
            reasons.append("Home Assistant .storage/auth content in %s" % path)
    seen, out = set(), []
    for r in reasons:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def scan_request(body, settings=None):
    """Scan every text part of an OpenAI chat request.

    Returns {"findings": [Finding], "verdict": "send" | "anonymise" | "keep_local", "reasons": [str],
    "parts": number of text parts scanned, "texts": [(path, text)] for the model gatekeeper}."""
    s = _settings(settings)
    parts = _texts(body if isinstance(body, dict) else {}, with_light=True)
    texts = [(p, t) for p, t, _light in parts]
    light_s = dict(s, entropy=False)
    items = []
    for _path, text, light in parts:
        for a, b, kind, src in _scan_spans(text, light_s if light else s):
            items.append((text[a:b], kind, src))
    findings = _dedupe(items)
    reasons = _keep_local_reasons(body if isinstance(body, dict) else {}, s, texts)
    if reasons:
        verdict = "keep_local"
    elif findings:
        verdict = "anonymise"
    else:
        verdict = "send"
    if findings and not reasons:
        counts = {}
        for f in findings:
            counts[f["kind"]] = counts.get(f["kind"], 0) + 1
        reasons = ["found " + ", ".join("%d %s" % (n, k) for k, n in sorted(counts.items()))]
    gate = [(p, t) for p, t, light in parts if not light and len(t.strip()) >= 3 and re.search(r"[A-Za-z]", t)]
    return {"findings": findings, "verdict": verdict, "reasons": reasons, "parts": len(texts), "texts": gate}


# ---------------------------------------------------------------------------------------------------------------
# Replacing
# ---------------------------------------------------------------------------------------------------------------

def _alt(text, ci):
    body = re.escape(text)
    if ci:
        body = "(?i:" + body + ")"
    left = "(?<![A-Za-z0-9])" if text[:1].isalnum() else ""
    right = "(?![A-Za-z0-9])" if text[-1:].isalnum() else ""
    return left + body + right


def anonymise_request(body, session, findings, settings=None):
    """A copy of `body` with every finding replaced by its placeholder from `session` (vault.Session), longest
    first, as whole tokens, in every text part. Gatekeeper/word-list kinds (person, address, custom) are replaced in
    any letter case; inside identifiers they get the lower-case form (light.person_1_room).

    Returns (new_body, {"verdict", "counts": {kind: distinct values replaced}, "replaced": occurrences}).
    `body` is not changed."""
    exact, folded = {}, {}
    for f in findings or []:
        t, k = f.get("text"), f.get("kind") or "secret"
        if not isinstance(t, str) or not t.strip():
            continue
        if k in CASE_INSENSITIVE_KINDS:
            folded.setdefault(t.casefold(), k)
        else:
            exact.setdefault(t, k)
    entries = [(t, k, False) for t, k in exact.items()] + [(t, k, True) for t, k in folded.items()]
    entries.sort(key=lambda e: -len(e[0]))
    stats = {"replaced": 0, "values": {}}
    if not entries:
        return copy.deepcopy(body), {"verdict": "send", "counts": {}, "replaced": 0}

    all_text = [t for _p, t in _texts(body)]
    cache = {}

    def kind_of(matched):
        k = exact.get(matched)
        return k if k is not None else folded.get(matched.casefold(), "secret")

    def fn(_path, text, _light=False):
        low = None
        present = []
        for t, k, ci in entries:
            if ci:
                if low is None:
                    low = text.casefold()
                if t in low:
                    present.append((t, k, ci))
            elif t in text:
                present.append((t, k, ci))
        if not present:
            return text
        key = tuple((t, ci) for t, _k, ci in present)
        rx = cache.get(key)
        if rx is None:
            rx = cache[key] = re.compile("|".join(_alt(t, ci) for t, _k, ci in present))

        def repl(m):
            matched = m.group(0)
            kind = kind_of(matched)
            ctx = text[max(0, m.start() - 1):m.end() + 1]
            ph = session.placeholder_for(matched, kind, ctx)
            stats["replaced"] += 1
            stats["values"].setdefault(kind, set()).add(matched)
            return ph

        return rx.sub(repl, text)

    batch = getattr(session, "batch", None)
    if batch is not None:
        with batch():                              # holds the session: no other request's reservation in between
            session.reserve_existing(all_text)
            new_body = _map_request(body, fn)
    else:
        session.reserve_existing(all_text)
        new_body = _map_request(body, fn)
    new_body = copy.deepcopy(new_body)
    counts = {k: len(v) for k, v in stats["values"].items()}
    verdict = "keep_local" if "private_key" in counts else ("anonymise" if stats["replaced"] else "send")
    return new_body, {"verdict": verdict, "counts": counts, "replaced": stats["replaced"]}


def final_check(body, settings=None, session=None):
    """One more scan of the OUTGOING (already anonymised) body. Placeholders and the vault's stand-in ranges are
    never reported (by shape); with `session`, anything it issued is skipped too. Any finding left means the
    request must be kept local. Also reports keep_local reasons (as kind "structured" findings, source
    "keep_local:<reason>")."""
    result = scan_request(body, settings)
    out = []
    for f in result["findings"]:
        if session is not None and session.is_issued(f["text"]):
            continue
        out.append(f)
    if result["verdict"] == "keep_local":
        for r in result["reasons"]:
            out.append({"kind": "structured", "text": "", "source": "keep_local:" + r})
    return out
