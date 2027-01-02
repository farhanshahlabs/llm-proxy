"""Clients of the same priority take turns: one with hundreds of requests doesn't hold up the others."""
import os
import random
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
import scheduler as S  # noqa: E402
from test_proxy import Q8, ProxyCase  # noqa: E402

SLOT = ("m5", "main")


class Line(unittest.TestCase):
    def setUp(self):
        self.s = S.Scheduler(lambda slot: 1, bg_idle=0)

    def add(self, client, n=1, waited=0.0, priority=S.NORMAL, weight=1.0, slots=(SLOT,)):
        out = []
        for i in range(n):
            j = self.s.new_job(priority, tag=client, weight=weight)
            j.created = time.time() - waited + i * 1e-4
            j.candidates = list(slots)
            out.append(j)
        return out

    def serve(self, n, slot=SLOT, each=None):
        """Who gets the next n turns, one at a time, whoever asks first. Compared with what was foretold."""
        who = []
        for _ in range(n):
            jobs = [j for j in self.s.jobs.values() if j.state == "waiting" and slot in j.candidates]
            told = min(jobs, key=lambda j: self.s._line(slot, time.time())[j.id])
            random.shuffle(jobs)
            got = next(j for j in jobs if self.s.try_acquire(j, j.candidates))
            self.assertIs(got, told)
            who.append(got.client)
            self.s.release(got)
            self.s.finish(got)
            if each:
                each(len(who))
        return who

    def test_200_and_5(self):
        for waited in (0, 60, 3600, 36000):
            with self.subTest(waited=waited):
                self.setUp()
                self.add("busy", 200, waited=waited)
                self.serve(20)
                self.add("small", 5)
                who = self.serve(20)
                places = [i for i, w in enumerate(who) if w == "small"]
                self.assertEqual(len(places), 5, who)
                self.assertLessEqual(places[0], 3, who)
                self.assertTrue(all(b - a <= 2 for a, b in zip(places, places[1:])), who)

    def test_the_place_that_is_shown(self):
        self.add("busy", 200, waited=5)
        self.serve(1)
        small = self.add("small", 5)
        ahead = [self.s.estimate(j)["ahead"] for j in small]
        self.assertLessEqual(ahead[0], 1)
        self.assertLessEqual(ahead[-1], 10)
        self.assertEqual(len({v["ahead"] for v in self.s.snapshot()}), 204)
        self.assertEqual([v["ahead"] for v in self.s.snapshot()], list(range(204)))

    def test_one_each_goes_by_arrival(self):
        for i in range(30):
            self.add(f"c{i}", waited=100 - i)
        self.assertEqual(self.serve(30), [f"c{i}" for i in range(30)])

    def test_nobody_waits_for_ever(self):
        """New names keep coming, each with one request."""
        self.add("old", 3)
        self.serve(1)
        for j in self.s.jobs.values():
            j.created -= 1200
        who = self.serve(6, each=lambda n: self.add(f"new{n}", 5))
        self.assertGreaterEqual(who.count("old"), 1, who)

    def test_double_weight_gets_twice_the_turns(self):
        self.add("two", 60, weight=2)
        self.add("one", 60)
        self.add("half", 60, weight=0.5)
        who = self.serve(35)
        self.assertEqual([who.count(c) for c in ("two", "one", "half")], [20, 10, 5])

    def test_more_urgent_still_goes_first(self):
        self.add("a", 3)
        self.serve(1)
        self.add("busy", 20, priority=S.HIGH)
        self.assertEqual(self.serve(20), ["busy"] * 20)

    def test_a_turn_that_came_to_nothing_is_free(self):
        a = self.add("a", 5, waited=1)
        self.add("b", 5)
        for _ in range(10):                  # the machine answers "busy" ten times
            self.assertTrue(self.s.try_acquire(a[0], [SLOT]))
            self.s.give_back(a[0])
            self.s.release(a[0])
        self.assertEqual(self.serve(10).count("a"), 5)
        self.assertEqual(self.s.turns[SLOT]["a"], 5)

    def test_machines_are_apart(self):
        other = ("m1", "main")
        self.add("a", 50, slots=(other,))
        self.serve(50, slot=other)
        self.add("a", 5, waited=1)
        self.add("b", 5)
        who = self.serve(10)
        self.assertEqual([who[:2].count(c) for c in "ab"], [1, 1])

    def test_it_forgets_names(self):
        for i in range(3000):
            self.add(f"n{i}")
            self.serve(1)
        self.assertLess(len(self.s.turns[SLOT]), 1100)

    def test_hundreds_at_once_stay_quick(self):
        for c in range(6):
            self.add(f"c{c}", 100)
        t = time.process_time()
        self.serve(100)
        self.s.snapshot()
        self.assertLess(time.process_time() - t, 20)


class InTheProxy(ProxyCase):
    machines = {"m5": {"models": [Q8], "loaded": Q8, "single": True}}

    def test_200_from_one_and_5_from_another(self):
        self.mode("m5", work=0.1)
        done = {"busy": [], "small": []}

        def ask(who):
            for _ in range(20):
                try:
                    self.assertEqual(self.chat(Q8, headers={"X-Client": who}, timeout=120)[0], 200)
                    break
                except ConnectionResetError:         # macOS lets only 128 connections wait for being accepted
                    time.sleep(0.05)
            done[who].append(time.time())
        ts = [threading.Thread(target=ask, args=("busy",)) for _ in range(200)]
        [t.start() for t in ts]
        self.wait_for(lambda: len(done["busy"]) >= 10, timeout=60)
        before = len(done["busy"])
        small = [threading.Thread(target=ask, args=("small",)) for _ in range(5)]
        [t.start() for t in small]
        [t.join() for t in small]
        between = sum(1 for t in done["busy"] if t < done["small"][-1]) - before
        [t.join() for t in ts]
        self.assertEqual((len(done["busy"]), len(done["small"])), (200, 5))
        self.assertLess(between, 20)         # was: nearly all 190
        self.assertLess(sum(1 for t in done["busy"] if t < done["small"][0]) - before, 8)


if __name__ == "__main__":
    unittest.main()
