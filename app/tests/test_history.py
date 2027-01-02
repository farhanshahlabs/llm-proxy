"""Export and import of statistics and logs (history.py): nothing lost, nothing twice, nothing half."""
import gzip
import hashlib
import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import budget  # noqa: E402
import history  # noqa: E402
import store as store_mod  # noqa: E402

PRICE = {"in": 1.0, "out": 2.0}


def data_without_ids(s):
    s = dict(s, recent=[{k: v for k, v in r.items() if k != "id"} for r in s["recent"]])
    s.pop("generated")
    return s


class Place:
    """A database as the proxy has it."""

    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, "requests.db")
        self.store = store_mod.Store(self.path)
        self.store.init()
        self.budgets = budget.Budgets(self.path, self.dir)
        self.history = history.History(self.path, self.dir, "9.9.9", self.store)

    def fill(self, n=300, seed=1, now=None):
        rnd, now = random.Random(seed), now or int(time.time())
        for i in range(n):
            self.store.log_request({
                "ts": now - rnd.randint(0, 80 * 86400), "requested": "chat", "model": rnd.choice(["org/a", "org/b"]), "backend": "Sara's Mac", "backend_id": "saras-mac",
                "status": rnd.choice(["ok", "ok", "ok", "error"]), "latency_ms": rnd.randint(1, 9000), "ttft_ms": rnd.randint(1, 900), "gen_ms": 500, "prompt_tokens": rnd.randint(1, 9999),
                "completion_tokens": rnd.randint(0, 900), "tag": rnd.choice(["alice", "bob"]), "ip": "192.168.7.21", "client": "192.168.7.21", "error": "Matti said no", "queue_ms": rnd.randint(0, 9999),
                "tried": ["saras-mac"], "findings": '{"person": 2}', "category": "chat"})
        for i in range(20):
            self.store.log_event("config", f"added machine Sara's Mac {i}")
        for i in range(5):
            rid, _ = self.budgets.reserve("gpt-6-luna", PRICE, 100, 100, account="acc-1", provider="openai")
            self.budgets.settle(rid, "acc-1", "openai", {"prompt_tokens": 100, "completion_tokens": 50}, model="gpt-6-luna", price=PRICE)
        self.budgets.reserve("gpt-6-luna", PRICE, 100, 100)                                    # still running: not history yet
        c = sqlite3.connect(self.path)
        c.execute("INSERT INTO budget_alerts VALUES ('lim1', '2026-12', 80, ?)", (now,))
        c.commit()
        c.close()
        self.store.flush()

    def export(self, **kw):
        return b"".join(history.export(self.path, "9.9.9", **kw))

    def upload(self, data):
        p = self.history.upload_path()
        with open(p, "wb") as f:
            f.write(data)
        return p

    def bring_in(self, data):
        seen = self.history.check(self.upload(data))
        return seen, self.history.apply(seen["id"])

    def all_rows(self):
        self.store.flush()
        c = sqlite3.connect(self.path)
        try:
            return {t: sorted(map(repr, c.execute(f"SELECT * FROM {t}").fetchall())) for t in history.TABLES}
        finally:
            c.close()

    def files(self):
        return sorted(n for n in os.listdir(self.dir) if n.startswith(("import", "before")))


def lines(data):
    return gzip.decompress(data).splitlines(keepends=True)


def sign(rows):
    """A file of these lines with a right last line."""
    body = b"".join(rows)
    counts = {}
    for r in rows[1:]:
        t = json.loads(r).get("t")
        counts[t] = counts.get(t, 0) + 1
    return gzip.compress(body + (json.dumps({"t": "end", "rows": counts, "sha256": hashlib.sha256(body).hexdigest()}) + "\n").encode())


class TestRoundTrip(unittest.TestCase):
    def test_into_an_empty_install(self):
        a, b = Place(self), Place(self)
        a.fill()
        seen, done = b.bring_in(a.export())
        self.assertEqual(done["added"], {"requests": 300, "events": 20, "cloud_spend": 5, "budget_alerts": 1})
        self.assertEqual({t: v["new"] for t, v in seen["tables"].items()}, done["added"])      # what it promised
        for span in ("24h", "30d", "all"):
            for group in ("backend", "tag"):
                self.assertEqual(data_without_ids(a.store.stats(span, group)), data_without_ids(b.store.stats(span, group)))
        self.assertAlmostEqual(a.budgets.spend("month"), b.budgets.spend("month"))
        self.assertEqual(a.store.machine_speeds(90), b.store.machine_speeds(90))

    def test_a_second_time_adds_nothing(self):
        a, b = Place(self), Place(self)
        a.fill()
        data = a.export()
        b.fill(50, seed=2)                                 # it has a history of its own
        b.bring_in(data)
        before = b.all_rows()
        seen, done = b.bring_in(data)
        self.assertEqual(set(done["added"].values()), {0})
        self.assertEqual({v["new"] for v in seen["tables"].values()}, {0})
        self.assertEqual({t: v["there"] for t, v in seen["tables"].items()}["requests"], 300)
        self.assertEqual(b.all_rows(), before)
        _seen, done = a.bring_in(data)                     # and into where it came from
        self.assertEqual(set(done["added"].values()), {0})

    def test_what_is_there_is_never_changed(self):
        a = Place(self)
        a.fill()
        rows = lines(a.export())[:-1]
        i = next(n for n, x in enumerate(rows) if json.loads(x).get("t") == "requests")
        x = json.loads(rows[i])
        x["r"]["prompt_tokens"] = 123456789
        rows[i] = (json.dumps(x) + "\n").encode()
        before = a.all_rows()
        seen, done = a.bring_in(sign(rows))
        self.assertEqual(seen["tables"]["requests"]["differs"], 1)                              # it says so
        self.assertEqual((set(done["added"].values()), a.all_rows()), ({0}, before))

    def test_a_database_from_before_4_4(self):
        """Records without a name get one that is the same in every copy: a copy of the old database plus an export are not doubled."""
        a, b = Place(self), Place(self)
        a.fill()
        for t in ("requests", "events"):
            c = sqlite3.connect(a.path)
            c.execute(f"DROP INDEX {'idx_req_uid' if t == 'requests' else 'idx_ev_uid'}")
            c.execute(f"ALTER TABLE {t} DROP COLUMN uid")
            if t == "requests":
                c.execute("UPDATE cloud_spend SET reservation_id = NULL")
            c.commit()
            c.close()
        with open(a.path, "rb") as f, open(b.path, "wb") as g:
            g.write(f.read())
        for x in (a, b):
            x.store.init()
        _seen, done = b.bring_in(a.export())
        self.assertEqual({t: n for t, n in done["added"].items() if n}, {})

    def test_time_limits(self):
        a, b = Place(self), Place(self)
        now = int(time.time())
        for ts in (now - 89 * 86400, now - 91 * 86400, now, now + 7200):
            a.store.log_request({"ts": ts, "status": "ok", "model": "org/a"})
        a.store.flush()
        seen, done = b.bring_in(a.export())
        self.assertEqual(seen["tables"]["requests"], {"in_file": 4, "new": 2, "there": 0, "differs": 0, "too_old": 1, "future": 1})
        self.assertEqual(done["added"]["requests"], 2)
        b.store.log_request({"ts": now - 5, "status": "ok", "model": "org/newest"})
        b.store.log_request({"ts": now + 5, "status": "ok", "model": "org/newest"})
        self.assertEqual(b.store.stats("all")["recent"][0]["model"], "org/newest")               # imported ones aren't the latest

    def test_the_copy_before(self):
        a, b = Place(self), Place(self)
        a.fill(30)
        b.fill(7, seed=3)
        before = b.all_rows()
        data = a.export()
        names = []
        for i in range(4):
            seen = b.history.check(b.upload(data))
            names.append(b.history.apply(seen["id"], now=time.time() + i)["copy"])
        self.assertEqual(b.files(), sorted(names[-2:]))                                           # two are kept, nothing else is left
        p = os.path.join(b.dir, names[-1])
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        self.assertEqual(sqlite3.connect(p).execute("PRAGMA integrity_check").fetchone()[0], "ok")
        c = Place(self)
        c.fill(7, seed=3)
        first = c.history.apply(c.history.check(c.upload(data))["id"])["copy"]
        self.assertEqual(sqlite3.connect(os.path.join(c.dir, first)).execute("SELECT COUNT(*) FROM requests").fetchone()[0], len(before["requests"]))


class TestPrivate(unittest.TestCase):
    def test_the_file_says_what_is_in_it(self):
        a = Place(self)
        a.fill()
        head = json.loads(lines(a.export())[0])
        self.assertTrue(head["private"])
        self.assertEqual(sum(x.startswith("PRIVATE") for x in head["holds"]), 3)
        self.assertEqual(head["tables"]["requests"]["rows"], 300)
        less = lines(a.export(private=False, machine=lambda bid, name: "Machine 1"))
        head = json.loads(less[0])
        self.assertFalse(head["private"] or any(x.startswith("PRIVATE") for x in head["holds"]))
        rest = b"".join(less[1:]).decode()
        for private in ("alice", "bob", "192.168", "Matti", "Sara", "saras", "acc-1", "added machine"):
            self.assertNotIn(private, rest)
        self.assertIn('"backend":"Machine 1"', rest)

    def test_the_figures_stay_without_the_private_parts(self):
        a, b = Place(self), Place(self)
        a.fill()
        b.bring_in(a.export(private=False, machine=lambda bid, name: "Machine 1"))
        x, y = a.store.stats("all")["kpis"], b.store.stats("all")["kpis"]
        self.assertEqual(x, y)
        seen, done = b.bring_in(a.export())                # the full file later: known already, not twice
        self.assertEqual(done["added"]["requests"], 0)

    def test_never_in_it(self):
        a = Place(self)
        a.fill(5)
        c = sqlite3.connect(a.path)
        c.execute("CREATE TABLE cloud_log (id INTEGER, ts INTEGER, request BLOB)")
        c.execute("INSERT INTO cloud_log VALUES (1, 1, 'what was sent')")
        c.commit()
        self.assertNotIn(b"what was sent", b"".join(lines(a.export())))


class TestBadFiles(unittest.TestCase):
    def setUp(self):
        self.a, self.b = Place(self), Place(self)
        self.a.fill(40)
        self.b.fill(10, seed=5)
        self.data = self.a.export()
        self.before = self.b.all_rows()

    def refused(self, data, why):
        with self.assertRaises(history.Refused) as e:
            self.b.history.check(self.b.upload(data))
        self.assertRegex(str(e.exception), why)
        self.assertEqual((self.b.all_rows(), self.b.files()), (self.before, []))                 # nothing changed, nothing left

    def test_cut_off_anywhere(self):
        for part in (0.1, 0.5, 0.9, 0.999):
            self.refused(self.data[:int(len(self.data) * part)], "cut off|damaged")
        self.refused(gzip.compress(b"".join(lines(self.data)[:-1])), "last line is missing")
        self.refused(b"", "empty|cut off")

    def test_changed(self):
        rows = lines(self.data)
        self.refused(gzip.compress(b"".join(rows[:5] + rows[6:])), "checksum")
        self.refused(gzip.compress(b"".join(rows).replace(b'"org/a"', b'"org/z"', 1)), "checksum")
        self.refused(gzip.compress(b"".join(rows + rows[3:4])), "follows its end")
        rnd = random.Random(4)
        for _ in range(60):                                # any single byte
            d = bytearray(self.data)
            d[rnd.randrange(12, len(d))] ^= 1 << rnd.randrange(8)
            try:
                if gzip.decompress(bytes(d)) == b"".join(rows):
                    continue                               # a bit that gzip doesn't use: the contents are the same
            except Exception:  # noqa: BLE001
                pass
            try:
                self.b.history.check(self.b.upload(bytes(d)))
            except history.Refused:
                continue
            self.fail("a changed byte was not noticed")

    def test_foreign(self):
        for data in (b"PK\x03\x04 a zip", b"hello", gzip.compress(b"hello\n"), gzip.compress(b"[1]\n"), gzip.compress(b'{"format": "other"}\n'), gzip.compress(b"[" * 60000 + b"\n")):
            self.refused(data, "not an export|cut off")
        self.refused(gzip.compress(b"x" * 200000), "too large")

    def test_newer(self):
        rows = lines(self.data)
        head = json.loads(rows[0])
        head.update(format_version=2, made_by="LocalLLMProxy 7.0.0")
        self.refused(sign([(json.dumps(head) + "\n").encode()] + rows[1:-1]), "newer version .*7.0.0.*Update this proxy")

    def test_wrong_records(self):
        rows = lines(self.data)[:-1]
        good = {"ts": int(time.time()), "uid": "0123456789abcdef"}
        for t, r in (("requests", dict(good, prompt_tokens="many")), ("requests", dict(good, evil=1)), ("requests", {"ts": 5, "uid": "0123456789abcdef"}), ("requests", dict(good, uid="x'); DROP")),
                     ("requests", {"ts": good["ts"]}), ("requests", dict(good, model="a\0b")), ("requests", dict(good, model="a" * 5000)), ("requests", dict(good, cost_usd=True)),
                     ("requests", dict(good, **{"model) SELECT": 1})), ("cloud_log", good), ("sqlite_master", good), ("requests", [1]), ("budget_alerts", {"ts": good["ts"]})):
            self.refused(sign(rows + [(json.dumps({"t": t, "r": r}) + "\n").encode()]), "can't be understood")
        self.refused(sign(rows + [b'{"t": "cloud_spend", "r": {"ts": 1798000000, "reservation_id": "abcdefgh1", "cost_usd": NaN}}\n']), "can't be understood")

    def test_all_or_nothing(self):
        seen = self.b.history.check(self.b.upload(self.data))
        c = sqlite3.connect(self.b.path)                   # the last table fails: the first ones must not stay
        c.execute("CREATE TRIGGER no BEFORE INSERT ON budget_alerts BEGIN SELECT RAISE(ABORT, 'disk is full'); END")
        c.commit()
        with self.assertRaises(sqlite3.Error):
            self.b.history.apply(seen["id"])
        self.assertEqual(self.b.all_rows(), self.before)
        c.execute("DROP TRIGGER no")
        c.commit()
        c.close()

    def test_only_the_file_that_was_checked(self):
        first = self.b.history.check(self.b.upload(self.data))["id"]
        second = self.b.history.check(self.b.upload(self.data))["id"]
        with self.assertRaises(history.Refused):
            self.b.history.apply(first)
        self.b.history.check(self.b.upload(self.data))
        with self.assertRaises(history.Refused):
            self.b.history.apply(second)
        third = self.b.history.check(self.b.upload(self.data))["id"]
        self.b.history.checked["until"] = 0
        with self.assertRaises(history.Refused):
            self.b.history.apply(third)
        self.assertEqual((self.b.all_rows(), self.b.files()), (self.before, []))


class TestUnderLoad(unittest.TestCase):
    def test_100000_requests_while_others_are_written(self):
        a = Place(self)
        c = sqlite3.connect(a.path)
        now = int(time.time())
        c.executemany("INSERT INTO requests (ts, model, backend, status, latency_ms, prompt_tokens, completion_tokens, tag, uid) VALUES (?,?,?,?,?,?,?,?,?)",
                      ((now - i, "org/a", "m5", "ok", i % 9000, i % 5000, i % 700, "alice", f"{i:016x}") for i in range(100000)))
        c.commit()
        c.close()
        stop, waits = threading.Event(), []

        def write():
            while not stop.is_set():
                t0 = time.time()
                a.store.log_request({"ts": now, "status": "ok", "model": "org/late"})
                a.store.flush()
                waits.append(time.time() - t0)
                time.sleep(0.005)
        th = threading.Thread(target=write)
        th.start()
        tracemalloc.start()
        try:
            t0, size, parts = time.time(), 0, []
            for piece in history.export(a.path, "9.9.9"):
                parts.append(piece)
                size = max(size, len(piece))
            took, most = time.time() - t0, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
            stop.set()
            th.join()
        self.assertLess(took, 30)
        self.assertLess(most, 20 * 1024 * 1024)
        self.assertLess(max(waits), 2)
        rows = lines(b"".join(parts))
        self.assertEqual(json.loads(rows[-1])["rows"]["requests"], json.loads(rows[0])["tables"]["requests"]["rows"])       # one moment
        b = Place(self)
        t0 = time.time()
        self.assertGreaterEqual(b.bring_in(b"".join(parts))[1]["added"]["requests"], 100000)
        self.assertLess(time.time() - t0, 30)

    def test_an_export_waits_for_what_is_being_written(self):
        """The writer thread takes the queue and is slow: whoever reads then must not get a history without these records."""
        a = Place(self)
        real, busy = a.store._conn, threading.Event()

        def slow():
            busy.set()
            time.sleep(0.8)
            return real()
        a.store._conn = slow
        a.store.log_request({"ts": int(time.time()), "status": "ok", "model": "org/a"})
        th = threading.Thread(target=a.store.flush)
        th.start()
        busy.wait(5)
        a.store._conn = real
        a.store.flush()
        self.assertEqual(json.loads(lines(a.export())[0])["tables"]["requests"]["rows"], 1)
        th.join()

    def test_records_without_a_name_get_one(self):
        """Written by something else than this version while it runs."""
        a, b = Place(self), Place(self)
        c = sqlite3.connect(a.path)
        c.executemany("INSERT INTO requests (ts, status, model) VALUES (?, 'ok', 'org/a')", [(int(time.time()) - i,) for i in range(3)])
        c.execute("INSERT INTO events (ts, kind, text) VALUES (?, 'config', 'x')", (int(time.time()),))
        c.commit()
        c.close()
        data = a.export()
        added = b.bring_in(data)[1]["added"]
        self.assertEqual((added["requests"], added["events"]), (3, 1))
        self.assertEqual({t: n for t, n in a.bring_in(data)[1]["added"].items() if n}, {})

    def test_a_locked_database_loses_no_record(self):
        a = Place(self)
        real = a.store._conn

        def impatient():
            c = sqlite3.connect(a.path, timeout=0.05)
            c.row_factory = sqlite3.Row
            return c
        a.store._conn = impatient
        lock = sqlite3.connect(a.path, isolation_level=None)
        lock.execute("BEGIN IMMEDIATE")
        a.store.log_request({"ts": 1798000000, "status": "ok", "model": "org/a"})
        a.store.flush()
        lock.execute("ROLLBACK")
        a.store._conn = real
        a.store.flush()
        self.assertEqual(lock.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 1)
        lock.close()


if __name__ == "__main__":
    unittest.main()
