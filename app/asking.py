"""Ask first: the first requests of a program to a cloud model wait for the owner (LocalLLMProxy 4.11).

A new program is where surprises come from: nobody knows yet what it sends. So its first requests (TIMES) are checked as always and then shown,
exactly as they would leave. The owner sends one on its way, answers it with a local model, or stops being asked about this program. Without an
answer a local model takes it after some minutes. Changes of the privacy settings meanwhile count: the request is checked and shown anew.

Nobody was there for one of them? Then the following ones of that program don't wait as well (QUIET): a program that asks all night would stand
still otherwise. The page says so, and the owner can have it asked again at once.

Requests that wait live in the memory only. They end with the proxy, like the connection of the program that asked.
"""
import threading
import time

TIMES = 3             # requests of a program that are asked about
MINUTES = 5           # how long one waits
LONGEST = 60
QUIET = 15 * 60       # seconds without asking after nobody answered
MOST = 20             # waiting at once; each holds a connection
AGAIN = 15 * 60       # seconds until the owner is told once more that a program waits, if nothing was answered
LOOK = 0.5            # seconds between two looks at whether the program is still there


class Asking:
    def __init__(self, changed=None, clock=time.time):
        self.changed = changed or (lambda: None)
        self.clock = clock
        self.turn = threading.Condition()
        self._no = 0
        self._waiting = {}       # number -> what the page shows, and the request
        self._quiet = {}         # id of a key -> {"client", "until", "missed"}
        self._told = {}          # id of a key -> when the owner was told about it

    def tell(self, key):
        """Should the owner get a message about this program now? One is enough until they answered, or AGAIN has passed: a program may send many
        requests in its first minutes, and all of them are on the page."""
        now = self.clock()
        with self.turn:
            self._told = {k: t for k, t in self._told.items() if now - t < AGAIN}
            if key in self._told or len(self._waiting) >= MOST:
                return False
            self._told[key] = now
            return True

    def quiet(self, key, client):
        """True if nobody answered a moment ago: then this one doesn't wait either."""
        with self.turn:
            q = self._quiet.get(key)
            if q is None:
                return False
            if q["until"] <= self.clock():
                del self._quiet[key]
                return False
            q["missed"] += 1
        self.changed()
        return True

    def wait(self, key, client, models, request, report, words, minutes, left_to_ask, stale, gone):
        """-> "send", "always", "local" (refused), "late" (nobody answered), "stale" (check it again), "gone" (the program left) or "full"."""
        now = self.clock()
        with self.turn:
            if len(self._waiting) >= MOST:
                return "full"
            self._no += 1
            no = self._no
            self._waiting[no] = {"id": no, "key": key, "client": client, "models": list(models), "since": int(now), "until": int(now + minutes * 60),
                                 "verdict": report.get("verdict"), "counts": report.get("counts") or {}, "words": words, "left": left_to_ask,
                                 "request": request, "answer": None}
        self.changed()
        try:
            while True:
                with self.turn:
                    me = self._waiting[no]
                    if me["answer"] is None:
                        self.turn.wait(LOOK)
                    answer = me["answer"]
                if gone():
                    return "gone"
                if answer == "local":
                    return answer
                if stale():                          # also after a yes: it was given for another text
                    return "stale"
                if answer:
                    return answer
                if self.clock() >= now + minutes * 60:
                    with self.turn:
                        if me["answer"]:             # in the last moment
                            continue
                        q = self._quiet.setdefault(key, {"client": client, "missed": 0})
                        q.update(until=self.clock() + QUIET, missed=q["missed"] + 1)
                    return "late"
        finally:
            with self.turn:
                self._waiting.pop(no, None)
            self.changed()

    def answer(self, no, answer):
        """False if it doesn't wait any more, or was answered on another device."""
        with self.turn:
            me = self._waiting.get(no)
            if me is None or me["answer"] is not None:
                return False
            me["answer"] = answer
            self._told.pop(me["key"], None)
            if answer == "always":
                for w in self._waiting.values():
                    if w["key"] == me["key"] and w["answer"] is None:
                        w["answer"] = "always"
            self.turn.notify_all()
            return True

    def free(self, key):
        """This program isn't asked about any more: whatever it has waiting goes on."""
        with self.turn:
            self._quiet.pop(key, None)
            self._told.pop(key, None)
            for w in self._waiting.values():
                if w["key"] == key and w["answer"] is None:
                    w["answer"] = "always"
            self.turn.notify_all()

    def again(self, key):
        with self.turn:
            there = self._quiet.pop(key, None) is not None
            self._told.pop(key, None)
        self.changed()
        return there

    def get(self, no):
        with self.turn:
            me = self._waiting.get(no)
            return dict(me) if me and me["answer"] is None else None

    def count(self):
        with self.turn:
            return sum(1 for w in self._waiting.values() if w["answer"] is None)

    def view(self):
        now = self.clock()
        with self.turn:
            return {"waiting": [{k: w[k] for k in ("id", "client", "models", "since", "until", "verdict", "counts", "words", "left")}
                                for w in self._waiting.values() if w["answer"] is None],
                    "quiet": [{"key": k, "client": q["client"], "missed": q["missed"], "until": int(q["until"])} for k, q in self._quiet.items() if q["until"] > now]}
