"""Export and import of the statistics and logs: the request records, the events, what cloud models cost, and which budget
warnings were already sent. So a new install, or one that lost its database, shows the same figures as before.

The file (*.jsonl.gz, readable with `gunzip -c`): JSON lines. The first says what is in it, in words too; then one line for
each record {"t": table, "r": {column: value}}; the last one holds a checksum of everything before it.

Never in it: the text of any request or answer, API keys, settings, and the encrypted store of private values. Three texts of
a record can still tell something about people, so the file names them, and private=False leaves them out: who asked, what
events say (names of keys and machines, addresses), and error messages, in which a model server may quote a request.

Export reads one moment of the database while requests go on (SQLite's WAL) and streams, so its size doesn't matter.
Import has two halves. check() reads the whole file into a small database of its own and says what would be added; nothing is
changed. apply() then adds it in one transaction, after a copy of the database: all or nothing. It only ever adds: every
record has a name of its own (uid), and one that is there already stays as it is. Imported records keep their time, so they
count in the figures and budgets of their own day, and what is older than the proxy keeps anyway isn't added.

Standard library only, Python 3.9+.
"""
import gzip
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time

from store import EVENT_RETENTION_DAYS, RETENTION_DAYS, name_records, old_uid

NAME = "llmproxy-history"
FORMAT = 1
TABLES = {"requests": "uid", "events": "uid", "cloud_spend": "reservation_id", "budget_alerts": None}     # table -> its name column
LEFT_OUT = {"requests": ("requested", "tried", "client", "error", "tag", "ip", "account", "category"), "cloud_spend": ("account",)}   # private=False
MAX_LINE = 64 * 1024
MAX_ROWS = 20_000_000
MAX_BYTES = 8 * 1024 ** 3           # unpacked
AHEAD = 3600                        # a record may be this many seconds in the future (clocks differ)
KEEP_COPIES = 2
KEEP_CHECKED = 3600                 # seconds: a file that was checked and not imported is forgotten

HOLDS = ["Every request: time, model, machine, tokens, waiting time, speed, cost and result",
         "What cloud models cost, and which budget warnings were sent"]
HOLDS_PRIVATE = ["PRIVATE: who asked: names of API keys and clients, and their addresses in your network",
                 "PRIVATE: events: names and addresses of machines, names of keys, reasons why something stayed local",
                 "PRIVATE: error messages, in which a model server may quote a piece of a request"]
NOT_IN = ["No text of any request or answer (apart from a piece that an error message may quote), no API key, no settings, nothing from the store of hidden values"]
HOLDS_LESS = ["Without who asked, events and error messages; machines are called by their name for sharing or a number"]


class Refused(ValueError):
    """The file can't be imported. The text says why, for the owner."""


def _connect(path, **kw):
    c = sqlite3.connect(path, timeout=30, isolation_level=None, **kw)
    c.row_factory = sqlite3.Row
    return c


def _columns(c, table, schema="main"):
    return {r[1]: (r[2] or "TEXT").split()[0].upper() for r in c.execute(f"PRAGMA {schema}.table_info({table})")}


def _have(c):
    return [t for t in TABLES if _columns(c, t)]


def name_all(path):
    """Every record needs a name that is the same in every copy of the database. Spending can be without a reservation id."""
    c = _connect(path)
    try:
        name_records(c)
        if "cloud_spend" in _have(c):
            c.create_function("old_uid", -1, old_uid, deterministic=True)
            c.execute("UPDATE cloud_spend SET reservation_id = 'old-' || old_uid(id, ts, model, tokens_in, tokens_out, cost_usd) WHERE reservation_id IS NULL AND settled = 1")
    finally:
        c.close()


# ---------------------------------------------------------------- export
def export(path, version, private=True, machine=None, now=None):
    """Yields the file, piece by piece. machine(backend_id, backend) -> the name for sharing (for private=False)."""
    name_all(path)
    c = _connect(path)
    pack, digest, out = None, hashlib.sha256(), []

    class Sink:
        def write(self, data):
            out.append(bytes(data))
            return len(data)

        def flush(self):
            pass

    def line(obj, last=False):
        raw = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if not last:
            digest.update(raw)
        pack.write(raw)

    def ready(least=1 << 16):
        if sum(map(len, out)) >= least:
            piece = b"".join(out)
            out.clear()
            return piece
        return b""

    try:
        c.execute("BEGIN")                                 # one moment of the database, whatever is written meanwhile
        tables = {}
        for t in _have(c):
            if t == "events" and not private:
                continue
            where = " WHERE settled = 1" if t == "cloud_spend" else ""
            n, a, b = c.execute(f"SELECT COUNT(*), MIN(ts), MAX(ts) FROM {t}{where}").fetchone()
            tables[t] = {"rows": n, "from": int(a) if a else None, "to": int(b) if b else None}
        pack = gzip.GzipFile(filename="", mode="wb", fileobj=Sink(), compresslevel=5, mtime=0)
        line({"format": NAME, "format_version": FORMAT, "made_by": f"LocalLLMProxy {version}", "made_at": int(now or time.time()), "private": bool(private),
              "holds": HOLDS + (HOLDS_PRIVATE if private else HOLDS_LESS) + NOT_IN, "tables": tables})
        counts = {}
        for t in tables:
            skip = {"id", "settled"} | (set() if private else set(LEFT_OUT.get(t, ())))
            where = " WHERE settled = 1" if t == "cloud_spend" else ""
            counts[t] = 0
            for r in c.execute(f"SELECT * FROM {t}{where} ORDER BY ts"):
                row = {k: r[k] for k in r.keys() if r[k] is not None and k not in skip}
                if t == "requests" and not private and ("backend" in row or "backend_id" in row):
                    row["backend"] = machine(row.pop("backend_id", None), row.get("backend")) if machine else "Machine"
                line({"t": t, "r": row})
                counts[t] += 1
                piece = ready()
                if piece:
                    yield piece
        line({"t": "end", "rows": counts, "sha256": digest.hexdigest()}, last=True)
        pack.close()
        yield b"".join(out)
    finally:
        c.close()


# ---------------------------------------------------------------- import
def _value_ok(kind, v):
    if v is None:
        return True
    if kind.startswith("INT"):
        return isinstance(v, int) and not isinstance(v, bool) and abs(v) < 1 << 53
    if kind.startswith("REAL"):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) < 1e15
    return isinstance(v, str) and len(v) <= 4000 and "\0" not in v


def _lines(path):
    """(raw line, object), with limits. Raises Refused for a file that is no whole gzip file of JSON lines."""
    total = 0
    try:
        with gzip.open(path, "rb") as f:
            while True:
                raw = f.readline(MAX_LINE + 1)
                if not raw:
                    return
                total += len(raw)
                if len(raw) > MAX_LINE or total > MAX_BYTES:
                    raise Refused("The file is not an export of this proxy: a line or the whole is too large.")
                if not raw.endswith(b"\n"):
                    raise Refused("The file is cut off. Copy or download it again.")
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    raise Refused("The file is damaged or not an export of this proxy.") from None
                if not isinstance(obj, dict):
                    raise Refused("The file is damaged or not an export of this proxy.")
                yield raw, obj
    except EOFError:
        raise Refused("The file is cut off. Copy or download it again.") from None
    except (OSError, gzip.zlib.error) as e:
        if isinstance(e, OSError) and e.errno:             # the disk, not the file
            raise
        raise Refused("The file is damaged or not an export of this proxy.") from None


class History:
    """Imports for one database. One at a time."""

    def __init__(self, path, data_dir, version, store=None):
        self.path, self.data_dir, self.version, self.store = path, data_dir, version, store
        self.lock = threading.Lock()
        self.checked = None                                # {"id", "db", "until", ...} of the file checked last
        self.forget(leftovers=True)

    def _here(self, name):
        return os.path.join(self.data_dir, name)

    def forget(self, leftovers=False):
        """Delete the checked file."""
        old, self.checked = self.checked, None
        for name in ([os.path.basename(old["db"])] if old else []) + ([n for n in os.listdir(self.data_dir) if n.startswith("import-")] if leftovers else []):
            for end in ("", "-journal", "-wal", "-shm"):
                try:
                    os.remove(self._here(name + end))
                except OSError:
                    pass

    def upload_path(self):
        """Where the file is put while it arrives (deleted by check())."""
        path = self._here(f"import-{secrets.token_hex(6)}.gz")
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return path

    def _room(self, need):
        free = shutil.disk_usage(self.data_dir).free
        if free < need + 200 * 1024 ** 2:
            raise Refused(f"Not enough room on the disk: this needs {(need >> 20) + 200} MB, {free >> 20} MB are free.")

    def check(self, upload):
        """Reads the whole file and says what is in it and what would be added: {"id", "file": its first line, "tables": {...}}."""
        with self.lock:
            self.forget()
            name_all(self.path)
            db = self._here(f"import-{secrets.token_hex(6)}.db")
            os.close(os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            try:
                self._room(os.path.getsize(upload) * 12)
                head = self._read(upload, db)
                self.checked = {"id": secrets.token_hex(8), "db": db, "until": time.time() + KEEP_CHECKED, "head": head}
                return {"id": self.checked["id"], "file": head, "tables": self._compare()}
            except BaseException:
                self.checked = {"db": db}
                self.forget()
                raise
            finally:
                try:
                    os.remove(upload)
                except OSError:
                    pass

    def _read(self, upload, db):
        main = _connect(self.path)
        try:
            known = {t: {k: v for k, v in _columns(main, t).items() if k not in ("id", "settled")} for t in _have(main)}
        finally:
            main.close()
        c = _connect(db)
        try:
            c.execute("PRAGMA journal_mode=OFF")
            c.execute("PRAGMA synchronous=OFF")
            c.execute("BEGIN")
            for t, cols in known.items():
                c.execute(f"CREATE TABLE {t} ({', '.join(f'{k} {v}' for k, v in cols.items())})")
            digest, head, end, counts = hashlib.sha256(), None, None, {}
            for raw, obj in _lines(upload):
                if head is None:
                    head = self._head(obj)
                    digest.update(raw)
                    continue
                if end is not None:
                    raise Refused("The file was changed: something follows its end.")
                if obj.get("t") == "end":
                    end = obj
                    continue
                digest.update(raw)
                t, row = obj.get("t"), obj.get("r")
                if t not in known or not isinstance(row, dict) or not self._row_ok(t, row, known[t]):
                    raise Refused(f"The file is damaged: record {sum(counts.values()) + 1} can't be understood.")
                counts[t] = counts.get(t, 0) + 1
                if sum(counts.values()) > MAX_ROWS:
                    raise Refused("The file holds more records than this proxy can take.")
                c.execute(f"INSERT INTO {t} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            if head is None:
                raise Refused("The file is empty.")
            if end is None:
                raise Refused("The file is cut off: its last line is missing. Copy or download it again.")
            if end.get("sha256") != digest.hexdigest() or {k: v for k, v in (end.get("rows") or {}).items() if v} != counts:
                raise Refused("The file was changed or damaged: its checksum doesn't fit.")
            for t, name in TABLES.items():
                if t in known and name:
                    c.execute(f"CREATE INDEX staged_{t} ON {t}({name})")
            c.execute("COMMIT")
            return head
        finally:
            c.close()

    @staticmethod
    def _head(obj):
        v = obj.get("format_version")
        if obj.get("format") != NAME or not isinstance(v, int):
            raise Refused("This is not an export of this proxy.")
        if v > FORMAT:
            raise Refused(f"The file was made by a newer version ({str(obj.get('made_by'))[:60]}). Update this proxy first, then import it.")
        tables = obj.get("tables") if isinstance(obj.get("tables"), dict) else {}
        return {"made_by": str(obj.get("made_by"))[:60], "made_at": obj.get("made_at") if isinstance(obj.get("made_at"), int) else None, "private": bool(obj.get("private")),
                "holds": [str(x)[:200] for x in obj.get("holds") or []][:12] if isinstance(obj.get("holds"), list) else [],
                "tables": {t: {k: x for k, x in tables[t].items() if k in ("rows", "from", "to") and (x is None or isinstance(x, int))}
                           for t in TABLES if isinstance(tables.get(t), dict)}}

    @staticmethod
    def _row_ok(t, row, cols):
        if not all(k in cols and _value_ok(cols[k], v) for k, v in row.items()):
            return False
        ts, name = row.get("ts"), TABLES[t]
        if not isinstance(ts, (int, float)) or ts < 1e9:
            return False
        if t == "budget_alerts":
            return isinstance(row.get("limit_id"), str) and isinstance(row.get("period_key"), str) and isinstance(row.get("level"), int)
        return isinstance(row.get(name), str) and re.match(r"^[\w\-]{8,64}$", row[name]) is not None

    @staticmethod
    def _limits(t, now):
        days = {"requests": RETENTION_DAYS, "events": EVENT_RETENTION_DAYS}.get(t)
        return (now - days * 86400 if days else 0), now + AHEAD

    def _compare(self, c=None, now=None):
        """For each table: how many records are new, there already (differs: with other contents), too old, or in the future."""
        own = c is None
        now = now or time.time()
        if own:
            if self.store is not None:
                self.store.flush()
            c = _connect(self.path)
            c.execute("ATTACH ? AS staged", (self.checked["db"],))
        try:
            out = {}
            for t, name in TABLES.items():
                cols = _columns(c, t, "staged")
                if not cols:
                    continue
                oldest, newest = self._limits(t, now)
                n = c.execute(f"SELECT COUNT(*) FROM staged.{t}").fetchone()[0]
                if not n:
                    continue
                same = f"m.{name} = s.{name}" if name else "m.limit_id = s.limit_id AND m.period_key = s.period_key AND m.level = s.level"
                there = c.execute(f"SELECT COUNT(*) FROM staged.{t} s JOIN main.{t} m ON {same}").fetchone()[0]
                differs = c.execute(f"SELECT COUNT(*) FROM staged.{t} s JOIN main.{t} m ON {same} WHERE " + " OR ".join(
                    f"(s.{k} IS NOT NULL AND m.{k} IS NOT s.{k})" for k in cols if k not in ("backend", "backend_id"))).fetchone()[0]
                gone = f"NOT EXISTS (SELECT 1 FROM main.{t} m WHERE {same})"
                old = c.execute(f"SELECT COUNT(*) FROM staged.{t} s WHERE s.ts < ? AND {gone}", (oldest,)).fetchone()[0]
                future = c.execute(f"SELECT COUNT(*) FROM staged.{t} s WHERE s.ts > ? AND {gone}", (newest,)).fetchone()[0]
                twice = 0
                if name:
                    twice = n - c.execute(f"SELECT COUNT(DISTINCT {name}) FROM staged.{t}").fetchone()[0]
                out[t] = {"in_file": n, "new": max(0, n - there - old - future - twice), "there": there, "differs": differs, "too_old": old, "future": future}
            return out
        finally:
            if own:
                c.close()

    def apply(self, wanted, now=None):
        """Adds the checked file: {"added": {table: rows}, "copy": file name of the copy made before}."""
        with self.lock:
            k = self.checked
            if not k or k.get("id") != wanted or k["until"] < time.time():
                self.forget()
                raise Refused("Choose the file again: it was checked too long ago, or another one was checked since.")
            now = now or time.time()
            if self.store is not None:
                self.store.flush()
            self._room(os.path.getsize(self.path) + 2 * os.path.getsize(k["db"]))
            copy = self._copy(now)
            c = _connect(self.path)
            try:
                c.execute("ATTACH ? AS staged", (k["db"],))
                c.execute("BEGIN IMMEDIATE")
                try:
                    added = {}
                    for t, name in TABLES.items():
                        cols = [x for x in _columns(c, t, "staged") if x in _columns(c, t)]
                        if not cols:
                            continue
                        oldest, newest = self._limits(t, now)
                        settled = (", settled", ", 1") if t == "cloud_spend" else ("", "")
                        cur = c.execute(f"INSERT OR IGNORE INTO main.{t} ({', '.join(cols)}{settled[0]}) SELECT {', '.join(cols)}{settled[1]} FROM staged.{t} "
                                        "WHERE ts >= ? AND ts <= ? ORDER BY ts", (oldest, newest))
                        added[t] = cur.rowcount
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
            finally:
                c.close()
            self.forget()
            return {"added": added, "copy": os.path.basename(copy)}

    def _copy(self, now):
        path = self._here(time.strftime("before-import-%Y%m%d-%H%M%S.db", time.localtime(now)))
        n = 1
        while os.path.exists(path):
            n += 1
            path = re.sub(r"(?:-\d)?\.db$", f"-{n}.db", path)
        part = path + ".part"
        os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        a, b = _connect(self.path), sqlite3.connect(part)
        try:
            a.backup(b)
        finally:
            a.close()
            b.close()
        os.replace(part, path)
        copies = sorted((n for n in os.listdir(self.data_dir) if re.match(r"^before-import-[\d\-]+\.db$", n)), key=lambda n: os.path.getmtime(self._here(n)))
        for n in copies[:-KEEP_COPIES]:
            os.remove(self._here(n))
        return path
