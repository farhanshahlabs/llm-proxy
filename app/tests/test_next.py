"""Next in line: the admin marks a waiting request, and it is served before everybody else who waits. First the scheduler alone, then
the whole proxy with machines that take one request at a time."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scheduler as S  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

ADMIN = {"X-Admin-Key": "admin-key-for-tests-123"}
ONE, TWO = ("m1", "main"), ("m2", "main")


class TestScheduler(unittest.TestCase):
    def setUp(self):
        self.modes = {}
        self.sched = S.Scheduler(lambda slot: 1, bg_idle=60, busy_requests=0, override=lambda tag: self.modes.get(tag))

    def job(self, tag, priority=S.NORMAL, waited=0, slots=(ONE,), **kw):
        j = self.sched.new_job(priority, tag=tag, **kw)
        j.created = time.time() - waited
        j.candidates = list(slots)
        return j

    def takes(self, *jobs, slot=ONE):
        """Everybody asks for the free place, those named last first. -> who gets it"""
        for j in reversed(jobs):
            if j.state == "waiting" and slot in j.candidates and self.sched.try_acquire(j, j.candidates):
                return j.tag

    def answered(self, job):
        job.had_turn = True
        self.sched.release(job)
        return self.sched.finish(job)

    def test_before_higher_priorities_longer_waits_and_later_clients(self):
        chat, old, mine = self.job("chat", S.INTERACTIVE, 50), self.job("old", waited=5000, weight=10), self.job("mine", S.BACKGROUND)
        self.sched.main_idle_since["m1"] = time.time()                 # background work alone would have to wait for an idle machine
        self.assertIs(self.sched.put_next(mine.id), mine)
        late = self.job("late", S.INTERACTIVE, 9000)
        self.assertEqual([v["tag"] for v in self.sched.snapshot()][0], "mine")
        self.assertEqual(self.sched.estimate(chat)["ahead"], 2)        # mine and late
        self.assertEqual(self.sched.estimate(mine)["ahead"], 0)
        self.assertEqual(self.takes(mine, chat, old, late), "mine")

    def test_it_never_interrupts_what_runs(self):
        for priority in (S.NORMAL, S.BACKGROUND):
            running = self.job("running", priority)
            self.sched.main_idle_since.clear()
            self.assertEqual(self.takes(running), "running")
            mine = self.job("mine", S.NORMAL)
            self.sched.put_next(mine.id)
            self.assertFalse(self.sched.maybe_preempt(mine, [ONE]))
            self.assertFalse(running.preempt.is_set())
            self.assertIsNone(self.sched.try_acquire(mine, [ONE]))
            self.answered(running)
            self.sched.finish(mine)

    def test_nor_is_it_interrupted_itself(self):
        mine = self.job("mine", S.BACKGROUND)
        self.sched.put_next(mine.id)
        self.assertEqual(self.takes(mine), "mine")
        self.assertFalse(self.sched.maybe_preempt(self.job("chat", S.INTERACTIVE), [ONE]))

    def test_it_is_for_one_request(self):
        first, second, other = self.job("mine", waited=10), self.job("mine", waited=5), self.job("other", waited=100)
        self.sched.put_next(first.id)
        self.assertEqual(self.takes(first, second, other), "mine")
        self.assertEqual(self.answered(first), "used")
        self.assertEqual(self.takes(second, other), "other")           # the usual order again: nobody else waits longer than that one turn

    def test_several_go_in_the_order_they_were_marked(self):
        a, b, c = self.job("a"), self.job("b"), self.job("c", S.INTERACTIVE, 500)
        self.sched.put_next(b.id), self.sched.put_next(a.id), self.sched.put_next(b.id)      # pressed twice: nothing changes
        self.assertEqual({v["tag"]: v["next"] for v in self.sched.snapshot()}, {"b": 1, "a": 2, "c": None})
        for who in ("b", "a", "c"):
            self.assertEqual(self.takes(a, b, c), who)
            self.answered({"a": a, "b": b, "c": c}[who])

    def test_one_mark_for_each_client(self):
        x, y, other = self.job("mine", waited=9), self.job("mine", waited=1), self.job("other")
        self.sched.put_next(x.id), self.sched.put_next(other.id), self.sched.put_next(y.id)
        self.assertEqual([(v["id"], v["next"]) for v in self.sched.snapshot() if v["next"]], [(y.id, 1), (other.id, 2)])       # moved, with its place

    def test_taken_back(self):
        mine, other = self.job("mine", waited=1), self.job("other", waited=100)
        self.sched.put_next(mine.id)
        self.assertIs(self.sched.take_back(mine.id), mine)
        self.assertIsNone(self.sched.take_back(mine.id))
        self.assertIsNone(self.sched.take_back(12345))
        self.assertEqual(self.takes(mine, other), "other")

    def test_who_leaves_before_the_turn(self):
        a, older, newer, other = self.job("mine", waited=1), self.job("mine", waited=8), self.job("mine", waited=3), self.job("other", waited=100)
        self.sched.put_next(a.id)
        self.assertIs(self.sched.finish(a), older)                     # its longest waiting request has the turn now
        self.assertEqual(self.sched.snapshot()[0]["id"], older.id)
        self.assertIs(self.sched.finish(older), newer)
        self.assertEqual(self.sched.finish(newer), "gone")
        self.assertIsNone(self.sched.finish(other))
        self.job("mine")                                               # who comes back later has no old mark
        self.assertEqual([v["next"] for v in self.sched.snapshot()], [None])

    def test_a_busy_machine_does_not_use_it_up(self):
        mine, other = self.job("mine"), self.job("other", waited=100)
        self.sched.put_next(mine.id)
        self.assertEqual(self.takes(mine, other), "mine")
        self.sched.release(mine)                                       # it said "busy"
        self.assertEqual(self.takes(mine, other), "mine")

    def test_several_machines(self):
        mine, other = self.job("mine", slots=(ONE,)), self.job("other", waited=100, slots=(TWO, ONE))
        self.sched.put_next(mine.id)
        self.assertEqual(self.sched.try_acquire(other, [TWO, ONE]), TWO)      # a machine the marked one can't use isn't held up for it
        both = self.job("both", slots=(ONE, TWO))
        self.sched.put_next(both.id)
        self.sched.release(other), self.sched.finish(other)
        late = self.job("late", S.INTERACTIVE, 100, slots=(TWO,))
        self.assertIsNone(self.sched.try_acquire(late, [TWO]))
        self.assertEqual(self.sched.try_acquire(both, [ONE, TWO]), TWO)       # behind mine on the one machine, first on the other

    def test_what_can_not_be_marked(self):
        running, held = self.job("running"), self.job("held")
        self.takes(running)
        self.modes["held"] = "pause"
        for jid, why in ((running.id, "running already"), (held.id, "paused"), (999, "any more")):
            with self.assertRaisesRegex(ValueError, why):
                self.sched.put_next(jid)

    def test_a_pause_that_comes_later_counts_and_holds_nobody_up(self):
        mine, other = self.job("mine"), self.job("other")
        self.sched.put_next(mine.id)
        self.modes["mine"] = "pause"
        self.assertEqual(self.takes(mine, other), "other")

    def test_a_slowed_down_client_gets_its_turn(self):
        self.modes["mine"] = "throttle"
        self.sched.main_idle_since["m1"] = time.time()
        mine, other = self.job("mine"), self.job("other", S.INTERACTIVE, 100)
        self.sched.put_next(mine.id)
        self.assertEqual(self.takes(mine, other), "mine")

    def test_the_mark_wakes_who_waits_for_an_idle_machine(self):
        self.sched.main_idle_since["m1"] = time.time()
        mine = self.job("mine", S.BACKGROUND)
        self.assertIsNone(self.takes(mine))
        mine.event.clear()
        self.sched.put_next(mine.id)
        self.assertTrue(mine.event.is_set())
        self.assertEqual(self.takes(mine), "mine")

    def test_clients_without_a_name_are_told_apart_by_their_address(self):
        a, b = self.sched.new_job(S.NORMAL, ip="192.0.2.1"), self.sched.new_job(S.NORMAL, ip="192.0.2.2")
        self.sched.put_next(a.id), self.sched.put_next(b.id)
        self.assertEqual([v["next"] for v in self.sched.snapshot()], [1, 2])

    def test_a_program_that_asks_for_its_place_sees_no_mark(self):
        mine = self.job("mine")
        self.sched.put_next(mine.id)
        self.assertNotIn("next", self.sched.for_caller("mine", None)[0])


class NextCase(ProxyCase):
    machines = {"m1": {"models": [Q8], "loaded": Q8, "single": True}, "m2": {"models": [Q4], "loaded": Q4, "single": True}}
    config = {"default_chain": [Q8]}
    extra_env = {"LLM_PROXY_ADMIN_KEY": ADMIN["X-Admin-Key"], "LLM_PROXY_BUSY_RETRY_SECONDS": "0.3"}

    def setUp(self):
        super().setUp()
        self.order, self.results = [], {}
        self.mode("m1", delay=1.2)
        self.mode("m2", delay=1.2)

    def admin(self, method, path, body=None):
        return self.req(method, path, body, headers=ADMIN)

    def jobs(self):
        return self.admin("GET", "/api/queue")[1]["jobs"]

    def send(self, who, model=Q8, priority="normal"):
        """A request in the background. Who is answered is noted in self.order."""
        def run():
            try:
                self.results[who] = self.chat(model, headers={"X-Client": who, "X-Priority": priority}, text="SLOW", timeout=40)[:2]
            except OSError:
                self.results[who] = "cut"
            self.order.append(who)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 40)
        self.wait_for(lambda: any(j["tag"] == who for j in self.jobs()), msg=f"{who} in the queue")
        return next(j["id"] for j in self.jobs() if j["tag"] == who)

    def next(self, jid, on=True, headers=ADMIN):
        return self.req("POST", "/api/queue/next", {"id": jid, "on": on}, headers=headers)

    def events(self):
        self.wait_for(lambda: True)
        return [e["text"] for e in self.admin("GET", "/api/stats?range=1h")[1]["events"] if e["text"].startswith("next in line")]


class TestThroughTheProxy(NextCase):
    def approve(self, *names):
        for n in names:                    # only an approved client may be urgent
            self.admin("POST", "/api/keys/approve", {"id": "tag:" + n, "name": n})

    def test_one_turn_before_all_others(self):
        self.send("first")
        self.wait_for(lambda: self.jobs()[0]["state"] == "running")
        self.send("urgent"), self.send("other")
        self.approve("urgent")
        mine = self.send("mine", priority="background")
        self.send("urgent2")
        st, data, _ = self.next(mine)
        self.assertEqual((st, data), (200, {"ok": True}))
        q = self.jobs()
        self.assertEqual([(j["tag"], j["state"]) for j in q][:2], [("first", "running"), ("mine", "waiting")])        # what runs goes on
        self.assertEqual([j["next"] for j in q], [None, 1, None, None, None])
        self.send("late", priority="high")
        self.wait_for(lambda: len(self.order) == 6, timeout=40, msg="all answered")
        self.assertEqual(self.order[:2], ["first", "mine"])
        self.assertTrue(all(r[0] == 200 for r in self.results.values()), self.results)
        self.wait_for(lambda: len(self.events()) == 2)
        self.assertEqual(sorted(self.events()), sorted([f"next in line: mine (request #{mine})", f"next in line: mine had its turn (request #{mine})"]))

    def test_only_the_admin(self):
        self.send("first"), self.send("other")
        mine = self.send("mine")
        key = self.admin("POST", "/api/keys/create", {"name": "mine"})[1]["key"]
        for headers in (None, {"X-Client": "mine"}, {"Authorization": "Bearer " + key}, {"X-Admin-Key": "wrong"}):
            self.assertEqual(self.next(mine, headers=headers)[0], 401)
        self.assertEqual([j["next"] for j in self.jobs()], [None] * 3)
        self.assertEqual(self.next(mine)[0], 200)
        for path, headers in (("/api/queue", None), ("/api/queue", {"Authorization": "Bearer " + key}), ("/v1/queue", {"X-Client": "mine"})):
            data = self.req("GET", path, headers=headers)[1]
            for j in data.get("jobs") or data["requests"]:
                self.assertNotIn("next", j, path)
        self.assertNotIn("mine", str(self.req("GET", "/api/queue")[1]))

    def test_taken_back_and_what_can_not_be(self):
        first, other, mine = self.send("first"), self.send("other"), self.send("mine")
        self.assertEqual(self.next(mine)[0], 200)
        self.assertEqual(self.next(mine, on=False)[0], 200)
        for jid, on, why in ((mine, False, "isn't marked"), (first, True, "running already"), (9999, True, "any more"), ("x", True, "invalid")):
            st, data, _ = self.next(jid, on)
            self.assertEqual(st, 400)
            self.assertIn(why, data["error"])
        self.wait_for(lambda: len(self.order) == 3, timeout=20)
        self.assertEqual(self.order, ["first", "other", "mine"])
        self.assertIn(f"next in line: mine taken back (request #{mine})", self.events())

    def test_cancelled_while_it_waits(self):
        self.send("first"), self.send("other")
        mine = self.send("mine")
        self.next(mine)
        self.admin("POST", "/api/queue/cancel", {"id": mine})
        self.wait_for(lambda: f"next in line: mine left before its turn (request #{mine})" in self.events(), msg="the log says it")
        self.wait_for(lambda: len(self.order) == 3, timeout=20)
        self.assertEqual((self.results["mine"][0], self.results["other"][0]), (503, 200))

    def test_two_machines_go_on_together(self):
        self.send("a1"), self.send("b1", Q4), self.send("a2"), self.send("b2", Q4)
        mine = self.send("mine", Q4)
        self.next(mine)
        self.wait_for(lambda: len(self.order) == 5, timeout=30)
        self.assertLess(self.order.index("mine"), self.order.index("b2"))
        self.assertLess(self.order.index("a2"), 4)                      # the other machine didn't wait for it
        self.assertEqual(self.results["mine"][1], f"m2:{Q4}")

    def test_a_machine_that_says_busy(self):
        self.mode("m1", mode="busy")
        mine = self.send("mine")
        self.next(mine)
        self.wait_for(lambda: self.hits("m1") > 3, msg="asked again and again")
        self.assertEqual([j["next"] for j in self.jobs() if j["state"] == "waiting"][:1] or [1], [1])
        self.mode("m1", mode="ok")
        self.wait_for(lambda: self.order == ["mine"], timeout=5, msg="served soon after")
        self.assertEqual(self.results["mine"][0], 200)


class TestTrust(NextCase):
    """The mark changes the order, never the place: a request that needs a trusted machine waits for one."""
    machines = {"m1": {"models": [Q8], "loaded": Q8, "single": True}, "m2": {"models": [Q8], "loaded": Q8, "single": True}}
    config = {"default_chain": [Q8], "routes": {Q8: ["m2", "m1"]}, "categories": {"home": {"models": [Q8], "priority": "normal"}}}

    def test_a_free_machine_that_is_not_trusted_is_not_used(self):
        self.assertEqual(self.admin("POST", "/api/machines/settings", {"id": "m2", "trust": "untrusted"})[0], 200)
        self.assertEqual(self.admin("POST", "/api/categories/trust", {"name": "home", "min_trust": "trusted"})[0], 200)
        self.send("first", "home"), self.send("other", "home")
        mine = self.send("mine", "home")
        self.next(mine)
        time.sleep(.4)
        self.assertEqual([j["machine"] for j in self.jobs() if j["state"] == "running"], ["m1"])          # m2 is free and stays so
        self.wait_for(lambda: len(self.order) == 3, timeout=20)
        self.assertEqual(self.order, ["first", "mine", "other"])
        self.assertEqual(self.results["mine"], (200, f"m1:{Q8}"))
        self.assertEqual(self.hits("m2"), 0)


if __name__ == "__main__":
    unittest.main()
