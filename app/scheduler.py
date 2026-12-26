"""Priority scheduling for LocalLLMProxy. Standard library only.

Every request becomes a Job with a priority (0 interactive, 1 high, 2 normal, 3 background). A job runs on a
*slot*: a machine's main model (capacity 1 for a single-stream machine, e.g. a model with a speculative-decoding
drafter) or one of its resident small models (several at once). Rules:

- A free slot goes to the best waiting job that can use it: lowest priority number, then arrival order.
- Background jobs only start on a machine whose main model has had nothing to do for a while, and never while a
  more urgent job waits for that slot. "A while" follows recent demand: `bg_idle` seconds (60) x the share of
  `busy_requests` (4) other requests that started there in the last `activity_window` seconds (5 min). A machine
  nobody used for 5 min takes background work at once; after 1 request it waits 15 s, after 4 or more the full 60 s.
  busy_requests 0: always the full `bg_idle`.
- An urgent job (priority <= 1) that finds every reachable choice taken *only* by background work asks those
  background jobs to step aside (preempt). The background job is cancelled upstream and re-queued with its
  original place in line; it is retried from the start once the machine is idle again.
- Client weight: a job's waiting time counts `weight` times (a "-2x" client: double, untagged clients: 0.5 by
  default). Within the same priority, the job with the longest *weighted* wait goes first, and aging (below)
  uses the weighted wait too, so a 2x client's background work reaches "best" after 5 min instead of 10.
- Timed overrides (set on the dashboard for N minutes, per client tag): "boost" makes every request of that
  client interactive (it goes first and may pause background work); "throttle" makes them background work
  that doesn't age (runs only on an idle machine); "pause" holds them in line (nothing new starts).
- Warm conversations: agents resend their whole conversation every turn, and a machine re-reads it from scratch
  (minutes for a long one) unless it is still in its prompt cache. The scheduler remembers the last
  `cache_conversations` conversations each machine served; a waiting long request (>= `cache_min_tokens`) whose
  conversation is warm there counts as having waited `cache_affinity` seconds longer, so it tends to go before a
  cold one of the same priority - but never jumps a more urgent priority or a request that waited longer than that.
- Aging: a background job that has waited `age_start` seconds (5 min) starts gaining priority, linearly, until at
  `age_full` seconds (10 min) it ranks as a normal ("best") job. From then on it is treated as normal work: no
  idle-machine rule, it may share a slot, and urgent requests no longer pause it. Between the two points it still
  waits for an idle machine but goes ahead of younger background jobs. age_full 0 turns aging off.
"""

import collections
import itertools
import threading
import time

INTERACTIVE, HIGH, NORMAL, BACKGROUND = 0, 1, 2, 3
PRIORITY_NAMES = {0: "interactive", 1: "high", 2: "normal", 3: "background"}
_ALIASES = {"interactive": 0, "chat": 0, "urgent": 0, "high": 1, "fast": 1, "normal": 2, "default": 2,
            "low": 3, "background": 3, "batch": 3, "idle": 3}


def parse_priority(value):
    """'interactive'|'high'|'normal'|'background' or 0-3 -> int, else None."""
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in _ALIASES:
        return _ALIASES[s]
    try:
        n = int(s)
    except ValueError:
        return None
    return min(3, max(0, n))


class Job:
    def __init__(self, jid, priority, tag, category, requested, ip, stream, weight=1.0, conv=None, prompt_est=0):
        self.id = jid
        self.conv, self.prompt_est = conv, int(prompt_est or 0)   # conversation fingerprint, prompt size (tokens)
        self.weight = min(10.0, max(0.1, float(weight or 1.0)))
        self.seq = jid               # place in line; kept when a background job is preempted
        self.priority = priority
        self.tag, self.category, self.requested, self.ip, self.stream = tag, category, requested, ip, stream
        self.state = "waiting"       # waiting | running
        self.slot = None
        self.machine = None
        self.model = None
        self.created = time.time()
        self.started = None
        self.run_started = None      # start of the current attempt (for service-time estimates)
        self._sched = None
        self._rank_cache = None
        self._candidates = []        # slot keys this job may use, in preference order (see the property)
        self.preempt = threading.Event()
        self.cancel = threading.Event()
        self.event = threading.Event()   # set when something this job waits for may have changed
        self.preemptions = 0
        self.conn = None             # upstream connection while running (closed to cancel/preempt)
        self.note = ""
        self.thinking = None         # thinking level (set by the proxy), shown in the live queue

    @property
    def candidates(self):
        return self._candidates

    @candidates.setter
    def candidates(self, slots):
        if self._sched is not None:
            self._sched._set_candidates(self, slots)  # keeps the scheduler's per-slot index right
        else:
            self._candidates = list(slots)

    def rank(self):
        return (self.priority, self.seq)

    def view(self, now, effective=None, queue=None):
        eff = self.priority if effective is None else effective
        q = queue or {}
        return {"id": self.id, "state": self.state, "priority": PRIORITY_NAMES.get(self.priority, self.priority),
                "override": q.get("override"),
                "effective_priority": round(eff, 2), "aged": eff < self.priority, "weight": self.weight,
                "ahead": q.get("ahead"), "est_wait_s": q.get("est_wait_s"),
                "tag": self.tag, "category": self.category, "requested": self.requested, "ip": self.ip,
                "machine": self.machine, "model": self.model, "stream": self.stream,
                "waited_s": round((self.started or now) - self.created, 1),
                "running_s": round(now - self.started, 1) if self.started else None,
                "preemptions": self.preemptions, "note": self.note, "thinking": self.thinking}


class Scheduler:
    def __init__(self, capacity, bg_idle, external_busy=None, age_start=300, age_full=600, activity_window=300,
                 busy_requests=4, override=None, cache_affinity=60, cache_conversations=2, cache_min_tokens=8000):
        """capacity(slot) -> int; external_busy(machine id) -> bool (work we didn't send is running there).
        age_start / age_full: seconds a background job waits before it starts gaining priority / ranks as normal."""
        self.cond = threading.Condition()
        self.capacity = capacity
        self.bg_idle = bg_idle
        self.age_full = max(0.0, float(age_full or 0))
        self.age_start = min(max(0.0, float(age_start or 0)), self.age_full)
        self.activity_window = max(0.0, float(activity_window or 0))
        self.busy_requests = max(0, int(busy_requests or 0))
        self.activity = collections.defaultdict(collections.deque)   # machine id -> start times of other work
        self.service = collections.defaultdict(lambda: collections.deque(maxlen=20))  # slot -> recent run times
        self.external_busy = external_busy or (lambda bid: False)
        self.override = override or (lambda tag: None)   # tag -> "boost" | "throttle" | "pause" | None
        self.cache_affinity = max(0.0, float(cache_affinity or 0))
        self.cache_min_tokens = int(cache_min_tokens or 0)
        self.warm = collections.defaultdict(lambda: collections.deque(maxlen=max(1, int(cache_conversations or 1))))
        self.jobs = {}
        self.waiting_on = collections.defaultdict(set)   # slot -> waiting jobs that could use it (index: with
        # hundreds of waiting requests, comparing every job with every other one on each wake-up doesn't scale)
        self.running = {}            # slot -> set of job ids
        self.main_idle_since = {}    # machine id -> time its main slot last became empty
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ lifecycle
    def new_job(self, priority, tag=None, category=None, requested=None, ip=None, stream=False, weight=1.0,
                conv=None, prompt_est=0):
        with self.cond:
            j = Job(next(self._ids), priority, tag, category, requested, ip, stream, weight, conv, prompt_est)
            j._sched = self
            self.jobs[j.id] = j
            return j

    def finish(self, job):
        with self.cond:
            self._release_locked(job)
            self._set_candidates(job, ())
            self.jobs.pop(job.id, None)
            self.cond.notify_all()

    def release(self, job):
        """Give the slot back (the job may try again elsewhere or wait)."""
        with self.cond:
            self._release_locked(job)
            self.cond.notify_all()

    def _set_candidates(self, job, slots):
        with self.cond:
            for slot in job._candidates:
                w = self.waiting_on.get(slot)
                if w is not None:
                    w.discard(job)
                    if not w:
                        self.waiting_on.pop(slot, None)
            job._candidates = list(slots)
            if job.state == "waiting" and job.id in self.jobs:
                for slot in job._candidates:
                    self.waiting_on[slot].add(job)

    def _wake_slot(self, slot):
        for j in self.waiting_on.get(slot, ()):
            j.event.set()

    def wait_job(self, job, timeout):
        """Sleep until a slot this job could use frees up (or `timeout` passes: idle times and aging still count)."""
        job.event.wait(timeout)
        job.event.clear()

    def _release_locked(self, job):
        if job.slot is None:
            return
        ids = self.running.get(job.slot)
        if ids:
            ids.discard(job.id)
            if not ids:
                self.running.pop(job.slot, None)
        ran = time.time() - job.run_started if job.run_started is not None else 0
        if ran >= 1 and job.state == "running" and not job.preempt.is_set():  # skip instant "busy" answers
            self.service[job.slot].append(ran)
        bid, kind = job.slot
        if kind == "main" and not self.running.get(job.slot):
            self.main_idle_since[bid] = time.time()
        freed = job.slot
        job.slot, job.state, job.conn, job.run_started = None, "waiting", None, None
        job.preempt.clear()
        for slot in job.candidates:
            self.waiting_on[slot].add(job)
        self._wake_slot(freed)

    def note_activity(self, bid):
        """Something kept the machine busy just now (e.g. requests that didn't come through the proxy)."""
        with self.cond:
            now = time.time()
            self.main_idle_since[bid] = now
            seen = self.activity[bid]
            if not seen or now - seen[-1] >= 30:  # health checks see it every few seconds: count it twice a minute
                seen.append(now)

    def wake(self):
        with self.cond:
            for j in self.jobs.values():
                j.event.set()
            self.cond.notify_all()

    # ------------------------------------------------------------------ decisions
    def effective(self, job, now):
        """Priority after overrides and aging: background (3) -> normal (2) between age_start and age_full seconds
        of (weighted) waiting."""
        o = self.override(job.tag)
        if o == "boost":
            return INTERACTIVE
        if o in ("throttle", "pause"):
            return BACKGROUND
        if job.priority < BACKGROUND or self.age_full <= 0:
            return job.priority
        waited = (now - job.created) * job.weight
        if waited <= self.age_start:
            return job.priority
        if waited >= self.age_full:
            return NORMAL
        return job.priority - (job.priority - NORMAL) * (waited - self.age_start) / (self.age_full - self.age_start)

    def _rank(self, job, now):
        # Cached for a tenth of a second: the same jobs are compared many times per wake-up when hundreds wait.
        c = job._rank_cache
        if c is not None and 0 <= now - c[0] < 0.1:
            return c[1]
        r = (self.effective(job, now), -(now - job.created) * job.weight, job.seq)
        job._rank_cache = (now, r)
        return r

    def is_warm(self, job, bid):
        """The job's (long) conversation is probably still in machine `bid`'s prompt cache."""
        return bool(job.conv) and job.prompt_est >= self.cache_min_tokens and job.conv in self.warm[bid]

    def served(self, job, bid):
        """The machine answered this conversation's turn: it is now the most recently cached one there."""
        if not job.conv:
            return
        with self.cond:
            w = self.warm[bid]
            if job.conv in w:
                w.remove(job.conv)
            w.append(job.conv)

    def forget(self, bid):
        """The machine's cache is gone (model switched or restarted)."""
        with self.cond:
            self.warm.pop(bid, None)

    def _rank_on(self, job, slot, now):
        """Rank for one slot: a warm conversation there counts as cache_affinity seconds of extra waiting."""
        eff, neg_wait, seq = self._rank(job, now)
        if self.cache_affinity and slot[1] == "main" and self.is_warm(job, slot[0]):
            neg_wait -= self.cache_affinity
        return (eff, neg_wait, seq)

    def _gated(self, job, now):
        """Still background work: needs an idle machine, never shares a slot, can be paused."""
        return self.effective(job, now) > NORMAL

    def bg_wait(self, bid, now=None):
        """Seconds the main model must have been idle before background work may start there (see module doc)."""
        if self.busy_requests <= 0:
            return self.bg_idle
        now = time.time() if now is None else now
        seen = self.activity[bid]
        while seen and seen[0] < now - self.activity_window:
            seen.popleft()
        return self.bg_idle * min(1.0, len(seen) / self.busy_requests)

    def _free(self, slot):
        return len(self.running.get(slot, ())) < max(1, self.capacity(slot))

    def _idle_for(self, bid, now):
        if self.running.get((bid, "main")):
            return 0.0
        return now - self.main_idle_since.get(bid, 0.0)

    def _eligible(self, job, slot, now):
        if not self._free(slot) or self.override(job.tag) == "pause":
            return False
        if self._gated(job, now):
            bid, kind = slot
            if self.running.get(slot):
                return False  # background never shares a slot
            if kind == "main" and (self._idle_for(bid, now) < self.bg_wait(bid, now) or self.external_busy(bid)):
                return False
        return True

    def try_acquire(self, job, slots):
        """Take the first slot in `slots` this job may use now, honouring everyone ahead in line. -> slot or None."""
        now = time.time()
        with self.cond:
            if list(slots) != job.candidates:
                self._set_candidates(job, slots)
            for slot in slots:
                if not self._eligible(job, slot, now):
                    continue
                mine = self._rank_on(job, slot, now)
                if any(o is not job and o.state == "waiting" and self._rank_on(o, slot, now) < mine
                       and self._eligible(o, slot, now) for o in self.waiting_on.get(slot, ())):
                    continue  # someone more urgent / earlier (or warm) can take it
                for c in job.candidates:  # running now: no longer waiting anywhere
                    w = self.waiting_on.get(c)
                    if w is not None:
                        w.discard(job)
                self.running.setdefault(slot, set()).add(job.id)
                job.slot, job.state, job.started, job.run_started = slot, "running", job.started or now, now
                job.machine = slot[0]
                if slot[1] == "main" and not self._gated(job, now):
                    self.activity[slot[0]].append(now)  # demand for this machine: background waits longer
                return slot
            return None

    def maybe_preempt(self, job, online_slots):
        """Urgent job, every reachable choice busy with background work only: ask that work to step aside."""
        now = time.time()
        if self.effective(job, now) > HIGH or not online_slots:
            return False
        with self.cond:
            victims = []
            for slot in online_slots:
                ids = self.running.get(slot)
                if not ids:
                    return False  # a choice is free (or about to be): no need
                occupants = [self.jobs[i] for i in ids if i in self.jobs]
                # only buffered background requests can start over without the client noticing
                if any(not self._gated(o, now) or o.priority < BACKGROUND for o in occupants):
                    return False  # busy with real work (or background work that has aged into it): wait instead
                victims.append(occupants)
            for occ in victims[:1]:  # free the first choice only
                for o in occ:
                    if not o.preempt.is_set():
                        o.preempt.set()
                        o.preemptions += 1
                        o.note = f"paused for request #{job.id}"
                        conn = o.conn
                        if conn is not None:
                            try:
                                conn.sock and conn.sock.shutdown(2)
                            except OSError:
                                pass
            return True

    # ------------------------------------------------------------------ estimates
    def typical_run(self, slot):
        """Median seconds a request ran on this slot recently (60 s until something was measured)."""
        d = sorted(self.service.get(slot) or ())
        return d[len(d) // 2] if d else 60.0

    def _estimate_locked(self, job, now):
        """{"ahead", "running", "est_wait_s", "slot"} for a waiting job: best of its candidate slots."""
        if job.state != "waiting" or not job.candidates:
            return {}
        best = None
        for slot in job.candidates:
            mine = self._rank_on(job, slot, now)
            cap = max(1, self.capacity(slot))
            typical = self.typical_run(slot)
            run = [self.jobs[i] for i in self.running.get(slot, ()) if i in self.jobs]
            ahead = sum(1 for o in self.waiting_on.get(slot, ()) if o is not job and o.state == "waiting"
                        and self._rank_on(o, slot, now) < mine)
            busy = len(run) >= cap
            left = sum(max(5.0, typical - (now - (o.run_started or now))) for o in run) if busy else 0.0
            est = (left + ahead * typical) / cap
            if self._gated(job, now) and slot[1] == "main":
                est = max(est, self.bg_wait(slot[0], now) - self._idle_for(slot[0], now))
            e = {"ahead": ahead, "running": len(run), "est_wait_s": int(round(max(0.0, est))), "slot": slot}
            if best is None or e["est_wait_s"] < best["est_wait_s"]:
                best = e
        return best or {}

    def estimate(self, job):
        with self.cond:
            return self._estimate_locked(job, time.time())

    def wait(self, timeout):
        with self.cond:
            self.cond.wait(timeout)

    # ------------------------------------------------------------------ views
    def _view(self, j, now):
        return j.view(now, self.effective(j, now), dict(self._estimate_locked(j, now), override=self.override(j.tag)))

    def snapshot(self):
        now = time.time()
        with self.cond:
            jobs = sorted(self.jobs.values(), key=lambda j: (j.state != "running", self._rank(j, now)))
            return [self._view(j, now) for j in jobs]

    def counts(self):
        with self.cond:
            waiting = [j for j in self.jobs.values() if j.state == "waiting"]
            return {"running": sum(1 for j in self.jobs.values() if j.state == "running"), "waiting": len(waiting),
                    "oldest_wait_s": round(time.time() - min((j.created for j in waiting), default=time.time()), 1)}

    def for_caller(self, tag, ip):
        """The caller's own requests (same tag, or same IP when it has no tag), with their place in line."""
        now = time.time()
        with self.cond:
            mine = [j for j in self.jobs.values() if (tag and j.tag == tag) or (not tag and ip and j.ip == ip)]
            mine.sort(key=lambda j: (j.state != "running", self._rank(j, now)))
            return [self._view(j, now) for j in mine]

    def active_for_tag(self, tag):
        with self.cond:
            return sum(1 for j in self.jobs.values() if j.tag == tag)

    def running_on(self, bid):
        with self.cond:
            return sum(len(ids) for (b, _), ids in self.running.items() if b == bid)

    def cancel(self, jid):
        with self.cond:
            j = self.jobs.get(jid)
            if not j:
                return False
            j.cancel.set()
            j.event.set()
            conn = j.conn
            self.cond.notify_all()
        if conn is not None:
            try:
                conn.sock and conn.sock.shutdown(2)
            except OSError:
                pass
        return True
