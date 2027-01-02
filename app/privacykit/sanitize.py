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

Standard library only. Thread-safe.
"""
import base64
import collections
import copy
import hashlib
import ipaddress
import html
import json
import math
import re
import shlex
import threading
import unicodedata
import urllib.parse

from . import names
from . import personal
from . import smarthome
from . import spelled
from . import telling

KINDS = ("secret", "ip", "mac", "email", "phone", "url_credentials", "jwt", "api_key", "private_key", "card",
         "iban", "serial", "gps", "wifi_psk", "person", "address", "custom", "structured")

DEFAULT_SETTINGS = {
    "kinds": {k: True for k in KINDS},   # detector on/off per kind of finding
    "structure": True,                   # key-name based detection (YAML/JSON/INI ...)
    "entropy": True,                     # long random-looking strings
    "entropy_min_length": 20,
    "extra_words": [],                   # always hidden (e.g. family names), whole words, any case
    "extra_secret_keys": [],             # more key names whose values are secrets
    "protect_links": True,               # real values aren't put back into web addresses nobody mentioned (links.py)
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
# Each piece has only one way to end. With several, a word of 60 letters and a capital at its end took longer than anybody lives.
_WORDLIKE = re.compile(r"^(?:[A-Z]?[a-z]{2,}(?![a-z])|[A-Z]{2,}(?:(?![A-Za-z])|(?=[A-Z][a-z]))|\d+(?!\d))+$")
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
# Only the lines of the block itself: what stands after a certificate that was cut off is text like any other.
_PEM_PUBLIC = re.compile(r"-----BEGIN (?:CERTIFICATE|PUBLIC KEY|RSA PUBLIC KEY|CERTIFICATE REQUEST|PGP PUBLIC KEY "
                         r"BLOCK)-----(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]{40,80}(?=\s|\Z))*"
                         r"(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]{1,80}[ \t]*\r?\n[ \t]*-----END [A-Z ]+-----)?")
_DATA_URI_ANY = re.compile(r"data:([\w/+.\-]*)(?:;[\w=\-]+)*;base64,([A-Za-z0-9+/=_\-]+)")

_URL_CREDS = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,20}://([^\s:/@\"'<>]{0,128}):([^\s/@\"'<>]{1,256})@")
# A password with an unescaped "/" (postgres://bob:a/b@db). Not `http://host:80/path@x`: that starts like a port.
_URL_CREDS_SLASH = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,20}://([^\s:/@\"'<>]{1,128}):(?!\d{1,5}/)([^\s@\"'<>]{1,256})@(?=[\w\[])")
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
_API_KEYS += [(_n, re.compile(_p)) for _n, _p in (
    ("start_of_a_key", r"\b(?:AIza|gh[pousr]_|github_pat_|glpat-|hf_|sk-ant-|[srp]k_(?:live|test)_|xox[abprs]-|npm_|pypi-|dckr_pat_)(?=[\w\-]*\d)[A-Za-z0-9_\-]{8,}"),
    ("npm_token", r"\bnpm_[A-Za-z0-9]{30,}\b"), ("pypi_token", r"\bpypi-[A-Za-z0-9_\-]{30,}"),
    ("sendgrid_key", r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"),
    ("digitalocean_token", r"\bdo[opr]_v1_[a-f0-9]{40,}\b"), ("slack_app_token", r"\bxapp-[A-Za-z0-9\-]{20,}"),
    ("shopify_token", r"\bshp(?:at|ca|pa|ss)_[A-Fa-f0-9]{32}\b"), ("gitlab_runner", r"\bgl(?:rt|dt|ptt|soat)-[A-Za-z0-9_\-]{20,}"),
    ("atlassian_token", r"\bATATT3[A-Za-z0-9_\-=]{30,}"), ("vault_token", r"\bhv[sb]\.[A-Za-z0-9_\-]{20,}"),
    ("tailscale_key", r"\btskey-[a-z]+-[A-Za-z0-9\-]{10,}"), ("google_oauth", r"\bGOCSPX-[A-Za-z0-9_\-]{20,}"),
    ("google_access", r"\bya29\.[A-Za-z0-9_\-]{20,}"), ("docker_pat", r"\bdckr_pat_[A-Za-z0-9_\-]{20,}"),
    ("groq_key", r"\bgsk_[A-Za-z0-9]{30,}\b"), ("xai_key", r"\bxai-[A-Za-z0-9]{30,}\b"),
    ("nvidia_key", r"\bnvapi-[A-Za-z0-9_\-]{30,}"), ("linear_key", r"\blin_api_[A-Za-z0-9]{30,}\b"),
    ("ntfy_token", r"\btk_[a-z0-9]{29}\b"), ("age_key", r"\bAGE-SECRET-KEY-1[0-9A-Z]{40,}\b"))]
_SECRET_URLS = [
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]+")),
    ("discord_webhook", re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+")),
]
_HA_WEBHOOK = re.compile(r"/api/webhook/([A-Za-z0-9_\-]{6,})")
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+((?<!sic )(?=[^\s]*\d)[A-Za-z0-9._~+/\-]{8,}=*|[A-Za-z0-9._~+/\-]{16,}=*)")
_CURL_USER = re.compile(r"(?<![\w\-])(?:-u|--user|--proxy-user)(?:[ \t]+|=)([\"']?)([^\s:\"']{1,64}):([^\s\"']{1,128})\1")
# `password Sunflower77`, `the password is Sunflower77`: a key word, no separator, then a password-like token.
_WORD_SECRET = re.compile(r"(?i)\b(?:password|passwd|passphrase|pwd|psk|wifi key|pin code)[ \t]+(?:(?:is|was|=|:)[ \t]+)?"
                          r"([^\s\"'`<>()\[\]{},;]{6,64})")
_CMD_PASSWORDS = [
    re.compile(r"\bsshpass[ \t]+-p[ \t]*[\"']?([^\s\"']{3,128})"),
    re.compile(r"\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^\n|;&]{0,200}?[ \t]-p[\"']?([^\s\"']{3,128})"),
    re.compile(r"\bredis-cli\b[^\n|;&]{0,200}?[ \t]-a[ \t]+[\"']?([^\s\"']{3,128})"),
    re.compile(r"\bmosquitto_(?:pub|sub|rr)\b[^\n|;&]{0,300}?[ \t]-P[ \t]+[\"']?([^\s\"']{3,128})"),
    re.compile(r"\bsmbclient\b[^\n|;&]{0,200}?-U[ \t]*[\"']?[^\s%\"']{1,64}%([^\s\"']{3,128})"),
    re.compile(r"\bldap(?:search|modify|add|passwd)\b[^\n|;&]{0,300}?[ \t]-w[ \t]+[\"']?([^\s\"']{3,128})"),
]
_BASIC_SHORT = re.compile(r"(?i)\bbasic[ \t]+([A-Za-z0-9+/]{6,}={0,2})")
# "the gate code is 4471", "PIN: 4471", "ovikoodi on 4471"
_PIN_WORD = re.compile(r"(?i)(?:\b([a-z]+)[ \t]+)?\b(?:[a-zåäö]*koodi|pin(?:[ \t]+code)?|pin-?koodi|code|passcode|combination)"
                       r"(?:[ \t]+for[ \t]+(?:the[ \t]+)?[a-z]+)?[ \t]*(?:is|was|on|=|:)[ \t]*[\"']?(\d{4,8})(?![\w.]\d|\d)"
                       r"(?![ \t]+(?:lines?|tests?|files?|bytes?|characters?|chars|tokens?|words?|pages?|items?|rows?|times|points?|of|out)\b)")
_NOT_A_PIN = frozenset("""status error exit return response http https zip post postal area country language lang reset
    data led gpio product item bar qr source result event fault trouble dial currency unicode ascii key char color
    colour version order tracking product promo promotion discount coupon article voucher ref reference region course module sort dress source model
    part stock style game cheat section invoice sku hs tax diagnosis icd swift bic iata icao airport station class exception op byte scan opcode ascii char""".split())
_HETU = re.compile(r"(?<![\w\-+])(\d{2})(\d{2})(\d{2})[-+A-FU-Y](\d{3})([0-9A-FHJ-NPR-Y])(?![\w\-])")
_HETU_CHECK = "0123456789ABCDEFHJKLMNPRSTUVWXY"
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
_HOST_BEFORE = re.compile(r"(?i)\b(?:host|server|srv|node|ip|client|gw|gateway|router|firewall|nas|peer|from|to)[\-_/]$")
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

_WIFI_QR = re.compile(r"WIFI:((?:[A-Za-z]:(?:\\.|[^;\\]){0,600};){1,12});?")
_WIFI_FIELD = re.compile(r"([A-Za-z]):((?:\\.|[^;\\]){0,600});")

_SERIAL = re.compile(r"(?i)\b(?:serial(?:[ _\-]?(?:no|nr|number|num))?|s/n|sn)(?:\s*[:=#]|[ ](?=SN\d)|[ ](?:is|was)[ ]|(?<=number)[ ])\s*[\"']?"
                     r"([A-Za-z0-9][A-Za-z0-9\-]{4,40})")
_ZIGBEE_IEEE = re.compile(r"(?<![\w])0x[0-9a-fA-F]{16}(?![0-9a-fA-F])")

_TOKEN = re.compile(r"[A-Za-z0-9+/_\-]{20,}={0,2}")
_ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_ONLY = re.compile(r"^[0-9a-fA-F]+$")
_HEX_LABEL = re.compile(r"(?i)(?:\b(?:commit|sha\d*(?:sum)?|hash|digest|checksum|rev|revision|ref|integrity|etag|md5(?:sum)?|merge|"
                        r"(?:cache|primary|foreign|partition|sort|object)[ _\-]key|"
                        r"parent|tree|object|blob|device_id|deviceid|entity_id|config_entry(?:_id)?|entry_id|"
                        r"unique_id|area_id|context_id|user_id|parent_id|id|uuid|guid|nonce|salt|tx|txid|block)"
                        r"\b|[@/]sha\d+:|\bsha\d+[-:])")


# A word that says "key" beats the harmless label of a random string or UUID in the same sentence, unless it is another sort
# of key, or the sentence goes on about a commit.
_KEY_TELLS = re.compile(r"(?i)(?<![\w\-])(?!(?:public|primary|foreign|cache|partition|idempotency|sort|dict|dictionary|hash|unique|object|storage|row|lookup|index)[ _\-]?keys?\b)"
                        r"(?:[a-z]+[ _\-])?(?:(api|access|secret|private|client|auth\w*|encryption|signing|account|service|master|licen[cs]e|bot|bearer|session|app|product|activation|webhook)[ _\-]?)?"
                        r"(key|secret|token|password|passwd|credential)s?\b(?![ _\-]?(?:id|name|hash)\b)([^\n.!?]{0,60}?)[\"'`(\[]*"
                        r"(?<![0-9A-Za-z/\-])([0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}|[0-9a-fA-F]{20,128})(?![0-9A-Za-z\-])")
_NOT_ABOUT_KEYS = re.compile(r"(?i)\b(?:commit|sha\d*|hash|digest|checksum|revision|rev|etag|md5|merge|tree|blob|entity|device|area|entry|row|user|request|trace|page|issue|ticket)\b")
_NOT_KEYS_BEFORE = re.compile(r"(?i)(?:public|primary|foreign|cache|partition|idempotency|sort|hash|unique|object|storage|row|lookup|index)[ _\-]$")
_LINK_SECRET = re.compile(r"(?i)[?&;](?:auth\w*|sig|signature|key|k|sid|session\w*|ticket|otp|secret|access|credential\w*|jwt|code|state|nonce|magic|invite|share|st)=([^&#\s\"'<>\\]{6,512})")
_PACKED_LOGIN = re.compile(r"(?<![\w+/=])(?=[A-Za-z+/]*\d|[a-z]*[A-Z])(?:[A-Za-z0-9+/]{4}){3,40}(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?(?![\w+/=])")
_CRYPT = re.compile(r"\$(?:2[abxy]?\$\d\d\$[./A-Za-z0-9]{31,53}|(?:1|5|6|7|y|gy|argon2\w*|scrypt|pbkdf2[\w\-]*)\$[^\s:\"'`]{10,200})")
_IP_NUMBER = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,10}://(?:[^\s/@]{0,100}@)?(\d{8,10}|0x[0-9a-f]{8})(?=[:/?#\s\"'`)>]|$)")


def _packed_text(tok):
    """True for hex that is readable text when unpacked."""
    if len(tok) % 2 or len(tok) < 16:
        return False
    raw = bytes.fromhex(tok)
    return all(32 <= c < 127 for c in raw) and any(65 <= c < 123 for c in raw)


# --- harmless things that look like something else
_ABOUT_VERSIONS = re.compile(r"(?i)\b(?:version|bump\w*|upgrad\w+|downgrad\w+)\b(?:[^\n.;]|\.(?=\d)){0,40}?(?:\b(?:to|from|and|is|was)|->|→|:)[ \t]*[\"'`]?$")
_A_NUMBER_OF = re.compile(r"(?i)\b(?:sku|item|part|article|art|model|ref|reference|order|invoice|batch|ean|upc|isbn|product|version|rev|case|ticket|issue|bug|rfc|iso|din|lot|cat|catalogue?)\.?"
                          r"[ \t]*(?:no|nr|number|code|id)?[.:#]?[ \t]*$")
_MAGIC = re.compile(r"(?i)dead(?:beef|c0de|babe|10cc)|cafe(?:babe|d00d|f00d)|feed(?:face|facf)|baad?f00d|0badc0de|8badf00d|0123456789abcdef|fedcba98|([0-9a-f])\1{9}")
_ROLE_MAIL = re.compile(r"(?i)^(?:support|info|help|sales|contact|security|abuse|hello|press|privacy|legal|billing|jobs|careers|team|feedback|copyright|dmca|opensource|webmaster|postmaster)@"
                        r"(?:[\w\-]+\.)*(?:github|gitlab|google|microsoft|apple|amazon|anthropic|openai|docker|python|debian|ubuntu|mozilla|npmjs|cloudflare|stripe|slack|atlassian|redhat|oracle|ibm|"
                        r"home-assistant|nabucasa|esphome|jetbrains|deepseek|openrouter|huggingface)\.(?:com|org|io|net|ai|co|dev)$")
_IN_A_PLOT = re.compile(r"(?i)\b(?:plot|chart|graph|axis|axes|pixels?|px|canvas|screen|matrix|vector|origin|x|y|slope|pixel|figure|svg|grid|curve|polygon|unit square)\b")


def _add(spans, start, end, kind, source):
    spans.append((start, end, kind, source))


def _scan_patterns(text, s, spans, covered):
    on = lambda k: _on(s, k)  # noqa: E731

    # Areas that are never scanned for random strings: public certificates.
    for m in _PEM_PUBLIC.finditer(text):
        covered.append((m.start(), m.end()))

    if on("private_key"):
        for m in _PEM_PRIVATE.finditer(text):
            _add(spans, m.start(), m.end(), "private_key", "pattern:pem_private_key")
    if on("url_credentials"):
        for m in _URL_CREDS.finditer(text):
            if _PLACEHOLDER_FULL.match(m.group(2)):
                continue
            _add(spans, m.start(1) if m.group(1) else m.start(2), m.end(2), "url_credentials",
                 "pattern:url_credentials")
        for m in _URL_CREDS_SLASH.finditer(text):
            if "/" in m.group(2) and not PLACEHOLDER_RE.search(m.group(2)):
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
            if _password_like(tok) and not telling.TECHNICAL.match(tok):
                _add(spans, m.start(1), m.start(1) + len(tok), "secret", "pattern:password_word")
        for a, b, source in telling.find(text, lambda w: _password_like(w) and not _TECH_WORD.match(w)):
            if b > a and not PLACEHOLDER_RE.search(text[a:b]) and not _STANDIN.match(text[a:b]):
                _add(spans, a, b, "secret", source)
        for rx in _CMD_PASSWORDS:
            for m in rx.finditer(text):
                if not _PLACEHOLDER_FULL.match(m.group(1)) and not _TEMPLATE.search(m.group(1)) and m.group(1)[0] != "$":
                    _add(spans, m.start(1), m.end(1), "secret", "pattern:command_password")
        for m in _BASIC_SHORT.finditer(text):
            if ":" in (_b64_text(m.group(1)) or ""):
                _add(spans, m.start(1), m.end(1), "secret", "pattern:basic_auth")
        for m in _PIN_WORD.finditer(text):
            if (m.group(1) or "").lower() not in _NOT_A_PIN and not telling.counted(text, m.end(2)):
                _add(spans, m.start(2), m.end(2), "secret", "pattern:pin_word")
        for m in _HETU.finditer(text):
            if 1 <= int(m.group(1)) <= 31 and 1 <= int(m.group(2)) <= 12 and \
                    _HETU_CHECK[int(m.group(1) + m.group(2) + m.group(3) + m.group(4)) % 31] == m.group(5):
                _add(spans, m.start(), m.end(), "secret", "pattern:identity_code")
        for a, b in spelled.find(text):
            if not PLACEHOLDER_RE.search(text[a:b]):
                _add(spans, a, b, "secret", "pattern:spelled_out")
        for m in _KEY_TELLS.finditer(text):
            sort, word, between, tok = m.group(1), m.group(2).lower(), m.group(3), m.group(4)
            if _NOT_ABOUT_KEYS.search(between) or _NOT_KEYS_BEFORE.search(text[max(0, m.start(2) - 14):m.start(2)]) or \
                    len(tok) < 32 and not sort and word == "key" or "-" in tok and not sort and word == "key" or set(tok) <= set("0-"):
                continue
            _add(spans, m.start(4), m.end(4), "secret", "pattern:key_in_sentence")
        for m in _LINK_SECRET.finditer(text):
            v = urllib.parse.unquote(m.group(1))
            mixed = re.search(r"\d", v) and re.search(r"[A-Z]", v) and re.search(r"[a-z]", v) or len(v) >= 16 and re.search(r"\d", v) and re.search(r"[A-Za-z]", v)
            if mixed and not PLACEHOLDER_RE.search(v) and not _TEMPLATE.search(v) and not _identifier_like(v) and not _TECH_WORD.match(v):
                _add(spans, m.start(1), m.end(1), "secret", "pattern:link_parameter")
        for m in _PACKED_LOGIN.finditer(text):
            if re.fullmatch(r"[\w.@\-]{2,64}:\S{4,}", _b64_text(m.group(0)) or ""):
                _add(spans, m.start(), m.end(), "secret", "pattern:packed_login")
        for m in _CRYPT.finditer(text):
            _add(spans, m.start(), m.end(), "secret", "pattern:password_hash")
        for m in _DATA_URI_ANY.finditer(text):         # text or a picture packed in a text: nobody looked at it, and
            if not PLACEHOLDER_RE.fullmatch(m.group(2)):   # a picture of 150 bytes can hold a Wi-Fi code
                _add(spans, m.start(2), m.end(2), "secret", "pattern:data_uri")
        for m in _HOME_HOST.finditer(text):
            _add(spans, m.start(), m.end(), "secret", "pattern:home_hostname")
    for a, b, kind, source in personal.find(text):
        if on(kind) and not PLACEHOLDER_RE.search(text[a:b]) and not _STANDIN.match(text[a:b]) and \
                not (kind == "structured" and text[a:b].lower() in _GENERIC_IDENTITY):
            _add(spans, a, b, kind, source)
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
            if _ROLE_MAIL.match(m.group(0)):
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
            about = _ABOUT_VERSIONS.search(text[max(0, m.start() - 48):m.start()])
            if about and int(m.group(0).split(".")[0]) <= 40 and not ipaddress.ip_address(m.group(0)).is_private and \
                    not re.search(r"(?i)server|host|router|machine|firewall|node|vps|\bip\b|address|gateway|nas\b", about.group(0)):
                continue
            _add(spans, m.start(), m.end(), "ip", "pattern:ipv4")
        for m in _IP_NUMBER.finditer(text):               # http://3232235777/ is 192.168.1.1
            if 0x01000000 <= int(m.group(1), 0) < 0xE0000000 and int(m.group(1), 0) >> 24 != 127:
                _add(spans, m.start(1), m.end(1), "ip", "pattern:ipv4_number")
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
        for start, raw in [(m.start(), m.group(0)) for m in _IBAN.finditer(text)] + personal.lower_ibans(text):
            hit = _iban_span(start, raw)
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
                if name != "phone_intl" and (personal.SERVICE.match(raw) or _A_NUMBER_OF.search(text[max(0, m.start() - 30):m.start()])):
                    continue
                _add(spans, m.start(), m.start() + len(raw), "phone", "pattern:" + name)
    if on("gps"):
        for m in _GPS_PAIR.finditer(text):
            lat, lon = float(m.group(1)), float(m.group(3))
            if abs(lat) > 90 or abs(lon) > 180 or (abs(lat) < 1 and abs(lon) < 1):
                continue
            # A pair of decimals is a place only when the text says so nearby, or when it is phone-GPS precise.
            if _IN_A_PLOT.search(text[max(0, m.start() - 30):m.start()] + " | " + text[m.end():m.end() + 30]) and \
                    not re.search(r"(?i)\b(?:home|house|gps|lat|address|live)", text[max(0, m.start() - 60):m.start()]):
                continue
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
            if _MAGIC.search(m.group(0)) or re.match(r"(?i)0x(?:0000|ffff)", m.group(0)):      # 0x00007ffff7e4c8a0: a place in memory
                continue
            _add(spans, m.start(), m.end(), "serial", "pattern:zigbee_ieee")


_WELL_KNOWN_V4 = {"10.0.0.0", "172.16.0.0", "192.168.0.0", "100.64.0.0", "169.254.0.0", "192.0.0.0", "198.18.0.0"}


def _skip_ipv4(text, m):
    v = m.group(0)
    o = [int(x) for x in v.split(".")]
    if o[0] in (0, 127) or o[0] >= 224 or v.startswith(("192.0.2.", "198.51.100.", "203.0.113.")):
        return True
    if o[0] == 255 or v in _WELL_KNOWN_V4 or o[3] == 0:  # netmasks, network addresses (host part 0)
        return True
    before = text[max(0, m.start() - 24):m.start()].split("\n")[-1]
    if not _VERSION_BEFORE.search(before):
        return False
    # "fw 192.168.1.1", "host-192.168.1.5": private ranges that no version number looks like, or a host's name.
    if (o[0] == 192 and o[1] == 168) or (o[0] == 172 and 16 <= o[1] <= 31):
        return False
    return not _HOST_BEFORE.search(before)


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


def _iban_span(start, raw):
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
            return start, start + end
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
    "pw": "secret", "pswd": "secret", "credential": "secret", "credentials": "secret", "account_key": "secret",
    "shared_key": "secret", "master_key": "secret", "signing_key": "secret", "license_key": "secret",
    "recovery_key": "secret", "network_key": "secret", "session_key": "secret", "install_code": "secret",
    "recovery_code": "secret", "recovery_codes": "secret", "backup_codes": "secret", "otp": "secret",
    "mnemonic": "secret", "seed_phrase": "secret", "recovery_phrase": "secret", "ssn": "secret",
    "social_security_number": "secret", "passport_number": "secret", "national_id": "secret",
    "henkilotunnus": "secret", "hetu": "secret", "set_cookie": "secret", "session_id": "secret",
    "connection_string": "secret",
    # the same words in other languages (accents are folded by _norm_key)
    "salasana": "secret", "tunnussana": "secret", "salasanat": "secret", "passwort": "secret", "kennwort": "secret",
    "losenord": "secret", "passord": "secret", "adgangskode": "secret", "wachtwoord": "secret",
    "contrasena": "secret", "contrasenya": "secret", "mot_de_passe": "secret", "motdepasse": "secret",
    "senha": "secret", "haslo": "secret", "hasło": "secret", "heslo": "secret", "parola": "secret", "jelszo": "secret",
    "parool": "secret", "пароль": "secret", "κωδικος": "secret", "كلمة_المرور": "secret", "密码": "secret",
    "密碼": "secret", "パスワード": "secret", "비밀번호": "secret", "kayttajatunnus": "structured",
    "benutzername": "structured", "anvandarnamn": "structured",
}
# Written together: PGPASSWORD, authtoken, clientsecret.
_GLUED_KEYS = re.compile(r"(?:password|passwd|passphrase|passwort|salasana|apikey|secretkey|accesskey|authtoken|"
                         r"accesstoken|bottoken|clientsecret|usertoken|apitoken)$")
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
                "redacted", "<redacted>", "[redacted]", "hidden", "changeme?", "include", "omit", "same-origin",
                "required", "optional", "enabled", "disabled", "bearer", "basic"}

_KEY_SEP = re.compile(r"(?<![\w\-.$])([\"']?)(-{0,2}[^\W\d][\w.\-]{0,62}?)\1[ \t]*(=>|:(?![:=])|=(?![=>~]))[ \t]*")
_CLI_FLAG = re.compile(r"(?<![\w\-])--([A-Za-z][\w\-]{1,40})[ \t]+(?![\-])([\"'][^\"'\n]+[\"']|[^\s\"'|;&]+)")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_CODE_REF = re.compile(r"^[A-Za-z_$][\w$]*(?:(?:\.|\?\.|->|::)[A-Za-z_$][\w$]*)+(?:[(\[].*)?$")
_TEMPLATE = re.compile(r"^(?:\{\{|\{%|\$\{|\$\(|%\(|<%|\$[A-Za-z_]\w*$|%[A-Za-z_]\w*%$|<[A-Za-z_ \-]+>$)"
                       r"|%[sdrif]|\{\d*\}")
_TYPING = re.compile(r"^(?:Optional|Union|List|Dict|Set|Tuple|Literal|Annotated|Mapping|Sequence)\[")
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")


def _norm_key(key):
    key = key.lstrip("-")
    if not key.isascii():                                  # Lösenord -> losenord, contraseña -> contrasena
        latin = "".join(c for c in unicodedata.normalize("NFKD", key) if not unicodedata.combining(c))
        key = latin if latin.isascii() else unicodedata.normalize("NFKC", key)
    return re.sub(r"[.\-\s]+", "_", _CAMEL.sub("_", key)).lower().strip("_")


def _key_kind(norm, extra, plural=False):
    """(kind, matched name) for a normalised key, or (None, None). `password2` counts as `password`; with
    plural=True (the value is a list) `passwords` does too."""
    kind, name = _key_kind_exact(norm, extra)
    if kind is None:
        base = re.sub(r"_?\d{1,3}$", "", norm)
        if base != norm and base:
            kind, name = _key_kind_exact(base, extra)
        if kind is None and plural and base.endswith("s"):
            kind, name = _key_kind_exact(base[:-1], extra)
    if kind is None and _GLUED_KEYS.search(norm):
        return "secret", "password"
    return kind, name


def _key_kind_exact(norm, extra):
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


# An unquoted value inside a line. A closing bracket belongs to it when it was opened in it: `tammi(kuu)9`, `get(x)`.
# Nothing longer than _LONGEST is a password (_value_ok), and looking no further keeps a row of 30,000 keys quick.
_LONGEST = 2000
_BARE_VALUE = re.compile(r"(?:[^\s,;&#(){}\[\]\"'<>]|\([^\s,;&#(){}\[\]\"'<>]{0,2000}\)|[(\[{]){1,2001}")


def _read_value(text, p, line_start, env=False):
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
    if c in "\n\r{[":
        return None
    if c in "|>!&*#" and not (env or c in "!*" and re.match(r"[!*][^\s!]*[^\sA-Za-z_\-][^\s]*(?:\s|$)", text[p:p + 200])):
        return None                                        # YAML tags, anchors, block markers and comments
    if c == "#" and text[p + 1:p + 2] in ("", " ", "\t", "\n"):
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
    m = _BARE_VALUE.match(text, p)
    return (p, m.end()) if m and m.end() - p <= _LONGEST else None


_CAPITAL_WORDS = re.compile(r"^[A-Z][a-z]+(?:\.[A-Z][a-z]+)+$")       # "Summer.House": a password, not code
_CALL = re.compile(r"^(?:(?:await|new|not|yield|return|lambda|async)\s.*|[(!].*\(.*|[A-Za-z_$][\w$.\[\]\"'?]*\("
                   r"(?:|.*[)\]({,;:]|.*[\s,.=\"'].*))$")
_SELF_NAMES = frozenset(("password", "passwd", "token", "secret", "pwd", "username", "api_key", "apikey", "pin", "code"))


# What the vault puts in place of e-mail, IP and MAC addresses (vault.py): never private.
_STANDIN = re.compile(r"(?i)^(?:user\d+@example\.com|(?:192\.0\.2|198\.51\.100|203\.0\.113)\.\d{1,3}|2001:db8::[0-9a-f]*|"
                      r"02([:\-])00(?:\1[0-9a-f]{2}){4,6})$")


def _is_template(v):
    """`{{ x }}`, `${X}`, `Bearer %s`: a variable, unless a real-looking value is left around the marker."""
    m = _TEMPLATE.search(v)
    if not m:
        return False
    if m.end() - m.start() > 3 or m.start() == 0 and v[:1] in "{$<":
        return True
    rest = v[:m.start()] + v[m.end():]
    return not _password_like(rest)


def _value_ok(value, kind, name, key_raw, quoted):
    v = value.strip()
    low = v.lower()
    if low in _SKIP_VALUES or len(v) > _LONGEST:
        return False
    if _PLACEHOLDER_FULL.match(v) or _STANDIN.match(v) or _is_template(v):
        return False
    if set(v) <= set("*xX•.-_ ") and len(v) >= 1:
        return False
    if not quoted:
        if (_CODE_REF.match(v) and not _CAPITAL_WORDS.match(v)) or _CALL.match(v) or _TYPING.match(v):
            return False
        if low in _SELF_NAMES:
            return False                                   # `self.password = password`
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


# Not passwords, though they mix letters and digits: names of methods and formats, versions, dates.
_TECH_WORD = re.compile(r"(?i)^(?:oauth-?\d?|sha-?\d{1,3}(?:-\d{3})?|[hre]s\d{3}|md[45]|aes-?\d{3}(?:-[a-z]{3})?|base-?\d\d|"
                        r"pbkdf2|argon2(?:id|i|d)?|ed25519|x25519|x509|utf-?\d{1,2}|ipv[46]|http/?\d(?:\.\d)?|"
                        r"wpa\d(?:-(?:psk|aes|eap|personal|enterprise))?|k8s|[a-z]{1,12}-?v?\d{1,2}(?:\.\d{1,3})+|"
                        r"v?\d{1,4}(?:\.\d{1,4})+(?:-?[a-z]{1,5}\d{0,3})?|\d{4}-\d\d(?:-\d\d(?:t[\d:.+z\-]*)?)?|"
                        r"\d{1,2}[:.]\d\d(?:[:.]\d\d)?|\d{1,4}[a-z]{1,3})$")
_LEADS_TO_VALUE = re.compile(r"(?i)(?:\b(?:is|was|to|now|on|ist|est|es|är)|[:=])[ \t]+[\"'`(]*")


def _values_among_words(value, kind, name, key_raw):
    """[(start, end)] of the real values in a text that goes on after them: "Sunflower77x for the router",
    "4471 (front door)", "the new one is Sunflower77x". What an ordinary word means there only a model can tell."""
    if kind not in ("secret", "wifi_psk", "structured") or len(value) > 2000:
        return []
    out = []

    def take(a):
        """The word at a, when it reads like a value. Returns the end of the word, or None."""
        m = re.compile(r"[^\s\"'`]+").match(value, a)
        if not m:
            return None
        word = m.group(0).rstrip(".,;:!?")
        while word[-1:] == ")" and word.count(")") > word.count("("):
            word = word[:-1]
        if name in _NUMERIC_KEYS:
            good = bool(re.match(r"^\d{4,8}$", word))
        else:
            good = _password_like(word) and not _TECH_WORD.match(word)
        if not good or not _value_ok(word, kind, name, key_raw, False):
            return None
        out.append((a, a + len(word)))
        return m.end()

    pos = len(value) - len(value.lstrip("\"'`( \t"))
    while pos is not None:                                 # several in a row: a name and its password
        pos = take(pos)
        if pos is not None:
            pos += len(value[pos:]) - len(value[pos:].lstrip("\"'` \t"))
    if not out and name not in _NUMERIC_KEYS:
        for m in _LEADS_TO_VALUE.finditer(value):
            take(m.end())
    return out


def _extra_keys(s):
    return {_norm_key(k) for k in (s.get("extra_secret_keys") or []) if isinstance(k, str) and k.strip()}


_XML_ELEMENT = re.compile(r"<([A-Za-z_][\w:.\-]{0,62})(?:[ \t][^<>\n]{0,200})?>[ \t]{0,40}([^<>\n]{1,400}?)[ \t]{0,40}</\1>")
_PLIST_PAIR = re.compile(r"<key>[ \t]*([^<>\n]{1,62}?)[ \t]*</key>\s{0,40}<(?:string|integer|real|data)>\s{0,40}([^<>]{1,400}?)\s{0,40}</")
_NAME_VALUE = re.compile(r"(?im)^([ \t]*)(?:-[ \t]+)?[\"']?(?:name|key)[\"']?[ \t]*:[ \t]*[\"']?([^\W\d][\w.\-]{0,62})[\"']?[ \t]{0,40}(?:,[ \t]{0,40})?\r?\n"
                         r"[ \t]*[\"']?value[\"']?[ \t]*:[ \t]*([\"']?)([^\n]{1,400}?)\3[ \t]{0,40}(?:,[ \t]{0,40})?\r?$")
_BLOCK_KEY = re.compile(r"(?m)^([ \t]*)(?:-[ \t]+)?[\"']?([^\W\d][\w.\-]{0,62})[\"']?[ \t]*:[ \t]*(?:([|>][+\-\d]{0,2})[ \t]*)?(?:#[^\n]*)?\r?\n")
_INLINE_LIST = re.compile(r"(?<![\w\-.$])[\"']?([^\W\d][\w.\-]{0,62}?)[\"']?[ \t]*[:=][ \t]*\[([^\[\]]{1,4000})\]")
_LIST_ITEM = re.compile(r"\"((?:[^\"\\\n]|\\.)*)\"|'([^'\n]*)'|([^\s,\"']+)")
_KEY_PHRASE = re.compile(r"(?i)\b(mot de passe|clave de acceso|nome utente|wi-?fi[ \-]avain|verkkoavain|seed phrase|"
                         r"recovery phrase|recovery (?:key|code)|network key)[ \t]*(?:[:=]|is|on|est)[ \t]*[\"']?([^\n\"']{4,200})")
_DUMMY = re.compile(r"(?i)^(?:your|my|the|enter|insert|some|example|change|put|todo)\b.*|^x{3,}$|^\.{3}$")


def _plain_word(v):
    """`string`, `yes`, `db_password`, `the password`: a type, a flag, a name or prose; not a secret's shape."""
    return bool(re.match(r"^[a-z][a-z_\-]*$", v)) or bool(_DUMMY.match(v)) or _prose(v)


def _scan_blocks(text, extra, s, spans):
    """Secrets that don't sit right behind `key:` on one line: XML/plist elements, `name:`/`value:` pairs, YAML blocks
    and lists, inline lists, and table or CSV columns."""
    def take(a, b, key, plural=False, words_ok=False):
        kind, name = _key_kind(_norm_key(key), extra, plural)
        if kind is None or not _on(s, kind):
            return
        value = text[a:b]
        if _prose(value):
            for x, y in _values_among_words(value, kind, name, key):
                _add(spans, a + x, a + y, kind, "structure:" + name)
        if not words_ok and _plain_word(value):
            return
        if _value_ok(value, kind, name, key, words_ok):
            _add(spans, a, b, kind, "structure:" + name)

    if "</" in text:
        for m in _XML_ELEMENT.finditer(text):
            take(m.start(2), m.end(2), m.group(1).rsplit(":", 1)[-1])
        for m in _PLIST_PAIR.finditer(text):
            take(m.start(2), m.end(2), m.group(1))
    if "alue" in text or "ALUE" in text:
        for m in _NAME_VALUE.finditer(text):
            take(m.start(4), m.end(4), m.group(2), words_ok=bool(m.group(3)))
    for m in _KEY_PHRASE.finditer(text):
        v = m.group(2).rstrip(" .,;")
        if " passe" in m.group(0).lower() and " " in v and not _password_like(v.split()[0]):
            continue                                       # "le mot de passe est obligatoire et ..."
        if _on(s, "secret") and not _prose(v) and not PLACEHOLDER_RE.search(v) and not _TEMPLATE.search(v):
            _add(spans, m.start(2), m.start(2) + len(v), "secret", "structure:key_phrase")
    for m in _BLOCK_KEY.finditer(text):
        kind, name = _key_kind(_norm_key(m.group(2)), extra, True)
        if kind is None or not _on(s, kind):
            continue
        indent, pos, first = len(m.group(1).expandtabs()), m.end(), True
        for _ in range(500):
            end = text.find("\n", pos)
            end = len(text) if end < 0 else end
            line = text[pos:end]
            bare = line.strip()
            depth = len(line[:len(line) - len(line.lstrip())].expandtabs())
            item = re.match(r"^[ \t]*-[ \t]+", line)
            if bare:
                if m.group(3):
                    if depth <= indent:
                        break
                    a = pos + len(line) - len(line.lstrip())
                elif item and depth >= indent:
                    a = pos + item.end()
                else:
                    break
                b = pos + len(line.rstrip())
                if text[a:a + 1] in "\"'" and b - a > 2 and text[b - 1] == text[a]:
                    a, b = a + 1, b - 1
                value = text[a:b]
                if (m.group(3) or not re.match(r"^[\w.\-\"']+:(?:\s|$)", value)) and not _plain_word(value) \
                        and _value_ok(value, kind, name, m.group(2), True):
                    _add(spans, a, b, kind, "structure:" + name)
            first = False
            if end >= len(text):
                break
            pos = end + 1
    for m in _INLINE_LIST.finditer(text):
        kind, name = _key_kind(_norm_key(m.group(1)), extra, True)
        if kind is None or not _on(s, kind):
            continue
        inner = m.group(2)
        if name == "network_key" or re.match(r"^\s*(?:(?:0x[0-9A-Fa-f]{1,2}|\d{1,3})\s*,\s*){7,}", inner):
            a = m.start(2) + len(inner) - len(inner.lstrip())       # a key written as a list of bytes
            if not PLACEHOLDER_RE.search(inner):
                _add(spans, a, m.start(2) + len(inner.rstrip()), kind, "structure:" + name)
            continue
        for i in _LIST_ITEM.finditer(inner):
            g = i.lastindex
            value = i.group(g)
            if not _plain_word(value) and _value_ok(value, kind, name, m.group(1), g != 3):
                _add(spans, m.start(2) + i.start(g), m.start(2) + i.end(g), kind, "structure:" + name)
    _scan_tables(text, take)


def _cells(line, start, sep):
    """[(start, end)] of the cells of one table row, blanks and quotes trimmed."""
    out, pos = [], 0
    for part in line.split(sep):
        a, b = pos, pos + len(part)
        while a < b and line[a] in " \t\"'`*":
            a += 1
        while b > a and line[b - 1] in " \t\"'`*\r":
            b -= 1
        out.append((start + a, start + b))
        pos += len(part) + 1
    return out


def _scan_tables(text, take):
    """| password | value | rows, and columns headed `password` in Markdown tables and CSV/TSV text."""
    header, head_sep, pos = None, None, 0
    for line in text.split("\n"):
        start, pos = pos, pos + len(line) + 1
        if len(line) > 5000:
            header = None
            continue
        pipe = line.count("|") >= 2
        if header is not None and line.count(head_sep) == header[1]:
            if not re.match(r"^[\s|:\-+]+$", line):
                cells = _cells(line, start, head_sep)
                for i, key in header[0].items():
                    if i < len(cells) and cells[i][1] > cells[i][0]:
                        take(cells[i][0], cells[i][1], key)
        else:
            header = None
        if pipe:
            cells = _cells(line, start, "|")
            for (a, b), (c, d) in zip(cells, cells[1:]):
                if 0 < b - a <= 62 and d > c and re.match(r"^[^\W\d][\w.\- ]*$", text[a:b]):
                    take(c, d, text[a:b])
        if header is None:
            for sep in (("|",) if pipe else (",", ";", "\t")):
                n = line.count(sep)
                if not 1 <= n <= 60:
                    continue
                names = [text[a:b] for a, b in _cells(line, start, sep)]
                if not all(re.match(r"^[^\W\d][\w.\- ]{0,40}$", x) or (x == "" and pipe) for x in names):
                    continue
                keyed = {i: x for i, x in enumerate(names) if x and _key_kind(_norm_key(x), set())[0]}
                if keyed:
                    header, head_sep = (keyed, n), sep
                    break


def _scan_structure(text, s, spans):
    extra = _extra_keys(s)
    _scan_blocks(text, extra, s, spans)
    line_begin, line_end, first, hidden = 0, -1, "", (0, 0)
    for m in _KEY_SEP.finditer(text):
        key_raw = m.group(2)
        kind, name = _key_kind(_norm_key(key_raw), extra)
        if kind is None or not _on(s, kind):
            continue
        p = m.end()
        if hidden[0] <= p < hidden[1] and text[p] not in "\"'":
            continue                                       # inside a value that is hidden already, up to the same end or before it
        if m.start() > line_end:
            line_begin = text.rfind("\n", 0, m.start()) + 1
            line_end = text.find("\n", m.start())
            line_end = len(text) if line_end < 0 else line_end
            first = text[line_begin:line_begin + 1]
        prefix = text[max(line_begin, m.start() - 2000):m.start()]      # a file in one line can be very long
        line_start = bool(re.match(r"^[ \t]*(?:-[ \t]+)?(?:export[ \t]+)?$", prefix)) and m.group(3) != "=>"
        if prefix.rstrip().endswith(("?", "&")) or text[m.start() - 1:m.start()] in ("?", "&"):
            line_start = False
        fstring = False
        if p + 1 < len(text) and text[p] in "fFrRbBuU" and text[p + 1] in "\"'":
            fstring = text[p] in "fF"                      # Python string prefix: f"...", b'...'
            p += 1
        span = _read_value(text, p, line_start, env=m.group(3) == "=" and line_start)
        if not span:
            continue
        a, b = span
        quoted = text[p] in "\"'"
        value = text[a:b]
        if fstring and "{" in value:
            continue
        if name in _NUMERIC_KEYS and _norm_key(key_raw) in _NUMERIC_KEYS:
            word = re.search(r"([A-Za-z]+)[ \t]+$", prefix)
            if word and word.group(1).lower() in _NOT_A_PIN:
                continue                                   # "status code: 2004"
        if not quoted and not line_start and re.match(r"^[A-Za-z_]+$", value) and \
                not (m.group(3) == "=" and len(value) >= 14 and value.islower() and "_" not in value
                     and not _GLUED_KEYS.search(value)):
            continue                                       # prose "secret: never", kwargs "password=user"
        if not quoted and line_start and re.search(r"\s=\s", value):
            continue                                       # code: `username: password = None`
        if not quoted and m.group(3) == "=" and (first in (" ", "\t") or re.search(r"[\[\]+]| or | and ", value)) \
                and not (key_raw.isupper() and " " not in value) and not _password_like(value):
            continue                                       # indented `x = expression`: code, not INI/.env
        if _prose(value):
            for x, y in _values_among_words(value, kind, name, key_raw):
                _add(spans, a + x, a + y, kind, "structure:" + name)
            continue
        if name == "authorization" or (kind == "secret" and re.match(r"(?i)^(?:bearer|basic|token)\s+\S", value)):
            sp = re.match(r"(?i)^(?:bearer|basic|token)\s+", value)
            if sp:
                a += sp.end()
                value = text[a:b]
        if not _value_ok(value, kind, name, key_raw, quoted):
            if name in _NUMERIC_KEYS and " " in value.strip():     # `alarm_code: 4471 (new)`
                for x, y in _values_among_words(value, kind, name, key_raw):
                    _add(spans, a + x, a + y, kind, "structure:" + name)
            continue
        # trim surrounding blanks inside quotes
        lead = len(value) - len(value.lstrip())
        trail = len(value) - len(value.rstrip())
        a, b = a + lead, b - trail
        if b > a:
            n = len(spans)
            _add(spans, a, b, kind, "structure:" + name)
            if len(spans) > n:
                hidden = (a, b)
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

_MODEL_WORD = re.compile(r"(?i)(?:qwen|llama|gemma|mi[sx]tral|codestral|devstral|magistral|deepseek|claude|granite|nemotron|falcon|hermes|kimi|olmo|smollm|whisper|minimax|(?<![a-z])(?:gpt|phi|glm|yi)-?\d)")
_MODEL_PIECE = re.compile(r"(?i)^(?:[a-z]{1,12}\d{0,3}|[a-z]?\d{1,4}[a-z]{0,3}|\d{1,2}x\d{1,3}b|q\d|iq\d|v\d+|\d{8}|[a-z]\d{1,2}[a-z])$")


def _ai_model(before, tok):
    """Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8: a name of short pieces, one of them a family of AI models."""
    pieces = [p for p in re.split(r"[-_/.+=]", tok) if p]
    return len(pieces) >= 3 and bool(_MODEL_WORD.search(tok) or _MODEL_WORD.search(before.rpartition(" ")[2])) and all(_MODEL_PIECE.match(p) for p in pieces)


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
        if _ai_model(text[max(0, a - 24):a], tok):
            continue
        has_digit = any(c.isdigit() for c in tok)
        has_alpha = any(c.isalpha() for c in tok)
        if not has_alpha:
            continue
        if _HEX_ONLY.match(tok) and _packed_text(tok):
            _add(spans, a, b, "secret", "pattern:packed_text")
            continue
        if "/" in tok:                                     # github.com/x/y/commit/<hash>
            head, _, last = tok.rpartition("/")
            if _HEX_ONLY.match(last) and re.search(r"(?:^|/)(?:commits?|tree|blob|raw|rev|sha|compare|blame|archive)$", head):
                continue
        if _HEX_ONLY.match(tok):
            line_end = text.find("\n", b)
            before = text[max(text.rfind("\n", 0, a) + 1, a - 80):a]
            after = text[b:min(b + 80, len(text) if line_end < 0 else line_end)]
            own_key = re.search(r"[\"']?([\w.\-]+)[\"']?[ \t]*[:=][ \t]*[\"'\[(]*$", before)
            if own_key:
                before = own_key.group(1).replace("_", " ") + " " + own_key.group(1)
                after = after if re.match(r"^[\"',;)\] \t]*(?:#|//)", after) else ""
            if _HEX_LABEL.search(before) or _HEX_LABEL.search(after):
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

def _b64_text(token):
    """The readable text packed in a base64 token, or None."""
    try:
        raw = base64.b64decode(token.replace("-", "+").replace("_", "/") + "=" * (-len(token) % 4), validate=True)
        out = raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return out if out and all(c.isprintable() or c in "\r\n\t" for c in out) else None


# Look-alikes that would hide a value from the patterns: blanks, quotes and full-width forms (1:1), and characters
# that show nothing at all (dropped).
_LOOKALIKE = {ord(c): " " for c in "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"}
_LOOKALIKE.update({ord(c): '"' for c in "\u201c\u201d\u201e\u00ab\u00bb"})
_LOOKALIKE.update({ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2212"})
_LOOKALIKE.update({c: chr(c - 0xFEE0) for c in range(0xFF01, 0xFF5F)})
_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufe00-\ufe0f\ufeff]")
_ESCAPED = re.compile(r"(?<!\\)\\+([\"'/nrt])")          # from the first backslash of a row on: otherwise a long row takes minutes


_CODES_OF_LETTERS = re.compile(r"(?<!\\)\\+u00([2-7][0-9a-fA-F])|(?<!\\)\\+x([2-7][0-9a-fA-F])|&#0*(\d{2,3});|&#[xX]0*([2-7][0-9a-fA-F]);|%([2-7][0-9A-Fa-f])")


def _letter(m):
    """The ASCII sign behind a code, or a blank."""
    n = int(m.group(3)) if m.group(3) else int(next(g for g in m.groups() if g), 16)
    return chr(n) if 32 <= n < 127 else " "


def _view(text, rx, repl):
    """text with every rx match replaced by the 0-1 characters repl(m), and for each new position the old one."""
    out, where, pos = [], [], 0
    for m in rx.finditer(text):
        out.append(text[pos:m.start()])
        where.extend(range(pos, m.start()))
        new = repl(m)
        out.append(new)
        where.extend([m.end() - 1] * len(new))
        pos = m.end()
    out.append(text[pos:])
    where.extend(range(pos, len(text)))
    return "".join(out), where


_SEEN = collections.OrderedDict()       # fingerprint of (rules, text) -> spans. An agent sends its whole history again on
_SEEN_LOCK = threading.Lock()           # every turn. Only places are kept, never a text.
_SEEN_MOST = 20000


def _scan_spans(text, s):
    """_scan_text_spans() with a memory."""
    if not text or not isinstance(text, str):
        return []
    if len(text) < 40:
        return _scan_text_spans(text, s)
    rules = s.get("_rules")
    if rules is None:
        rules = s["_rules"] = json.dumps({k: v for k, v in s.items() if k != "_rules"}, sort_keys=True, default=str)
    key = hashlib.sha256((rules + "\0" + text).encode("utf-8", "surrogatepass")).digest()
    with _SEEN_LOCK:
        hit = _SEEN.get(key)
        if hit is not None:
            _SEEN.move_to_end(key)
            return list(hit)
    spans = _scan_text_spans(text, s)
    with _SEEN_LOCK:
        _SEEN[key] = tuple(spans)
        while len(_SEEN) > _SEEN_MOST:
            _SEEN.popitem(last=False)
    return spans


def _scan_text_spans(text, s):
    """Findings as (start, end, kind, source) in `text`. The text is also read the way a person or a program would:
    with look-alike and invisible characters folded, and with JSON/shell escapes undone (`{\\"password\\": ...}`)."""
    if not text or not isinstance(text, str):
        return []
    plain = text if text.isascii() else telling.unmask(text.translate(_LOOKALIKE))
    if not plain.isascii() and _INVISIBLE.search(plain):
        folded, where = _view(plain, _INVISIBLE, lambda m: "")
        spans = [(where[a], where[b - 1] + 1, k, src) for a, b, k, src in _scan_view(folded, s) if b > a]
        spans += _scan_view(plain, s)
    else:
        spans = _scan_view(plain, s)
    if "\\" in plain and _ESCAPED.search(plain):
        opened, where = _view(plain, _ESCAPED, lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)))
        more = [(where[a], where[b - 1] + 1, k, src) for a, b, k, src in _scan_view(opened, dict(s, entropy=False)) if b > a]
        starts = {(a, b) for a, b, _k, _s in more}
        # `\\nmaija@...`: the escape's own letter isn't part of the value
        spans = [x for x in spans if not (x[0] and plain[x[0] - 1] == "\\" and (x[0] + 1, x[1]) in starts)] + more
    if ("\\" in plain or "&#" in plain or "%" in plain) and len(_CODES_OF_LETTERS.findall(plain)) >= 3:
        opened, where = _view(plain, _CODES_OF_LETTERS, _letter)       # S&#117;n, \\u0053un, %53un
        spans += [(where[a - 1] + 1 if a else 0, where[b - 1] + 1, k, src) for a, b, k, src in _scan_view(opened, dict(s, entropy=False)) if b > a]
    if _on(s, "custom"):
        _scan_words(text, s, spans)
    return _resolve(spans)


_REST_OF_WORD = re.compile(r"(?:[^\W_]|[\u0300-\u036f])*")


def _scan_words(text, s, spans):
    """The user's own always-hide words, in any case and in either Unicode form (macOS file names use the split one).
    Words of 5+ letters are found inside longer words too (`Rosewoods`, `rosewoodwifi`), and the whole word is hidden."""
    for word in s.get("extra_words") or []:
        if not isinstance(word, str) or not word.strip():
            continue
        word = word.strip()
        for form in {word, unicodedata.normalize("NFC", word), unicodedata.normalize("NFD", word)}:
            rx, within = re.escape(form), len(word) >= 5 and any(c.isalpha() for c in word)
            if not within:
                rx = r"(?<![^\W_])" + rx + r"(?:s(?![^\W_])|(?![^\W_]))"
            done = 0
            for m in re.finditer("(?i)" + rx, text):
                a, b = m.span()
                if within:
                    if a < done:
                        continue
                    while a > done and (text[a - 1].isalnum() or "\u0300" <= text[a - 1] <= "\u036f"):
                        a -= 1
                    b = done = _REST_OF_WORD.match(text, b).end()
                _add(spans, a, b, "custom", "word_list")


def _scan_view(text, s):
    spans, covered = [], []
    _scan_patterns(text, s, spans, covered)
    if s.get("structure", True):
        _scan_structure(text, s, spans)
        for a, b, kind, source in smarthome.find(text):
            if _on(s, kind) and not PLACEHOLDER_RE.search(text[a:b]) and not re.search(r"__\w*$", text[:a][-24:]):
                _add(spans, a, b, kind, source)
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
        if not any(c.isalnum() for c in txt):              # never a sign alone: it would be replaced everywhere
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


_PICTURE_PATH = re.compile(r"^messages\[\d+\]\.content\[\d+\]\.image_url(?:\.url)?$")
_SCHEMA_PATH = re.compile(r"^(?:tools\[\d+\]\.function\.parameters|response_format\.json_schema\.schema)\.")   # names of fields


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
            if structural and _PICTURE_PATH.match(path) and obj.startswith("data:") and ";base64," in obj[:100]:
                return obj                                 # a picture part: images.py looks at it
            return fn(path, obj, light)
        if not structural and isinstance(obj, (int, float)) and not isinstance(obj, bool):
            new = fn(path, str(obj), light)                # {"pin": 4471}: a number can be private too
            return obj if new == str(obj) else new
        if isinstance(obj, list):
            return [walk(v, "%s[%d]" % (path, i), parent_key if structural else None, structural, light) for i, v in enumerate(obj)]
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                p = "%s.%s" % (path, k) if path else str(k)
                key = k
                if isinstance(k, str) and (not structural or _SCHEMA_PATH.match(path)):  # {"hosts": {"192.168.1.5": ...}}
                    key = fn(p + "{key}", k, light)
                    if key in out:
                        key = k
                if structural and k == "arguments" and isinstance(v, str) and parent_key in ("function",
                                                                                            "function_call"):
                    out[key] = args(v, p)
                elif structural and path == "" and k == "metadata":
                    out[key] = walk(v, p, k, False)
                elif structural and k in _SKIP_KEYS and isinstance(v, str):
                    out[key] = walk(v, p, k, structural, True)
                else:
                    out[key] = walk(v, p, k, structural, light)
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


_INHERIT_KEYS = {"default", "const", "example", "examples", "enum", "value", "values"}


def _scan_pairs(body, s):
    """[(text, kind, source)] for values whose KEY gives them away in the request's own JSON: tool-call arguments
    (`{"password": "x"}`, `{"pin": 4471}`), defaults in tool schemas, and {"name": "API_KEY", "value": "x"} pairs.
    The text scan sees such a value alone, without its key."""
    found = []
    if not s.get("structure", True):
        return found
    extra = _extra_keys(s)

    at_home = smarthome.about(json.dumps([m.get("tool_calls") for m in body.get("messages") or [] if isinstance(m, dict)], default=str))

    def check(key, value, plural=False):
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return
        if isinstance(value, str):
            found.extend(x for x in smarthome.in_pair(str(key), value, at_home) if _on(s, x[1]) and not PLACEHOLDER_RE.search(value))
        kind, name = _key_kind(_norm_key(str(key)), extra, plural)
        text = str(value)
        if kind is None or not _on(s, kind):
            return
        if _prose(text):
            found.extend((text[a:b], kind, "structure:" + name) for a, b in _values_among_words(text, kind, name, str(key)))
            return
        if plural and _plain_word(text):
            return
        sp = re.match(r"(?i)^(?:bearer|basic|token)\s+(?=\S)", text)
        text = (text[sp.end():] if sp and kind == "secret" else text).strip()
        if _value_ok(text, kind, name, str(key), True):
            found.append((text, kind, "structure:" + name))

    def walk(obj, ctx):
        if isinstance(obj, list):
            for v in obj:
                if isinstance(v, (dict, list)):
                    walk(v, ctx)
                elif ctx:
                    check(ctx, v, True)
        elif isinstance(obj, dict):
            label = next((obj[k] for k in ("name", "key", "Name", "Key", "header") if isinstance(obj.get(k), str)), None)
            for k, v in obj.items():
                if k == "arguments" and isinstance(v, str):
                    try:
                        v = json.loads(v)
                    except ValueError:
                        continue
                if isinstance(v, (dict, list)):
                    walk(v, ctx if k in _INHERIT_KEYS else str(k))
                    continue
                if not (k == "name" and ("arguments" in obj or "parameters" in obj)):      # the name of a tool
                    check(k, v)
                if k in _INHERIT_KEYS and ctx:
                    check(ctx, v)
                if label and str(k).lower() in ("value", "val", "default"):
                    check(label, v)

    walk({k: v for k, v in body.items() if k not in ("model", "stop")}, None)
    return found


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
_CMD_SPLIT = re.compile(r"&&|\|\||;|\||\n")
_WRITES_TO_NEXT = re.compile(r"(?:>|\btee(?:\s+-a)?)\s*$")
_WRITES_HERE = re.compile(r">|\btee\b")
_SED = re.compile(r"\bsed\s+-i\b")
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


def _cmd_writes(cmd):
    """True when a shell command writes into secrets.yaml: `> secrets.yaml`, `tee -a x/secrets.yaml`, `sed -i ... secrets.yaml`."""
    for line in cmd.split("\n"):
        sed = _SED.search(line)
        if sed and "secrets.yaml" in line[sed.end():]:
            return True
    for m in re.finditer(r"\S+", cmd):
        at = m.group(0).rfind("secrets.yaml")
        here = _WRITES_HERE.search(m.group(0)) if at >= 0 else None
        if at >= 0 and (here and here.start() < at or _WRITES_TO_NEXT.search(cmd[max(0, m.start() - 100):m.start()])):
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
    writes = (by_path and any(k in args for k in _WRITE_KEYS)) or (by_cmd and _cmd_writes(cmd))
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


_UNCHECKED_PARTS = {"file", "input_file", "input_audio", "audio", "video", "video_url", "document"}


def _unchecked_parts(body):
    """Attachments no check can read (documents other than PDF, audio, video): the request must stay local."""
    out = []
    msgs = body.get("messages") if isinstance(body, dict) else None
    for i, msg in enumerate(msgs if isinstance(msgs, list) else []):
        content = msg.get("content") if isinstance(msg, dict) else None
        for j, part in enumerate(content if isinstance(content, list) else []):
            if isinstance(part, dict) and part.get("type") in _UNCHECKED_PARTS:
                out.append("an attachment that can't be checked (%s) in messages[%d].content[%d]" % (part["type"], i, j))
    return out


def _keep_local_reasons(body, s, texts):
    reasons = _unchecked_parts(body)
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


def _bare_values(text, kind):
    """The values inside a finding that is longer than the secret itself: `Sunflower77x stop` (the rest of the line was
    taken with it), `matti:Zx9Kq2` (from a link). The secret may stand alone somewhere else in the request."""
    if kind == "url_credentials":
        user, _, password = text.partition(":")
        out = [(password, "secret")] if password and (_password_like(password) or len(password) >= 8) and not _plain_word(password) else []
        if len(user) >= 4 and user.lower() not in _GENERIC_IDENTITY and not _PLACEHOLDER_FULL.match(user) and user != password:
            out.append((user, "structured"))
        return out
    if kind not in ("secret", "wifi_psk") or not re.search(r"\s", text) or len(text) > 2000:
        return []
    words = [w.strip("\"'`,;()") for w in text.split()]
    return [(w, kind) for w in words if len(w) >= 6 and _password_like(w) and not _TECH_WORD.match(w)]


def _message_texts(body):
    """[(number, [text of each part])] of the messages that hold text, in order."""
    out = []
    msgs = body.get("messages") if isinstance(body, dict) else None
    for i, m in enumerate(msgs if isinstance(msgs, list) else []):
        c = m.get("content") if isinstance(m, dict) else None
        parts = [c] if isinstance(c, str) else [p.get("text") for p in c if isinstance(p, dict) and isinstance(p.get("text"), str)] if isinstance(c, list) else []
        if any(p.strip() for p in parts):
            out.append((i, parts))
    return out


def _scan_between(messages, s):
    """What only two texts together give away: (findings, reasons to stay local, numbers of messages that answer a question).

    "What is the door code?" - "4471". And a secret whose halves stand in two parts of one message: each half alone looks
    harmless, and hiding both would tear up the text, so such a request stays local."""
    items, reasons, answers = [], [], set()
    if not _on(s, "secret"):
        return items, reasons, answers
    like = lambda w: _password_like(w) and not _TECH_WORD.match(w)  # noqa: E731
    for (_i, before), (n, parts) in zip(messages, messages[1:]):
        text = "\n".join(parts)
        if len(text) > 200:
            continue
        asked = "\n".join(before)
        if telling.is_question(asked):
            answers.add(n)
            kind = telling.asks_for(asked)
            for a, b in telling.answer(kind, text, like) if kind else ():
                if not PLACEHOLDER_RE.search(text[a:b]) and not _STANDIN.match(text[a:b]):
                    items.append((text[a:b], "secret", "telling:answer"))
    for n, parts in messages:
        for one, two in zip(parts, parts[1:]):
            one, two = one[-300:], two[:300]
            if not one or not two or one[-1].isspace() or two[0].isspace():
                continue
            cut = len(one)
            for a, b, kind, _src in _scan_spans(one + two, dict(s, entropy=False, _rules=None)):
                if a < cut < b and kind in _SECRET_KINDS and not PLACEHOLDER_RE.search((one + two)[a:b]):
                    reasons.append("a secret split over two parts of messages[%d]" % n)
    return items, reasons, answers


def scan_request(body, settings=None):
    """Scan every text part of an OpenAI chat request.

    Returns {"findings": [Finding], "verdict": "send" | "anonymise" | "keep_local", "reasons": [str],
    "parts": number of text parts scanned, "texts": [(path, text)] for the model gatekeeper}."""
    s = _settings(settings)
    parts = _texts(body if isinstance(body, dict) else {}, with_light=True)
    texts = [(p, t) for p, t, _light in parts]
    light_s = dict(s, entropy=False)
    light_s.pop("_rules", None)
    items = []
    for _path, text, light in parts:
        for a, b, kind, src in _scan_spans(text, light_s if light else s):
            items.append((text[a:b], kind, src))
    items += _scan_pairs(body if isinstance(body, dict) else {}, s)
    between, split, answers = _scan_between(_message_texts(body), s)
    items += between
    items += [(value, k, src) for text, kind, src in items for value, k in _bare_values(text, kind) if _on(s, k)]
    findings = _dedupe(items)
    reasons = _keep_local_reasons(body if isinstance(body, dict) else {}, s, texts) + split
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
    def answers_a_question(path):
        m = re.match(r"messages\[(\d+)\]", path)
        return bool(m) and int(m.group(1)) in answers

    gate = [(p, t) for p, t, light in parts if not light and len(t.strip()) >= 3 and
            (re.search(r"[^\W\d_]", t) or answers_a_question(p) and re.search(r"\d", t))]
    return {"findings": findings, "verdict": verdict, "reasons": reasons, "parts": len(texts), "texts": gate}


# ---------------------------------------------------------------------------------------------------------------
# Replacing
# ---------------------------------------------------------------------------------------------------------------

_SECRET_KINDS = ("secret", "api_key", "jwt", "url_credentials", "wifi_psk", "private_key")


def _strong(text, kind):
    """A secret that can't be an ordinary word: replaced wherever it stands, also glued to other characters."""
    return kind in _SECRET_KINDS and len(text) >= 8 and bool(re.search(r"\d", text)) and \
        bool(re.search(r"[^\W\d]", text))


def _add_forms(exact, folded, all_text):
    """Other spellings of what was found, when they occur in the request: secrets URL-, HTML-, JSON-, base64- or
    hex-encoded; names in the other Unicode form, as single parts (`Virtanen` after `Mikko Virtanen` was found), with
    endings and glued to other words (names.py)."""
    joined = "\n".join(all_text)
    for text, kind in list(exact.items()):
        if kind not in _SECRET_KINDS or len(text) < 6 or len(text) > 4000:
            continue
        raw = text.encode("utf-8", "surrogatepass")
        b64 = base64.b64encode(raw).decode()
        forms = {urllib.parse.quote(text, safe=""), urllib.parse.quote_plus(text), html.escape(text),
                 json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1], b64, b64.rstrip("="),
                 base64.urlsafe_b64encode(raw).decode(), base64.b64encode(raw + b"\n").decode(), raw.hex()}
        if "\\" in text:
            try:
                forms.add(json.loads('"' + text + '"'))
            except ValueError:
                pass
        for f in forms:
            if isinstance(f, str) and len(f) >= 6 and f in joined:
                exact.setdefault(f, kind)
    low = joined.casefold()
    low_or_not = PLACEHOLDER_RE.sub(" ", joined)
    for text, kind in list(folded.items()):
        for form in (unicodedata.normalize("NFC", text), unicodedata.normalize("NFD", text)):
            if form != text and form in low:
                folded.setdefault(form, kind)
        if kind != "person":
            continue
        parts = [text] if " " not in text else [p for p in re.split(r"\s+", text) if len(p) >= 4]
        for part in parts:
            if len(part) < 3 or not part.replace("-", "").isalpha():
                continue
            title = part[:1].upper() + part[1:]
            rx = r"(?<![^\W_])" + re.escape(title) + r"(?:s|n|in|en|an|lle|lla|llä|lta|ltä|sta|stä|ssa|ssä)?(?![^\W_])"
            if part is not text:
                rx += r"|(?<=[_.\-])" + re.escape(part) + r"(?=[_\-])"
            for m in re.finditer(rx, joined):
                exact.setdefault(m.group(0), "person")
        for word in names.forms(text, low_or_not):
            if word.casefold() not in folded:
                exact.setdefault(word, "person")


def leftovers(body, findings):
    """Real secrets and names from `findings` that are still readable somewhere in the outgoing body: the last safety net."""
    findings = [f for f in findings or [] if isinstance(f.get("text"), str) and f["text"].strip()]
    strong = [f for f in findings if _strong(f["text"], f.get("kind"))]
    people = [f for f in findings if f.get("kind") == "person" and len(f["text"]) >= 3]
    if not strong and not people:
        return []
    joined = PLACEHOLDER_RE.sub(" ", "\n".join(t for _p, t in _texts(body)))
    out = [f for f in strong if f["text"] in joined]
    for f in people:
        if re.search(r"(?i)(?<![^\W_])" + r"\s+".join(map(re.escape, f["text"].split())) + r"(?![^\W_])", joined) or names.forms(f["text"], joined):
            out.append(f)
    return out


def unhidden(body, findings, others):
    """Those of `others` (what a second model found) that can still be read, in whole or in part, in a body from which `findings` were
    replaced. "Maria Virtanen" is in part when only "Maria" was found; it isn't when "Maria" and "Virtanen" were found one by one."""
    joined, out = PLACEHOLDER_RE.sub(" ", "\n".join(t for _p, t in _texts(body))), []

    def there(text):
        return re.search(r"(?i)(?<![^\W_])" + r"\s+".join(map(re.escape, text.split())) + r"(?![^\W_])", joined)
    known = sorted({f["text"] for f in findings or [] if isinstance(f.get("text"), str) and f["text"].strip()}, key=len, reverse=True)
    for f in others or []:
        text = f.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        rest = text
        for k in known:
            rest = re.sub("(?i)" + re.escape(k), " ", rest)
        if there(text) or any(there(w) for w in re.findall(r"\w{3,}", rest)):
            out.append(f)
    return out


_WORD = re.compile(r"[^\W\d_]{2,}")


def may_name_somebody(text):
    """Is there anything that is written like a name: a word with a capital inside a sentence, or a script without capitals? Only about whether
    a second look is worth its time."""
    for m in _WORD.finditer(text):
        w, before = m.group(0), text[max(0, m.start() - 2):m.start()]
        if w[0].lower() == w[0].upper() or w[0].isupper() and w[1:].islower() and before[1:] == " " and (before[0].isalnum() or before[0] in ",;:)&"):
            return True
    return False


def _alt(text, ci, anywhere=False):
    body = re.escape(text)
    if anywhere:
        return body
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
    exact, folded, written = {}, {}, {}
    for f in findings or []:
        t, k = f.get("text"), f.get("kind") or "secret"
        if not isinstance(t, str) or not t.strip():
            continue
        if k in CASE_INSENSITIVE_KINDS:
            folded.setdefault(t.casefold(), k)
            written.setdefault(t.casefold(), set()).add(t)
        else:
            exact.setdefault(t, k)
    all_text = [t for _p, t in _texts(body)]
    _add_forms(exact, folded, all_text)
    # "Weiß" and "weiss" are the same name, but a pattern ignoring case finds only the one it was made from.
    folded_ways = {(way, k) for t, k in folded.items() for way in {t, *written.get(t, ())}}
    entries = [(t, k, False) for t, k in exact.items()] + [(t, k, True) for t, k in sorted(folded_ways)]
    entries.sort(key=lambda e: -len(e[0]))
    stats = {"replaced": 0, "values": {}}
    if not entries:
        return copy.deepcopy(body), {"verdict": "send", "counts": {}, "replaced": 0}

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
                if t.casefold() in low:
                    present.append((t, k, ci))
            elif t in text:
                present.append((t, k, ci))
        if not present:
            return text
        key = tuple((t, ci) for t, _k, ci in present)
        rx = cache.get(key)
        if rx is None:
            rx = cache[key] = re.compile("|".join(_alt(t, ci, not ci and _strong(t, k)) for t, k, ci in present))

        def repl(m):
            matched = m.group(0)
            kind = kind_of(matched)
            ctx = text[max(0, m.start() - 1):m.end() + 1]
            if text[m.start() - 1:m.start()].isalnum() or text[m.end():m.end() + 1].isalnum():
                ctx = ""                                   # glued (`-pSecret1`): only __SECRET_1__ can be put back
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


def replaced(body, session, findings, settings=None):
    """anonymise_request with both checks after it: (body, report, what final_check still finds, which findings are still readable)."""
    new, report = anonymise_request(body, session, findings, settings)
    return new, report, final_check(new, settings, session), leftovers(new, findings)
