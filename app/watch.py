"""Is the client still there? While a machine or a cloud service works, one thread looks at all connections twice a second. When a client
has left, the connection to whoever works for it is cut, so a stopped program doesn't keep a machine busy for minutes."""
import select
import socket
import threading

EVERY = 0.5                      # seconds


def gone(sock):
    """True if the client closed its end of the connection. Never waits."""
    try:
        if hasattr(select, "poll"):          # select() can't take more than 1024 open files
            p = select.poll()
            p.register(sock, select.POLLIN)
            if not p.poll(0):
                return False
        elif not select.select([sock], [], [], 0)[0]:
            return False
        return sock.recv(1, socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0)) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except (OSError, ValueError):            # closed on our side too
        return True


def cut(sock):
    """End a connection that another thread is reading from; that thread wakes up at once."""
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)      # also under TLS: the layer above belongs to the thread that reads
    except (OSError, AttributeError, TypeError):
        pass


class Watch:
    """One request. hold(how) says what to do if the client leaves from now on; it is done at once if the client has left already."""

    def __init__(self, sock):
        self.sock, self.left = sock, threading.Event()
        self._lock, self._how = threading.Lock(), None

    def hold(self, how):
        with self._lock:
            self._how = how
            late = self.left.is_set()
        if late and how:
            how()

    def look(self):
        """True if the client has left."""
        if self.left.is_set():
            return True
        if not gone(self.sock):
            return False
        with self._lock:
            self.left.set()
            how = self._how
        if how:
            how()
        return True


class Watchers:
    def __init__(self):
        self._all, self._lock, self._some = set(), threading.Lock(), threading.Event()
        self._running = False

    def add(self, w):
        with self._lock:
            self._all.add(w)
            if not self._running:
                self._running = True
                threading.Thread(target=self._run, daemon=True).start()
        self._some.set()

    def drop(self, w):
        with self._lock:
            self._all.discard(w)

    def _run(self):
        pause = threading.Event()
        while True:
            with self._lock:
                now = list(self._all)
                if not now:
                    self._some.clear()
            if not now:
                self._some.wait()
                continue
            for w in now:
                try:
                    w.look()
                except Exception:  # noqa: BLE001  (one odd connection must not end the watch over all others)
                    self.drop(w)
            pause.wait(EVERY)
