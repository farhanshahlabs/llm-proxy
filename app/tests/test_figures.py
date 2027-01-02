"""The figures for other programs (figures.py): right sums, right measurements, and nothing private in them."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import figures  # noqa: E402
import store as store_mod  # noqa: E402

Q8, Q4 = "org/Qwen3.8-27B-8bit", "org/Qwen3.8-27B-4bit"
SECRET = "Sunflower77x"


class FakeState:
    def __init__(self, **data):
        self.data = dict({"backends": {}, "share": {}}, **data)

    def view(self, key):
        return self.data[key]

    def update(self, fn, defer=False):
        fn(self.data)


def noon(days_ago=0):
    lt = time.localtime()
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - days_ago, 12, 0, 0, 0, 0, -1)))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = store_mod.Store(os.path.join(self.tmp.name, "requests.db"))
        self.store.init()
        self.state = FakeState(backends={"saras-macbook": {"name": "Sara's MacBook"}, "nas": {"name": "nas.koti.fi"}})
        self.names = figures.Names(self.state, lambda: {"extra_words": ["Rosewood"]})
        self.live = {"waiting": 2, "running": 1, "oldest_wait_s": 3.21, "machines": [("saras-macbook", True), ("nas", False)]}
        self.figures = figures.Figures(self.store, self.names, lambda: self.live, "9.9.9")

    def log(self, ts, **kw):
        self.store.log_request(dict({"ts": ts, "status": "ok", "model": Q8, "backend": "Sara's MacBook", "backend_id": "saras-macbook"}, **kw))


class TestMeasured(Base):
    def test_known_results(self):
        now = noon()
        for n in range(1, 12):                             # waits 1 to 11 s, first word after 2 s, writes 10 to 110 tokens per second
            self.log(now - n * 60, queue_ms=n * 1000, ttft_ms=2000, gen_ms=1000, prompt_tokens=1500, cached_tokens=500, completion_tokens=n * 10 + 1)
        self.log(now - 60, status="error", queue_ms=None)
        self.log(now - 60, backend="nas.koti.fi", backend_id="nas", ttft_ms=100, gen_ms=500, prompt_tokens=20, completion_tokens=51)
        self.log(now - 60, internal=True)                                      # the gatekeeper's own question
        self.log(now - 8 * 86400, queue_ms=99000)                              # too old
        rows = figures.measured(self.store, self.names, now=now)
        a, b = rows
        self.assertEqual((a["model"], a["machine"], a["requests"], a["ok"], a["errors"]), (Q8, "Machine 1", 12, 11, 1))
        self.assertEqual((a["wait_s"], a["wait_s_slow"]), (6.0, 10.0))         # median and slowest tenth
        self.assertEqual((a["first_word_s"], a["read_tps"]), (2.0, 500.0))     # 1000 new tokens in 2 s
        self.assertEqual((a["write_tps"], a["write_tps_slow"]), (60.0, 20.0))  # slow is the low end for a speed
        self.assertEqual((a["tokens_in"], a["tokens_out"], a["cached_tokens"]), (16500, 671, 5500))
        self.assertEqual((b["machine"], b["write_tps"], b["read_tps"]), ("Machine 2", 100.0, None))      # 20 tokens say nothing about reading


class TestSnapshot(Base):
    def test_sums_by_time(self):
        now = noon() + 1800
        self.log(now - 60, prompt_tokens=10, completion_tokens=5, cost_usd=0.25, provider="openai", backend=None, backend_id=None, model="gpt-6-luna")
        self.log(now - 3600, prompt_tokens=100, completion_tokens=50)
        for d in (1, 6, 7, 29, 30):
            self.log(noon(d), prompt_tokens=1000, completion_tokens=0)
        s = self.figures.snapshot(now)
        t = s["totals"]
        self.assertEqual((t["today"]["requests"], t["today"]["tokens_in"], t["today"]["cost_usd"]), (2, 110, 0.25))
        self.assertEqual((t["7d"]["requests"], t["30d"]["requests"]), (4, 6))
        self.assertEqual(len(s["course"]["days"]), 30)
        self.assertEqual([d["requests"] for d in s["course"]["days"][-8:]], [1, 1, 0, 0, 0, 0, 1, 2])
        self.assertEqual(sum(d["requests"] for d in s["course"]["days"]), t["30d"]["requests"])
        self.assertEqual([h["requests"] for h in s["course"]["hours"][-2:]], [1, 1])
        self.assertEqual({m["name"]: m["today"]["requests"] for m in s["machines"]}, {"Cloud: openai": 1, "Machine 1": 1, "Machine 2": 0})
        self.assertEqual(s["now"], {"waiting": 2, "running": 1, "oldest_wait_s": 3.2, "machines": 2, "machines_online": 1})

    def test_only_fixed_fields(self):
        self.log(noon())
        s = self.figures.snapshot(noon() + 60)
        self.assertEqual(set(s), {"format", "generated", "proxy_version", "now", "totals", "course", "models", "machines", "models_on_machines"})
        for block in list(s["totals"].values()) + [s["models"][0]["today"], s["machines"][0]["7d"]]:
            self.assertEqual(tuple(block), figures.FIELDS)
        self.assertEqual(set(s["models"][0]), {"name", "today", "7d"})
        self.assertEqual(set(s["models_on_machines"][0]), {"model", "machine", *figures.FIELDS})

    def test_nothing_private_from_any_column(self):
        text_columns = ["requested", "client", "error", "tag", "ip", "category", "account", "verdict", "findings", "thinking", "status", "provider", "backend", "backend_id", "model"]
        now = noon()
        for col in text_columns:
            self.log(now - 60, **{col: f"{SECRET} matti@koti.fi 192.168.7.21 /Users/matti/x"})
        self.log(now - 60, tried=[SECRET])
        self.log(now - 60, backend=SECRET, backend_id=SECRET)
        self.log(now - 60, model="/Users/matti/models/llama.gguf")
        self.log(now - 60, model="org/rosewood-llama")
        self.store.log_event("config", f"added machine {SECRET}")
        self.state.data["share"]["names"] = {"machines": {"nas": "Matti Virtanen"}, "models": {Q8: "192.168.7.21"}}      # set before the check was stricter
        out = json.dumps(self.figures.snapshot(now)) + json.dumps(figures.measured(self.store, self.names, now=now))
        for private in (SECRET, "matti", "koti", "192.168", "Sara", "sara", "osewood", "irtanen", "nas"):
            self.assertNotIn(private, out)
        self.assertIn("Cloud: other", out)
        self.assertIn("Former machines", out)

    def test_names_stay_and_can_be_chosen(self):
        self.assertEqual([self.names.machine(b) for b in ("nas", "saras-macbook", "nas")], ["Machine 1", "Machine 2", "Machine 1"])
        again = figures.Names(self.state, lambda: {})
        self.assertEqual(again.machine("saras-macbook"), "Machine 2")
        self.state.data["share"]["names"] = {"machines": {"nas": "Big Mac (64 GB)"}}
        self.assertEqual(again.machine("nas"), "Big Mac (64 GB)")
        self.assertEqual(again.machine(None, "nas.koti.fi"), "Big Mac (64 GB)")               # a record from before 4.0
        self.assertIsNone(figures.label_problem("Office 2"))
        for bad in ("", "Sara's MacBook", "Matti Virtanen", "nas.koti.fi", "192.168.1.5", "<b>x</b>", "x" * 61):
            self.assertTrue(figures.label_problem(bad), bad)

    def test_it_is_worked_out_again_only_when_needed(self):
        work = []
        real = self.figures._work_out_short
        self.figures._work_out_short = lambda now: work.append(1) or real(now)
        for _ in range(5):
            self.figures.snapshot()
        self.assertEqual(len(work), 1)
        self.figures.NEW = 0
        self.log(int(time.time()))
        self.assertEqual(self.figures.snapshot()["totals"]["today"]["requests"], 1)
        self.figures.snapshot()
        self.assertEqual(len(work), 2)

    def test_a_long_history_is_quick(self):
        now = noon()
        for n in range(60000):
            self.log(now - n * 40, queue_ms=n % 900, ttft_ms=100, gen_ms=100, prompt_tokens=900, completion_tokens=20)
        t0 = time.time()
        self.figures.snapshot(now)
        self.assertLess(time.time() - t0, 12)


if __name__ == "__main__":
    unittest.main()
