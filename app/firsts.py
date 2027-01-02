"""Words and field names that left for a cloud model for the first time (LocalLLMProxy 4.11).

The privacy check can miss a name it doesn't know. Nobody reads whole requests to find one, but after a few days hardly any word in them is new:
then a short list of the new ones shows what to look at. One press adds a word to those that are always hidden.

What is kept: each word once, with when it left first and last, the client, the model and the number of the record it was in. All of it in one piece,
encrypted with the vault key. A word is deleted 7 days after it left last, which is when the last record that has it goes too. So "for the first
time" means: not in the 7 days before. In trial mode the same is done with what would have left.

Words are read after the request was answered, by one thread: nobody waits for it.
"""
import json
import queue
import re
import sqlite3
import threading
import time
import unicodedata
import zlib

DAYS = 7
MOST = 20000        # words and fields; those that left longest ago go first
WAITING = 30        # requests whose words are still to be read; more are only counted
LONGEST = 60        # letters; what is longer is no word, and a check of its own looks for random strings
_AAD = b"firsts"
# Marks that belong to a letter are no letters to Python: accents, vowel signs of India and Thailand, joiners.
_IN = r"\w\u0300-\u036f\u0591-\u05c7\u064b-\u065f\u0900-\u0dff\u0e00-\u0eff\u200c\u200d"
_WORD = re.compile(rf"[{_IN}]+(?:[-'\u2019][{_IN}]+)*")
_PLACEHOLDER = re.compile(r"__[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+__")
_DATA = re.compile(r"data:[\w/+.;=-]{1,100};base64,[A-Za-z0-9+/=_-]*")
_FIELD = re.compile(rf"[\"']([{_IN}][{_IN} .-]{{0,58}}[{_IN}])[\"'][ \t]{{0,8}}:")
_LETTER = re.compile(r"[^\W\d_]")


def _key(text):
    return unicodedata.normalize("NFKC", text).casefold()


def words_of(texts):
    """{(kind, key): [text, plain]} of [(path, text, light)]. plain: written in small letters somewhere, so most likely no name."""
    found = {}

    def put(kind, text):
        if not (2 <= len(text) <= LONGEST and _LETTER.search(text)):
            return
        plain = text == text.lower() and text != text.upper() and not any(c.isdigit() for c in text)
        k = (kind, _key(text))
        if k not in found:
            found[k] = [text, plain]
        elif plain:
            found[k][1] = True

    for path, text, light in texts:
        if light:                                  # ids of messages and tool calls: random by design
            continue
        if path.endswith("{key}"):
            put("field", text.strip())
            continue
        text = _DATA.sub(" ", _PLACEHOLDER.sub(" ", text))
        for m in _FIELD.finditer(text):
            put("field", m.group(1))
        for m in _WORD.finditer(text):
            w = m.group().strip("_")
            put("word", w[:-2] if w[-2:] in ("'s", "\u2019s") else w)
    return found


class Firsts:
    def __init__(self, db_path, box, texts, changed=None, clock=time.time):
        """texts(body) -> [(path, text, light)], every string of a request."""
        self.path, self.box, self.texts, self.clock = db_path, box, texts, clock
        self.changed = changed or (lambda: None)
        self.lock = threading.RLock()
        self.waiting = queue.Queue(maxsize=WAITING)
        self.missed = 0
        self._busy, self._thread = False, None
        self._do(lambda c: c.execute("CREATE TABLE IF NOT EXISTS cloud_firsts (id INTEGER PRIMARY KEY CHECK (id = 1), sealed BLOB)"))
        self._all, self._no, self._seen = self._load()     # {(kind, key): entry}, the number of the newest, the newest that was looked at

    # ------------------------------------------------------------------ on the disk
    def _do(self, fn):
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                c.execute("PRAGMA secure_delete=ON")       # overwritten, not only forgotten
                out = fn(c)
                c.commit()
                return out
            finally:
                c.close()

    def _load(self):
        row = self._do(lambda c: c.execute("SELECT sealed FROM cloud_firsts").fetchone())
        try:
            d = json.loads(zlib.decompress(self.box.open(row[0], _AAD)).decode("utf-8", "surrogatepass")) if row else {}
            return {(e["kind"], _key(e["text"])): e for e in d.get("all") or []}, int(d.get("no") or 0), int(d.get("seen") or 0)
        except (ValueError, KeyError, TypeError, zlib.error):     # the vault key was changed since: it can't be read any more
            return {}, 0, 0

    def _save(self, clean=False):
        with self.lock:
            text = json.dumps({"all": list(self._all.values()), "no": self._no, "seen": self._seen}, ensure_ascii=False, separators=(",", ":"))
            sealed = self.box.seal(zlib.compress(text.encode("utf-8", "surrogatepass"), 3), _AAD)
            self._do(lambda c: c.execute("INSERT OR REPLACE INTO cloud_firsts (id, sealed) VALUES (1, ?)", (sealed,)))
            if clean:
                self._do(lambda c: None)
                c = sqlite3.connect(self.path, timeout=10)
                try:
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    c.close()

    # ------------------------------------------------------------------ reading requests
    def look(self, body, client, model, record=None, trial=False):
        """Reads its words later. `body` is the request as it left; nobody may change it afterwards."""
        try:
            self.waiting.put_nowait((body, client, model, record, trial, int(self.clock())))
        except queue.Full:
            self.missed += 1
            return
        with self.lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="firsts", daemon=True)
                self._thread.start()

    def in_line(self):
        return self.waiting.qsize() + (1 if self._busy else 0)

    def _work(self):
        unsaved = new = False
        while True:
            item = self.waiting.get()
            self._busy = True
            try:
                added, hour = self._take(*item)
                unsaved, new = unsaved or added or hour, new or added
                if unsaved and self.waiting.empty():
                    self._save()
                    if new:
                        self.changed()
                    unsaved = new = False
            except Exception:  # noqa: BLE001 - a full disk or an odd request must not end it
                self.missed += 1
            finally:
                self._busy = False
                item = None

    def _take(self, body, client, model, record, trial, now):
        found = words_of(self.texts(body))
        added = hour = False
        with self.lock:
            for k, (text, plain) in found.items():
                e = self._all.get(k)
                if e is None or e["trial"] and not trial:       # only tried until now, and now it really left
                    self._no += 1
                    self._all[k] = {"no": self._no, "kind": k[0], "text": text, "plain": plain, "first": now, "last": now, "client": client, "model": model,
                                    "record": record, "trial": trial}
                    added = True
                    continue
                if plain and not e["plain"]:
                    e["plain"] = hour = True
                if not (trial and not e["trial"]):              # a trial doesn't keep alive what really left
                    hour = hour or now // 3600 != e["last"] // 3600
                    e["last"] = now
            self._trim(now)
        return added, hour

    def _trim(self, now):
        gone = [k for k, e in self._all.items() if e["last"] < now - DAYS * 86400]
        for k in gone:
            del self._all[k]
        if len(self._all) > MOST:
            for k in sorted(self._all, key=lambda k: (self._all[k]["last"], self._all[k]["no"]))[:len(self._all) - MOST]:
                del self._all[k]
        return bool(gone)

    # ------------------------------------------------------------------ what the page does
    def list(self, show="names", looked_at=False, find="", limit=100):
        """The newest first. names: words nobody wrote in small letters yet, and those of scripts without small letters."""
        since, find = int(self.clock()) - DAYS * 86400, _key(find.strip())
        with self.lock:
            live = [e for e in self._all.values() if e["last"] >= since]
            mine = {"names": lambda e: e["kind"] == "word" and not e["plain"], "words": lambda e: e["kind"] == "word", "fields": lambda e: e["kind"] == "field"}
            new = {k: sum(1 for e in live if e["no"] > self._seen and f(e)) for k, f in mine.items()}
            rows = [e for e in live if mine[show](e) and (looked_at or e["no"] > self._seen) and (not find or find in _key(e["text"]))]
            rows.sort(key=lambda e: -e["no"])
            return {"entries": [{k: e[k] for k in ("no", "kind", "text", "first", "client", "model", "record", "trial")} for e in rows[:limit]], "total": len(rows),
                    "new": new, "newest": self._no, "missed": self.missed, "waiting": self.in_line(), "days": DAYS}

    def new_names(self, body, most=40):
        """Likely names in this request that never left in the last days. For a request that waits for a yes (asking.py)."""
        found = words_of(self.texts(body))
        with self.lock:
            return [t for k, (t, plain) in found.items() if k[0] == "word" and not plain and (k not in self._all or self._all[k]["trial"])][:most]

    def get(self, no):
        with self.lock:
            return next((dict(e) for e in self._all.values() if e["no"] == no), None)

    def drop(self, no):
        with self.lock:
            self._all = {k: e for k, e in self._all.items() if e["no"] != no}
            self._save(clean=True)
        self.changed()

    def seen(self, no):
        with self.lock:
            self._seen = max(self._seen, min(no, self._no))
            self._save()
        self.changed()

    def forget_trial(self):
        """The records of the trial were deleted: what was only in them goes too."""
        with self.lock:
            self._all = {k: e for k, e in self._all.items() if not e["trial"]}
            self._save(clean=True)
        self.changed()

    def prune(self):
        with self.lock:
            if self._trim(int(self.clock())):
                self._save(clean=True)
