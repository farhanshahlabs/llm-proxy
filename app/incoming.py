"""How much of what clients send may be in memory at once.

One request may be 100 MB (max_body_mb), and 2,000 connections may be open. Without a common limit a few dozen large requests, or somebody who sends
them on purpose, take all the memory of the computer, and then nobody gets an answer. So everything over 64 KB is counted while it arrives and
until its request is over. Callers without an approved key get half of the room at most, so that they can't keep the others out.
"""
import threading

SMALL = 1 << 16            # not counted, and as much as a request may have that nobody reads
PIECE = 1 << 18


class Full(Exception):
    """No room now. The client may try again in a few seconds."""


class Room:
    def __init__(self, size):
        self.size, self._lock, self._all, self._strangers = size, threading.Lock(), 0, 0

    def take(self, n, known):
        with self._lock:
            if self._all + n > self.size or not known and self._strangers + n > self.size // 2:
                raise Full
            self._all += n
            if not known:
                self._strangers += n

    def give(self, n, known):
        with self._lock:
            self._all -= n
            if not known:
                self._strangers -= n


class Taken:
    """What one request takes of the room."""

    def __init__(self, room):
        self.room, self.n, self.known = room, 0, True

    def read(self, rfile, n, known):
        """n bytes, or fewer if the client stops before. Raises Full."""
        if n <= SMALL:
            return rfile.read(n) if n else b""
        self.known, data = known, bytearray()
        while len(data) < n:
            piece = rfile.read(min(PIECE, n - len(data)))
            if not piece:
                break
            self.room.take(len(piece), known)
            self.n += len(piece)
            data += piece
        return data

    def give_back(self):
        if self.n:
            self.room.give(self.n, self.known)
            self.n = 0
