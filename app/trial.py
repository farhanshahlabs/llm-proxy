"""Trial mode: what would leave for a cloud model, looked at with real requests while nothing leaves (LocalLLMProxy 4.10).

Before cloud models are switched on, the best way to judge the privacy check is one's own data. In trial mode a request
for a cloud model is answered by a local model at once, and goes through the whole check afterwards, in the background.
On a wish the same is done with what the programs that may use the cloud ask of local models anyway.

What is kept of it: the request as it would have been sent, the verdict and the reason, for 7 days and at most MOST of
them, encrypted with the vault key. A name that the check missed can be read in it; that is what it is for. The values
that were hidden are never written down: their placeholders live in the memory only.

This module never sends anything and knows nobody who could. CloudGateway.may_send() is asked again right before a
request leaves, so that trial mode holds also for a request that began before it was switched on.
"""
import collections
import json
import queue
import sqlite3
import threading
import time
import zlib

DAYS = 7
MOST = 500      # records; the oldest go first
WAITING = 20    # requests that wait for their check; more are answered all the same, and only counted
_AAD = b"trial"


class Records:
    def __init__(self, db_path, box, clock=time.time):
        self.path, self.box, self.clock = db_path, box, clock
        self.lock = threading.Lock()
        self._do(lambda c: c.execute("""CREATE TABLE IF NOT EXISTS trial_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER,
                                        client TEXT, asked TEXT, source TEXT, verdict TEXT, counts TEXT, sealed BLOB)"""))

    def _do(self, fn, clean=False):
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                if clean:
                    c.execute("PRAGMA secure_delete=ON")          # overwritten, not only forgotten
                out = fn(c)
                c.commit()
                if clean:
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                return out
            finally:
                c.close()

    def add(self, client, asked, source, verdict, counts=None, request=None, reason=None):
        # The reason too: it can quote an answer of the checking model.
        sealed = self.box.seal(zlib.compress(json.dumps({"request": request, "reason": reason}, ensure_ascii=False).encode("utf-8", "surrogatepass"), 6), _AAD)
        return self._do(lambda c: c.execute("INSERT INTO trial_log (ts, client, asked, source, verdict, counts, sealed) VALUES (?,?,?,?,?,?,?)",
                                     (int(self.clock()), client, asked, source, verdict, json.dumps(counts or {}), sealed)).lastrowid)

    def prune(self):
        def old(c):
            c.execute("DELETE FROM trial_log WHERE ts < ? OR id NOT IN (SELECT id FROM trial_log ORDER BY id DESC LIMIT ?)",
                      (int(self.clock()) - DAYS * 86400, MOST))
        self._do(old, clean=True)

    def clear(self):
        self._do(lambda c: c.execute("DELETE FROM trial_log"), clean=True)

    def _open(self, r, full):
        e = {k: r[k] for k in ("id", "ts", "client", "asked", "source", "verdict")}
        e["counts"] = json.loads(r["counts"] or "{}")
        try:
            kept = json.loads(zlib.decompress(self.box.open(r["sealed"], _AAD)).decode("utf-8", "surrogatepass"))
        except ValueError:                                         # the vault key was changed since
            kept = {"request": None, "reason": "it can't be read any more: the vault key was changed"}
        e["reason"] = kept["reason"]
        if full:
            e["request"] = kept["request"]
        return e

    def list(self, limit=50, entry_id=None):
        """The newest first. Only one that is asked for by its number comes with its request."""
        since = int(self.clock()) - DAYS * 86400

        def read(c):
            c.row_factory = sqlite3.Row
            if entry_id is not None:
                return c.execute("SELECT * FROM trial_log WHERE id = ? AND ts >= ?", (int(entry_id), since)).fetchall()
            return c.execute("SELECT * FROM trial_log WHERE ts >= ? ORDER BY id DESC LIMIT ?", (since, int(limit))).fetchall()
        return [self._open(r, entry_id is not None) for r in self._do(read)]

    def summary(self):
        since = int(self.clock()) - DAYS * 86400
        rows = self._do(lambda c: c.execute("SELECT verdict, counts FROM trial_log WHERE ts >= ?", (since,)).fetchall())
        verdicts, hidden = collections.Counter(v for v, _ in rows), collections.Counter()
        for _, counts in rows:
            hidden.update(json.loads(counts or "{}"))
        return {"checked": len(rows), "sent": verdicts["sent"], "anonymised": verdicts["anonymised"], "kept_local": verdicts["kept_local"],
                "hidden": dict(hidden.most_common())}


class Trial:
    """One request at a time goes through `check(body, conv, asked, source, need)` -> (body, report); what comes out is written down."""

    def __init__(self, records, check, running, changed=None, kept=(), words=None):
        """words(request, client, asked, number of the record): notes its words (firsts.py)."""
        self.records, self.check, self.running, self.kept, self.words = records, check, running, kept, words
        self.changed = changed or (lambda: None)
        self.waiting = queue.Queue(maxsize=WAITING)
        self.missed = 0            # not checked, because too many were waiting; since the start of the proxy
        self._busy = False
        self._thread, self._lock = None, threading.Lock()

    def look(self, body, conv, client, asked, source, need=0):
        """Checks it later. The body is copied, because the caller goes on working with it."""
        if source == "local" and self.waiting.qsize():             # these are extra work for the machines: only while there is no other
            self.missed += 1
            return False
        try:
            self.waiting.put_nowait((json.loads(json.dumps(body)), conv, client, asked, source, need))
        except queue.Full:
            self.missed += 1
            return False
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="trial", daemon=True)
                self._thread.start()
        return True

    def in_line(self):
        return self.waiting.qsize() + (1 if self._busy else 0)

    def _work(self):
        while True:
            item = self.waiting.get()
            self._busy = True
            try:
                if self.running():
                    self._one(*item)
            except Exception:  # noqa: BLE001 - a full disk must not end the trial
                self.missed += 1
            finally:
                self._busy = False
                item = None

    def _one(self, body, conv, client, asked, source, need):
        try:
            out, report = self.check(body, conv, source, need)
        except self.kept as k:
            row = {"verdict": "kept_local", "reason": k.reason}
        except Exception as e:  # noqa: BLE001 - whatever can't be checked would not have been sent either
            row = {"verdict": "kept_local", "reason": f"the check failed ({type(e).__name__})"}
        else:
            row = {"verdict": report["verdict"], "counts": report.get("counts"), "request": out}
        if self.running():                                         # switched off and emptied meanwhile: nothing comes after that
            number = self.records.add(client, asked, source, **row)
            if self.words and row.get("request") is not None:
                self.words(row["request"], client, asked, number)
            self.records.prune()
            self.changed()
