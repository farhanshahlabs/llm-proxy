"""A stand-in MQTT 3.1.1 broker for the tests: strict about what it is sent, keeps retained messages, sends the will of a
client that goes without a goodbye. Modes: "ok", "silent" (never answers), "refuse" (wrong password), "deaf" (no PUBACK)."""
import socket
import struct
import threading
import time


class FakeBroker:
    def __init__(self, user=None, password=None):
        self.user, self.password, self.mode = user, password, "ok"
        self.retained, self.log, self.connects, self.problems = {}, [], [], []
        self.lock = threading.Lock()
        self.conns = []
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self.srv.close()
        self.drop()

    def drop(self):
        for c in list(self.conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _keep(self, topic, payload):
        with self.lock:
            self.log.append((time.time(), topic, payload))
            if payload:
                self.retained[topic] = payload
            else:
                self.retained.pop(topic, None)

    def _serve(self, c):
        f, will = c.makefile("rb"), None
        try:
            while True:
                b = f.read(1)
                if not b:
                    break
                n = shift = 0
                while True:
                    x = f.read(1)[0]
                    n |= (x & 127) << shift
                    shift += 7
                    if not x & 128:
                        break
                kind, d = b[0], f.read(n)

                def text(i):
                    ln = struct.unpack(">H", d[i:i + 2])[0]
                    return d[i + 2:i + 2 + ln].decode(), i + 2 + ln
                if self.mode == "silent":
                    continue
                if kind == 0x10:
                    proto, i = text(0)
                    level, flags, _keep_alive = d[i], d[i + 1], struct.unpack(">H", d[i + 2:i + 4])[0]
                    cid, i = text(i + 4)
                    topic, i = text(i)
                    payload, i = text(i)
                    will = (topic, payload)
                    user = pw = None
                    if flags & 0x80:
                        user, i = text(i)
                    if flags & 0x40:
                        pw, i = text(i)
                    if (proto, level, i) != ("MQTT", 4, len(d)) or flags & 0x26 != 0x26:
                        self.problems.append(("connect", d))
                    fine = self.mode != "refuse" and (user, pw) == (self.user, self.password)
                    self.connects.append((time.time(), cid, user, pw, fine))
                    c.sendall(b"\x20\x02\x00" + (b"\x00" if fine else b"\x04"))
                    if not fine:
                        will = None
                        break
                elif kind == 0x33:                         # QoS 1, retained
                    topic, i = text(0)
                    if any(x in topic for x in "+#") or not topic:
                        self.problems.append(("topic", topic))
                    self._keep(topic, d[i + 2:].decode())
                    if self.mode != "deaf":
                        c.sendall(b"\x40\x02" + d[i:i + 2])
                elif kind == 0xC0:
                    c.sendall(b"\xd0\x00")
                elif kind == 0xE0:                         # a goodbye: no will
                    will = None
                    break
                else:
                    self.problems.append(("packet", kind))
        except (OSError, IndexError, struct.error):
            pass
        finally:
            if will:
                self._keep(*will)
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()
            if c in self.conns:
                self.conns.remove(c)
