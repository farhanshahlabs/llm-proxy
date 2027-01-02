"""The privacy check of cloud requests, in processes of its own and with a time limit.

Python does one thing at a time, and a long search in a text can't be interrupted. In the proxy's own process one strange request
could therefore stop everybody's answers. Here it only costs a process, which is stopped when its time is up. The request then stays local.

Checker().at(caller, conversation) has the functions of sanitize.py that the check needs. The real values and their placeholders stay
with the proxy: the process that checks asks for each placeholder (vault.Session). It gets nothing of the proxy's environment, like keys.
"""
import contextlib
import os
import pickle
import signal
import struct
import subprocess
import sys
import threading
import time

MOST = 4                      # processes; each needs about 40 MB, and they are started when needed
FOR_ONE = 2                   # of them for one client
SPARE_AFTER = 600             # seconds: all but one end when nobody needs them
_SESSION = ("placeholder_for", "reserve_existing", "is_issued")


class Kept(Exception):
    """The request must not leave: answer it locally (reason goes into X-LocalLLM-Note)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def seconds_for(size):
    """How long a check may take. On a Mac 100,000 characters need about a second, on a small server five."""
    return min(180.0, float(os.environ.get("LLM_PROXY_CHECK_SECONDS") or 20) + size / 20000)


def _send(pipe, obj):
    data = pickle.dumps(obj, protocol=4)
    pipe.write(struct.pack(">Q", len(data)))
    pipe.write(data)
    pipe.flush()


def _receive(pipe):
    head = pipe.read(8)
    if len(head or b"") < 8:
        raise EOFError
    n = struct.unpack(">Q", head)[0]
    data = pipe.read(n)
    if len(data) < n:
        raise EOFError
    return pickle.loads(data)


def _size(obj):
    if isinstance(obj, str):
        return 0 if obj.startswith("data:") else len(obj)
    if isinstance(obj, dict):
        return sum(map(_size, obj.values()))
    return sum(map(_size, obj)) if isinstance(obj, (list, tuple)) else 0


# How a process of its own finds this package, wherever it lies. Its folder comes last, so that nothing in it is taken for a part of Python.
_HOME = os.path.dirname(os.path.abspath(__file__))
for _ in range(__name__.count(".")):
    _HOME = os.path.dirname(_HOME)
_START = "import sys; sys.path[:1] = []; sys.path.append(sys.argv[1]); from importlib import import_module; import_module(sys.argv[2]).work()"


class _Worker:
    def __init__(self):
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TMPDIR", "TEMP", "LD_LIBRARY_PATH", "LLM_PROXY_CHECK_SECONDS")}
        self.proc = subprocess.Popen([sys.executable, "-B", "-c", _START, _HOME, __name__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        self.used = time.time()
        self.last = None              # the conversation it saw last: it remembers what it found in texts

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        with contextlib.suppress(OSError):
            self.proc.kill()
        self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            with contextlib.suppress(OSError):
                pipe.close()

    def run(self, name, args, session, seconds):
        """The answer of one of the functions, within that time. Raises Kept; then the process is gone."""
        late = threading.Event()

        def stop():
            late.set()
            with contextlib.suppress(OSError):
                self.proc.kill()
        timer = threading.Timer(seconds, stop)
        timer.daemon = True
        timer.start()
        held = None
        try:
            _send(self.proc.stdin, (name, args, seconds))
            while True:
                kind, what, more = _receive(self.proc.stdout)
                if kind == "done":
                    return what
                if kind == "failed":
                    raise Kept(f"the privacy check failed ({what})")
                if what == "batch":
                    if more and held is None:
                        held = session.batch()
                        held.__enter__()
                    elif not more and held is not None:
                        held, now = None, held
                        now.__exit__(None, None, None)
                    _send(self.proc.stdin, None)
                elif what in _SESSION:
                    _send(self.proc.stdin, getattr(session, what)(*more))
                else:
                    raise Kept("the privacy check failed")
        except (OSError, EOFError, ValueError, pickle.PickleError):
            self.stop()
            raise Kept("the privacy check took too long" if late.is_set() else "the privacy check stopped") from None
        except BaseException:
            if held is not None or self.proc.poll() is None:
                self.stop()                    # it may still wait for an answer
            raise
        finally:
            timer.cancel()
            if held is not None:
                held.__exit__(None, None, None)
            if late.is_set():
                self.stop()


class Checker:
    def __init__(self):
        self._cond = threading.Condition()
        self._idle, self._busy = [], {}        # processes; how many each client uses
        self._closed = False

    def at(self, caller, conversation=None):
        return _At(self, caller, conversation)

    def _take(self, caller, conversation, seconds):
        end = time.time() + seconds
        with self._cond:
            while True:
                if self._closed:
                    raise Kept("the proxy is stopping")
                if self._busy.get(caller, 0) < FOR_ONE:
                    for w in [w for w in self._idle if not w.alive()]:
                        self._idle.remove(w)
                        w.stop()
                    if self._idle:
                        w = next((w for w in self._idle if w.last == conversation), self._idle[-1])
                        self._idle.remove(w)
                        break
                    if sum(self._busy.values()) < MOST:
                        try:
                            w = _Worker()
                        except OSError as e:
                            raise Kept(f"the privacy check could not start ({e.strerror})") from None
                        break
                if not self._cond.wait(max(0, end - time.time())):
                    raise Kept("the privacy check had no time for it")
            self._busy[caller] = self._busy.get(caller, 0) + 1
            return w

    def _give(self, caller, w):
        old = []
        with self._cond:
            self._busy[caller] -= 1
            if not self._busy[caller]:
                del self._busy[caller]
            w.used = time.time()
            if w.alive() and not self._closed:
                self._idle.append(w)
            else:
                old.append(w)
            for x in self._idle[:-1]:
                if x.used < time.time() - SPARE_AFTER:
                    self._idle.remove(x)
                    old.append(x)
            self._cond.notify_all()
        for x in old:
            x.stop()

    def run(self, caller, conversation, name, args, session=None):
        seconds = seconds_for(_size(args[0]))
        w = self._take(caller, conversation, seconds)
        try:
            w.last = conversation
            return w.run(name, args, session, seconds)
        finally:
            self._give(caller, w)

    def close(self):
        with self._cond:
            self._closed = True
            idle, self._idle = self._idle, []
            self._cond.notify_all()
        for w in idle:
            w.stop()


class _At:
    """Like the module sanitize, for one conversation of one client."""

    def __init__(self, checker, caller, conversation):
        self._run = lambda name, args, session=None: checker.run(caller, conversation, name, args, session)

    def scan_request(self, body, settings=None):
        return self._run("scan_request", (body, settings))

    def anonymise_request(self, body, session, findings, settings=None):
        return self._run("anonymise_request", (body, findings, settings), session)

    def replaced(self, body, session, findings, settings=None):
        """(body to send, report, what the final check still finds, secrets still readable), in one go."""
        return self._run("replaced", (body, findings, settings), session)

    def unhidden(self, body, findings, others):
        return self._run("unhidden", (body, findings, others))


# ---------------------------------------------------------------- in the other process

class _Session:
    """The proxy's vault.Session, by asking it."""

    def __init__(self, ask):
        self._ask, self._known = ask, {}

    def placeholder_for(self, real, kind, context_text=""):
        key = (real, kind, context_text)
        if key not in self._known:
            self._known[key] = self._ask("placeholder_for", key)
        return self._known[key]

    def reserve_existing(self, text):
        return self._ask("reserve_existing", (text,))

    def is_issued(self, text):
        return self._ask("is_issued", (text,))

    @contextlib.contextmanager
    def batch(self):
        self._ask("batch", True)
        try:
            yield self
        finally:
            self._ask("batch", False)


def _worker():
    out, inp = sys.stdout.buffer, sys.stdin.buffer
    sys.stdout = sys.stderr                    # nothing else may get between the answers
    with contextlib.suppress(OSError, AttributeError):
        os.nice(5)                             # the proxy itself goes first
    from . import sanitize

    def ask(what, args):
        _send(out, ("ask", what, args))
        return _receive(inp)

    while True:
        try:
            name, args, seconds = _receive(inp)
        except EOFError:
            return
        if hasattr(signal, "alarm"):           # ends it even if the proxy is gone meanwhile
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(int(seconds) + 10)
        try:
            if name == "scan_request":
                answer = sanitize.scan_request(*args)
            elif name == "unhidden":
                answer = sanitize.unhidden(*args)
            elif name in ("anonymise_request", "replaced"):
                body, findings, settings = args
                answer = (sanitize.replaced if name == "replaced" else sanitize.anonymise_request)(body, _Session(ask), findings, settings)
            else:
                raise ValueError("unknown")
        except EOFError:
            return
        except Exception as e:  # noqa: BLE001  (its text could hold a piece of the request)
            _send(out, ("failed", type(e).__name__, None))
        else:
            _send(out, ("done", answer, None))
        if hasattr(signal, "alarm"):
            signal.alarm(0)


def work():
    """What the process does until the program that started it is gone."""
    with contextlib.suppress(BrokenPipeError, KeyboardInterrupt):
        _worker()
