"""Signing in with the admin key: sessions of their own for each browser, and a brake for somebody who tries out keys.

The brake can't lock the owner out. Behind Docker everybody may come from the same address, so an address is never blocked: from the sixth
wrong key on, whoever comes from there with a key waits a second for the answer, two at a time. A signed-in browser needs no key, and a
program that had the right key before goes on without waiting."""
import collections
import contextlib
import hashlib
import hmac
import secrets
import threading
import time

import keep

FREE = 5                    # different wrong keys from one address in 10 minutes that cost nothing
UNKNOWN = 30                # different unknown keys to /v1: after them, none from there is compared with the admin key
WINDOW = 600
PAUSE = 1.0
AT_ONCE = 2
LASTS = 30 * 86400          # a session ends that long after it was last used
MOST = 200                  # sessions


def _hash(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


class Busy(Exception):
    """Too many keys are being tried from this address right now."""


class SignIn:
    def __init__(self, admin_key, path, tell=lambda text: None, clock=time.time, pause=PAUSE):
        """path: the file with the sessions, or None. tell(text): for the activity log."""
        self.key, self.path, self.tell, self.clock, self.pause = admin_key, path, tell, clock, pause
        self._lock = threading.Lock()
        self._wrong = collections.defaultdict(collections.OrderedDict)      # address -> {hash of a wrong key: when}
        self._unknown = collections.defaultdict(collections.OrderedDict)    # the same for keys to /v1
        self._good = {}                                                     # (address, program) that had the right key -> when
        self._waiting = collections.Counter()
        self._told = {}
        self._mark = _hash("llmproxy-sessions:" + admin_key)[:16]           # another admin key ends all sessions
        self._sessions, self._saved = {}, 0
        if path and admin_key:
            with contextlib.suppress(OSError, ValueError):
                d = keep.read(path, start_new=True)[0] or {}
                if d.get("key") == self._mark:
                    self._sessions = {k: float(v) for k, v in (d.get("sessions") or {}).items()}

    # ---- keys
    @staticmethod
    def _recent(book, now):
        while book and next(iter(book.values())) < now - WINDOW:
            book.popitem(last=False)
        return len(book)

    @staticmethod
    def _note(book, key, now):
        book.pop(key, None)
        book[key] = now
        while len(book) > 1000:
            book.popitem(last=False)

    def _tidy(self, now):
        for books in (self._wrong, self._unknown):
            if len(books) > 1000:
                for a in [a for a, b in books.items() if not self._recent(b, now)]:
                    del books[a]
        if len(self._good) > 1000:
            self._good = {k: t for k, t in self._good.items() if t > now - 86400}

    def right(self, given, address, program=""):
        """Is that the admin key? Somebody says it is one. Raises Busy."""
        now, who = self.clock(), (address, program)
        with self._lock:
            self._tidy(now)
            slow = self._recent(self._wrong[address], now) >= FREE and self._good.get(who, 0) < now - 86400
            if slow:
                if self._waiting[address] >= AT_ONCE:
                    raise Busy()
                self._waiting[address] += 1
        if slow:
            time.sleep(self.pause)
        ok = hmac.compare_digest(given.encode("utf-8", "surrogatepass"), self.key.encode())
        tell = False
        with self._lock:
            if slow:
                self._waiting[address] -= 1
                if not self._waiting[address]:
                    del self._waiting[address]
            if ok:
                self._good[who] = now
            else:
                self._note(self._wrong[address], _hash(given), now)
                self._good.pop(who, None)
                tell = self._told.get(address, 0) < now - 60
                if tell:
                    self._told = {a: t for a, t in self._told.items() if t > now - 60}
                    self._told[address] = now
        if tell:
            self.tell(f"wrong admin key from {address}")
        return ok

    def right_quietly(self, given, address, program=""):
        """The same for a key that need not be meant as the admin's: a client's key to /v1. Never waits."""
        now, who = self.clock(), (address, program)
        with self._lock:
            self._tidy(now)
            if self._recent(self._unknown[address], now) >= UNKNOWN and self._good.get(who, 0) < now - 86400:
                return False
        ok = hmac.compare_digest(given.encode("utf-8", "surrogatepass"), self.key.encode())
        with self._lock:
            if ok:
                self._good[who] = now
            else:
                self._note(self._unknown[address], _hash(given), now)
        return ok

    # ---- sessions
    def begin(self):
        """A new session: its cookie."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._sessions[_hash(token)] = now
            self._clean(now)
            while len(self._sessions) > MOST:
                del self._sessions[min(self._sessions, key=self._sessions.get)]
            self._save(now)
        return token

    def known(self, token):
        if not token:
            return False
        h = _hash(token)
        with self._lock:
            now, used = self.clock(), self._sessions.get(h)
            if used is None or used < now - LASTS:
                return False
            self._sessions[h] = now
            if self._saved < now - 3600:
                self._clean(now)
                self._save(now)
            return True

    def end(self, token=None):
        """This session, or with None all of them."""
        with self._lock:
            if token is None:
                self._sessions = {}
            else:
                self._sessions.pop(_hash(token), None)
            self._save(self.clock())

    def _clean(self, now):
        self._sessions = {k: t for k, t in self._sessions.items() if t >= now - LASTS}

    def _save(self, now):
        self._saved = now
        if self.path:
            with contextlib.suppress(OSError):           # a full disk: then they last until the proxy stops
                keep.write(self.path, {"key": self._mark, "sessions": self._sessions}, only_this=True)
