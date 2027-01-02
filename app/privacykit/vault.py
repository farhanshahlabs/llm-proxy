"""The placeholder vault: which stand-in was sent to the cloud for which real value, per conversation.

Every real value found in a request (a password, an IP address, a person's name ...) is replaced by a placeholder
before the request leaves the network, and the reply's placeholders are turned back into the real values
(restore.py). For that the mapping has to be:

- consistent: one placeholder per (conversation, real value), the same in every turn, so the model's view of the
  conversation stays coherent and the provider's prompt cache keeps working;
- reversible: one real value per placeholder;
- private: on disk only encrypted (secretbox.Box, AES-GCM), and deleted `ttl_days` after the conversation was last
  used. With box=None (tests, or cloud features off) nothing is written to disk at all.

Placeholder styles:

- generic: `__SECRET_1__`, `__PERSON_2__`, `__EMAIL_1__` ... (upper-case kind, one counter per kind per
  conversation). Valid in YAML, JSON, Jinja and most code.
- inside an identifier (`light.sara_room`): the lower-case form `person_2` (`light.person_2_room`), since Home Assistant
  entity ids allow no upper case and no double underscores. It is its own mapping (`person_2` -> `sara`) and shares
  the number of the generic form of the same name when it can.
- structured values get realistic stand-ins from reserved ranges, so configs stay valid and the model treats them
  naturally: IPv4 192.0.2.0/24, then 198.51.100.0/24, then 203.0.113.0/24; IPv6 2001:db8::/32; MAC 02:00:00:xx:xx:xx
  (same separator, case and length as the real one); e-mail user<n>@example.com.

A stand-in that already occurs in the request being anonymised (`Session.reserve_existing`) is never issued, so a
reply can't be "restored" into text the user wrote themselves.

Storage: one SQLite file, data_dir/vault.db, one row per conversation: (sha256 of the conversation id, last use,
the whole mapping as one sealed JSON blob). No real value, nor a hash of one, is stored in the clear.
"""
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import threading
import time

STANDIN_KINDS = ("ip", "mac", "email")

# A value that may get the lower-case identifier form: lower-case letters/digits/underscores, not only digits.
_ID_VALUE = re.compile(r"^(?=.*[a-z])[a-z0-9]+(?:_[a-z0-9]+)*$")
_ID_CHAR = re.compile(r"[A-Za-z0-9_.]")

_V4_RANGES = ("192.0.2.", "198.51.100.", "203.0.113.")
_MAC_SPLIT = re.compile(r"[:\-]")

_SAVE_EVERY = 60.0   # seconds: how often a plain "touch" (no new mapping) is written to disk


def _kind_label(kind):
    """`url_credentials` -> `URL_CREDENTIALS`; anything odd is reduced to letters/digits/underscores."""
    label = re.sub(r"[^A-Za-z0-9]+", "_", str(kind or "secret")).strip("_").upper()
    return label or "SECRET"


def _ip_version(text):
    try:
        return ipaddress.ip_address(text.split("%", 1)[0]).version
    except ValueError:
        return None


class Session:
    """One conversation's mappings. Get it from Vault.session(conv_id); all methods are thread-safe."""

    def __init__(self, vault, conv_id, data=None):
        self._vault = vault
        self.conv_id = conv_id
        self._lock = threading.RLock()
        self._by_placeholder = {}     # placeholder -> real
        self._by_real = {}            # (form, real) -> placeholder ; form is "plain", "id" or "standin"
        self._kinds = {}              # placeholder -> kind
        self._counters = {}           # counter name -> last number used
        self._numbers = {}            # (kind label, casefolded real) -> number shared by plain/id forms
        self._reserved = ""           # text of the request being anonymised (never stored)
        self._reserved_low = None
        self._batch = 0
        self._dirty = False
        self.last_used = time.time()
        for item in (data or {}).get("m", []):
            try:
                self._remember(item["p"], item["r"], item["k"], item["f"], item.get("n"))
            except (KeyError, TypeError):
                continue
        self._counters.update((data or {}).get("c", {}))
        self._blocks = list((data or {}).get("b") or [])   # fingerprints of thinking blocks received (outgoing.py)

    # ----- issuing -----

    def reserve_existing(self, text):
        """Note the text of the request about to be anonymised: no stand-in or placeholder that occurs in it will be
        issued. Replaces the previous reservation (agents resend everything each turn, so it must not grow)."""
        if isinstance(text, (list, tuple)):
            text = "\n".join(t for t in text if isinstance(t, str))
        with self._lock:
            self._reserved = text or ""
            self._reserved_low = None

    def placeholder_for(self, real, kind, context_text=""):
        """The placeholder for `real` (found as `kind`) in this conversation, issuing one if needed.

        context_text: the occurrence with its neighbouring characters, normally one before and one after
        (`.sara_` for `light.sara_room`). When the value sits inside an identifier, the lower-case identifier form
        (`person_2`) is used. Stand-in kinds (ip, mac, email) ignore it."""
        kind = (kind or "secret").lower()
        with self._lock:
            if kind in STANDIN_KINDS:
                form = "standin"
            elif self._in_identifier(real, context_text):
                form = "id"
            else:
                form = "plain"
            found = self._by_real.get((form, real))
            if found is not None:
                return found
            if form == "standin":
                placeholder = self._new_standin(real, kind)
                if placeholder is None:          # ranges used up (or not a valid IP): fall back to generic
                    form = "plain"
                    found = self._by_real.get((form, real))
                    if found is not None:
                        return found
            if form != "standin":
                placeholder, number = self._new_generic(real, kind, form)
            else:
                number = None
            self._remember(placeholder, real, kind, form, number)
            self._dirty = True
            if not self._batch:
                self._vault._save(self)
            return placeholder

    def _in_identifier(self, real, context):
        if not context or not _ID_VALUE.match(real):
            return False
        if len(context) == len(real) + 2 and context[1:-1] == real:
            before, after = context[0], context[-1]
        else:
            at = context.find(real)
            if at < 0:
                return False
            before, after = context[:at][-1:], context[at + len(real):][:1]
        return bool((before and _ID_CHAR.match(before)) or (after and after != "." and _ID_CHAR.match(after)))

    def _free(self, candidate, case_insensitive=False):
        if candidate in self._by_placeholder:
            return False
        if case_insensitive and any(p.lower() == candidate.lower() for p in self._by_placeholder):
            return False
        if any(real == candidate for (_f, real) in self._by_real):
            return False
        if case_insensitive:
            if self._reserved_low is None:
                self._reserved_low = self._reserved.lower()
            return candidate.lower() not in self._reserved_low
        return candidate not in self._reserved

    def _next(self, counter):
        n = self._counters.get(counter, 0) + 1
        self._counters[counter] = n
        return n

    def _new_generic(self, real, kind, form):
        label = _kind_label(kind)
        shared = self._numbers.get((label, real.casefold()))

        def make(n):
            return label.lower() + "_" + str(n) if form == "id" else "__" + label + "_" + str(n) + "__"

        if shared is not None and self._free(make(shared)):
            return make(shared), shared
        while True:
            n = self._next(label)
            if self._free(make(n)):
                return make(n), n

    def _new_standin(self, real, kind):
        if kind == "email":
            while True:
                n = self._next("email")
                cand = "user%d@example.com" % n
                if self._free(cand, case_insensitive=True):
                    return cand
        if kind == "mac":
            parts = _MAC_SPLIT.split(real)
            sep = "-" if "-" in real else ":"
            upper = real.upper() == real and any(c.isalpha() for c in real)
            groups = max(len(parts), 6)
            while True:
                n = self._next("mac")
                if n >= 1 << 24:
                    return None
                tail = [(n >> 16) & 255, (n >> 8) & 255, n & 255]
                octets = [2] + [0] * (groups - 4) + tail
                cand = sep.join("%02x" % o for o in octets)
                cand = cand.upper() if upper else cand
                if self._free(cand, case_insensitive=True):
                    return cand
        if kind == "ip":
            version = _ip_version(real)
            if version == 4:
                while True:
                    n = self._next("ipv4")
                    block, host = divmod(n - 1, 254)
                    if block >= len(_V4_RANGES):
                        return None
                    cand = _V4_RANGES[block] + str(host + 1)
                    if self._free(cand):
                        return cand
            if version == 6:
                while True:
                    n = self._next("ipv6")
                    cand = "2001:db8::%x" % n
                    if self._free(cand, case_insensitive=True):
                        return cand
        return None

    def _remember(self, placeholder, real, kind, form, number=None):
        self._by_placeholder[placeholder] = real
        self._by_real[(form, real)] = placeholder
        self._kinds[placeholder] = kind
        if number is not None:
            self._numbers.setdefault((_kind_label(kind), real.casefold()), number)

    @contextlib.contextmanager
    def batch(self):
        """Issue many placeholders and write the vault once at the end (anonymise_request uses it). Holds the
        session for the whole block, so a concurrent request of the same conversation can't interleave its
        reservation (reserve_existing) or placeholders with this one."""
        with self._lock:
            self._batch += 1
            try:
                yield self
            finally:
                self._batch -= 1
                if not self._batch and self._dirty:
                    self._vault._save(self)

    # ----- looking up -----

    def real_for(self, placeholder):
        """The real value behind a placeholder/stand-in issued in this conversation, else None."""
        with self._lock:
            real = self._by_placeholder.get(placeholder)
            if real is None and placeholder:
                low = placeholder.lower()
                for p, r in self._by_placeholder.items():
                    if self._kinds.get(p) in ("mac", "ip") and ":" in p and p.lower() == low:
                        return r
            return real

    def mappings(self):
        """{placeholder: real} for the restorer (a copy)."""
        with self._lock:
            return dict(self._by_placeholder)

    def kinds(self):
        """{placeholder: kind} (a copy)."""
        with self._lock:
            return dict(self._kinds)

    def is_issued(self, text):
        """True when `text` is a placeholder or stand-in this conversation issued (MAC/IPv6 compared without case)."""
        with self._lock:
            if text in self._by_placeholder:
                return True
            low = text.lower()
            return any(":" in p and p.lower() == low for p in self._by_placeholder)

    # ----- thinking blocks -----

    def note_blocks(self, fingerprints):
        """Remember thinking blocks that came from a provider in this conversation: only those may go back."""
        with self._lock:
            new = [f for f in fingerprints if f not in self._blocks]
            if new:
                self._blocks = (self._blocks + new)[-2000:]
                self._vault._save(self)

    def knows_block(self, fingerprint):
        with self._lock:
            return fingerprint in self._blocks

    def _export(self):
        with self._lock:
            items = []
            numbers = {}
            for (label, folded), n in self._numbers.items():
                numbers[(label, folded)] = n
            for (form, real), p in self._by_real.items():
                kind = self._kinds.get(p, "secret")
                n = numbers.get((_kind_label(kind), real.casefold())) if form != "standin" else None
                items.append({"p": p, "r": real, "k": kind, "f": form, "n": n})
            self._dirty = False
            return {"m": items, "c": dict(self._counters), "b": list(self._blocks)}


class Vault:
    """All conversations' sessions. `session(conv_id)` gives the (cached) Session and extends its expiry.

    data_dir: where vault.db lives (only when `box` is given). box: a secretbox.Box, or None for memory only.
    ttl_days: a conversation's mappings are deleted this long after its last use (`prune`, also run on open).
    clock: a time function, for tests."""

    def __init__(self, data_dir, box=None, ttl_days=7, clock=None):
        self._box = box
        self._ttl = float(ttl_days) * 86400.0
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._sessions = {}
        self._saved_at = {}
        self._db = None
        self.load_errors = 0           # rows that could not be decrypted (changed key): treated as missing
        if box is not None:
            os.makedirs(data_dir, exist_ok=True)
            path = os.path.join(data_dir, "vault.db")
            self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self._db.execute("CREATE TABLE IF NOT EXISTS vault (conv TEXT PRIMARY KEY, last_used REAL NOT NULL, "
                             "key_id TEXT, sealed TEXT NOT NULL)")
            self._db.execute("PRAGMA secure_delete=ON")
            self.prune()

    @staticmethod
    def _conv_key(conv_id):
        return hashlib.sha256(("vault:" + str(conv_id)).encode()).hexdigest()

    def session(self, conv_id):
        """The Session of conversation `conv_id` (created if new). Touching it extends its expiry."""
        conv_id = str(conv_id)
        now = self._clock()
        with self._lock:
            s = self._sessions.get(conv_id)
            if s is not None and now - s.last_used > self._ttl:
                self._drop(conv_id)
                s = None
            if s is None:
                s = Session(self, conv_id, self._load(conv_id, now))
                self._sessions[conv_id] = s
            s.last_used = now
            if self._db is not None and now - self._saved_at.get(conv_id, 0) > _SAVE_EVERY:
                self._touch(s)
            return s

    def _load(self, conv_id, now):
        if self._db is None:
            return None
        row = self._db.execute("SELECT last_used, sealed FROM vault WHERE conv = ?",
                               (self._conv_key(conv_id),)).fetchone()
        if not row:
            return None
        last_used, sealed = row
        if now - last_used > self._ttl:
            self._db.execute("DELETE FROM vault WHERE conv = ?", (self._conv_key(conv_id),))
            return None
        try:
            return json.loads(self._box.open_text(sealed, aad=self._conv_key(conv_id).encode()))
        except (ValueError, TypeError):
            self.load_errors += 1
            return None

    def _save(self, session):
        if self._db is None:
            session._export()          # clears the dirty flag
            return
        data = session._export()
        key = self._conv_key(session.conv_id)
        sealed = self._box.seal_text(json.dumps(data, separators=(",", ":")), aad=key.encode())
        with self._lock:
            self._db.execute("INSERT INTO vault (conv, last_used, key_id, sealed) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT(conv) DO UPDATE SET last_used = excluded.last_used, "
                             "key_id = excluded.key_id, sealed = excluded.sealed",
                             (key, session.last_used, getattr(self._box, "key_id", None), sealed))
            self._saved_at[session.conv_id] = self._clock()

    def _touch(self, session):
        key = self._conv_key(session.conv_id)
        self._db.execute("UPDATE vault SET last_used = ? WHERE conv = ?", (session.last_used, key))
        self._saved_at[session.conv_id] = self._clock()

    def _drop(self, conv_id):
        self._sessions.pop(conv_id, None)
        self._saved_at.pop(conv_id, None)
        if self._db is not None:
            self._db.execute("DELETE FROM vault WHERE conv = ?", (self._conv_key(conv_id),))

    def prune(self):
        """Delete conversations not used for ttl_days. Returns how many were removed."""
        now = self._clock()
        removed = 0
        with self._lock:
            for conv_id, s in list(self._sessions.items()):
                if now - s.last_used > self._ttl:
                    self._drop(conv_id)
                    removed += 1
            if self._db is not None:
                cur = self._db.execute("DELETE FROM vault WHERE last_used < ?", (now - self._ttl,))
                removed += max(cur.rowcount or 0, 0)
        return removed

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
