"""Sends the figures to an MQTT broker, so that Home Assistant shows them as sensors by itself (MQTT discovery).

The proxy only sends; it never subscribes, so nothing from the broker can change anything here. Topics hold a random number
instead of the computer's name. Payloads come from figures.snapshot() and nowhere else.

A small MQTT 3.1.1 client (CONNECT, PUBLISH with QoS 1, PING) with the standard library. It runs in one thread of its own: a
broker that is gone, slow or refuses only makes this thread wait, longer each time (5 seconds to 5 minutes).

What was published is remembered in mqtt_published.json, so the sensors can be removed when sharing is switched off, the
broker changes or a machine goes, also after a restart. Messages are retained: Home Assistant has them after its own restart.
"""
import hashlib
import json
import os
import random
import re
import select
import socket
import ssl
import struct
import threading
import time

DEFAULTS = {"enabled": False, "host": "", "port": 1883, "tls": False, "user": "", "password": "", "prefix": "homeassistant"}
KEEP_ALIVE = 60
TIMEOUT = 10             # seconds for one answer of the broker
AT_MOST_EVERY = 10.0     # seconds between two updates
FIRST_PAUSE, LONGEST_PAUSE = 5.0, 300.0
MOST_MODELS = 30
GIVE_UP_CLEANING = 30 * 86400
_REFUSED = {1: "it doesn't speak MQTT 3.1.1", 2: "it doesn't accept the name of this client", 3: "it isn't ready", 4: "wrong user name or password", 5: "this user isn't allowed"}


def problem(m):
    """What is wrong with these settings, or None."""
    if not re.match(r"^[\w\-/]{1,64}$", m["prefix"]):
        return "The discovery prefix may hold letters, digits, _ - and / only."
    if not m["host"] and not m["enabled"]:
        return None
    if not re.match(r"^(?:[A-Za-z0-9](?:[\w.\-]{0,252})|\[?[0-9a-fA-F:.]{2,45}\]?)$", m["host"]):
        return "The address of the broker is a name or number like 192.168.1.10 or homeassistant.local, without mqtt:// and port."
    if not 1 <= m["port"] <= 65535:
        return "The port is a number from 1 to 65535 (usually 1883, with TLS 8883)."
    if len(m["user"]) > 200:
        return "The user name is too long."
    return None


class Broken(Exception):
    """The connection or the broker, in words for the owner."""


def _text(s):
    b = s.encode() if isinstance(s, str) else s
    return struct.pack(">H", len(b)) + b


def _packet(kind, body):
    n, size = len(body), b""
    while True:
        n, low = n >> 7, n & 127
        size += bytes([low | (128 if n else 0)])
        if not n:
            return bytes([kind]) + size + body


class Client:
    def __init__(self, m, password, client_id, will):
        """will = (topic, payload) that the broker sends when this connection ends without a goodbye."""
        self.sock, self._id, self._buf = None, 0, b""
        try:
            s = socket.create_connection((m["host"].strip("[]"), m["port"]), timeout=TIMEOUT)
            s.settimeout(TIMEOUT)
            self.sock = ssl.create_default_context().wrap_socket(s, server_hostname=m["host"].strip("[]")) if m["tls"] else s
            flags = 0x02 | 0x04 | 0x08 | 0x20 | (0x80 if m["user"] else 0) | (0x40 if m["user"] and password else 0)       # a clean start, a will that is kept
            body = _text("MQTT") + bytes([4, flags]) + struct.pack(">H", KEEP_ALIVE) + _text(client_id) + _text(will[0]) + _text(will[1])
            if m["user"]:
                body += _text(m["user"]) + (_text(password) if password else b"")
            self.sock.sendall(_packet(0x10, body))
            kind, data = self._read()
            if kind != 0x20 or len(data) != 2:
                raise Broken("The other side doesn't speak MQTT.")
            if data[1]:
                raise Broken(f"The broker refuses: {_REFUSED.get(data[1], f'code {data[1]}')}.")
        except ssl.SSLError as e:
            self.close(False)
            raise Broken(f"No safe connection (TLS): {getattr(e, 'verify_message', '') or e.reason or 'failed'}.") from None
        except OSError as e:
            self.close(False)
            raise Broken(_why(e)) from None
        except Broken:
            self.close(False)
            raise

    def _exactly(self, n):
        while len(self._buf) < n:
            piece = self.sock.recv(4096)
            if not piece:
                raise Broken("The broker closed the connection.")
            self._buf += piece
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read(self):
        kind = self._exactly(1)[0]
        n = shift = 0
        while True:
            b = self._exactly(1)[0]
            n |= (b & 127) << shift
            if not b & 128:
                break
            shift += 7
            if shift > 21:
                raise Broken("The other side doesn't speak MQTT.")
        if n > 4096:                                       # nothing this client may get is long
            raise Broken("The other side doesn't speak MQTT.")
        return kind & 0xF0, self._exactly(n)

    def publish(self, topic, payload):
        """Kept by the broker, and confirmed by it."""
        try:
            self._id = self._id % 65535 + 1
            self.sock.sendall(_packet(0x33, _text(topic) + struct.pack(">H", self._id) + payload.encode()))
            until = time.time() + TIMEOUT
            while time.time() < until:
                kind, data = self._read()
                if kind == 0x40 and data[:2] == struct.pack(">H", self._id):
                    return
            raise Broken("The broker doesn't answer.")
        except OSError as e:
            raise Broken(_why(e)) from None

    def ping(self):
        try:
            self.sock.sendall(b"\xc0\x00")
            while self._read()[0] != 0xD0:
                pass
        except OSError as e:
            raise Broken(_why(e)) from None

    def closed(self):
        """Did the broker hang up, or send something? (It has nothing to say between our messages.)"""
        try:
            return bool(select.select([self.sock], [], [], 0)[0])
        except (OSError, ValueError):
            return True

    def close(self, goodbye=True):
        if self.sock is not None:
            try:
                if goodbye:
                    self.sock.sendall(b"\xe0\x00")
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def _why(e):
    if isinstance(e, socket.gaierror):
        return "This address isn't known. In Docker, names like homeassistant.local often don't work: use the IP address."
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "The broker doesn't answer."
    if isinstance(e, ConnectionRefusedError):
        return "Nothing listens at this address and port."
    return f"The connection failed: {e.strerror or type(e).__name__}."


# ---------------------------------------------------------------- what Home Assistant gets
# key, name, field of the state, unit, device class, state class, icon
SENSORS = (
    ("tokens_read_today", "Tokens read today", "tokens_in", "tokens", None, "total_increasing", "mdi:book-open-page-variant"),
    ("tokens_written_today", "Tokens written today", "tokens_out", "tokens", None, "total_increasing", "mdi:pencil"),
    ("requests_today", "Requests today", "requests", "requests", None, "total_increasing", "mdi:message-processing"),
    ("errors_today", "Errors today", "errors", "errors", None, "total_increasing", "mdi:alert-circle-outline"),
    ("cost_today", "Cost of cloud models today", "cost_usd", "USD", "monetary", "total", None),
    ("waiting", "Requests waiting", "waiting", "requests", None, "measurement", "mdi:human-queue"),
    ("running", "Requests running", "running", "requests", None, "measurement", "mdi:play-circle-outline"),
    ("machines_online", "Machines online", "machines_online", "machines", None, "measurement", "mdi:server"),
    ("waiting_time_today", "Waiting time today", "wait_s", "s", "duration", "measurement", None),
    ("waiting_time_slow_today", "Waiting time today, slowest tenth", "wait_s_slow", "s", "duration", "measurement", None),
    ("first_word_today", "Time to the first word today", "first_word_s", "s", "duration", "measurement", None),
    ("writing_speed_today", "Writing speed today", "write_tps", "tokens/s", None, "measurement", "mdi:speedometer"),
)
PARTS = (("tokens_today", "tokens today", "tokens", "tokens", "total_increasing", "mdi:counter"), ("writing_speed_today", "writing speed today", "write_tps", "tokens/s", "measurement", "mdi:speedometer"))


def messages(snap, ident, prefix, version):
    """[(topic, payload)] for one snapshot: first what describes the sensors, then their values."""
    base, node = f"llmproxy/{ident}", f"llmproxy_{ident}"
    shared = {"availability_topic": f"{base}/available", "device": {"identifiers": [node], "name": "LLM Proxy", "manufacturer": "LocalLLMProxy", "model": "LLM proxy", "sw_version": version},
              "origin": {"name": "LocalLLMProxy", "sw_version": version}}
    config, values = [], []

    def sensor(key, name, topic, field, unit, device_class, state_class, icon, sort="sensor"):
        c = {"name": name, "unique_id": f"{node}_{key}", "state_topic": topic, "value_template": "{{ value_json.%s }}" % field}
        for k, v in (("unit_of_measurement", unit), ("device_class", device_class), ("state_class", state_class), ("icon", icon)):
            if v:
                c[k] = v
        if state_class == "total":                         # money may only be a "total", which needs to know when it started
            c["last_reset_value_template"] = "{{ value_json.day_start }}"
        config.append((f"{prefix}/{sort}/{node}/{key}/config", dict(c, **shared)))

    today, days = snap["totals"]["today"], snap["course"]["days"]
    values.append((f"{base}/state", dict({k: today[k] for k in ("tokens_in", "tokens_out", "requests", "errors", "cost_usd", "wait_s", "wait_s_slow", "first_word_s", "write_tps")},
                                         waiting=snap["now"]["waiting"], running=snap["now"]["running"], machines_online=snap["now"]["machines_online"],
                                         day_start=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(days[-1]["t"])))))
    for key, name, field, unit, dc, sc, icon in SENSORS:
        sensor(key, name, f"{base}/state", field, unit, dc, sc, icon)
    models = sorted(snap["models"], key=lambda m: -m["7d"]["requests"])[:MOST_MODELS]
    for sort, rows in (("machine", snap["machines"]), ("model", sorted(models, key=lambda m: m["name"]))):
        for row in rows:
            part = f"{sort}_{hashlib.sha256(row['name'].encode()).hexdigest()[:8]}"
            t = row["today"]
            v = {"tokens": t["tokens_in"] + t["tokens_out"], "write_tps": t["write_tps"]}
            if row.get("online") is not None:
                v["online"] = "ON" if row["online"] else "OFF"
                sensor(part + "_online", f"{row['name']} online", f"{base}/{part}", "online", None, "connectivity", None, None, "binary_sensor")
            values.append((f"{base}/{part}", v))
            for key, name, field, unit, sc, icon in PARTS:
                sensor(f"{part}_{key}", f"{row['name']} {name}", f"{base}/{part}", field, unit, None, sc, icon)
    return [(t, json.dumps(p, separators=(",", ":"))) for t, p in config + values]


class Sender:
    def __init__(self, sharing, data_dir):
        self.sharing = sharing
        self.path = os.path.join(data_dir, "mqtt_published.json")
        self._wake = threading.Event()
        self._status = {"state": "off", "problem": None, "since": int(time.time()), "sensors": 0}
        self.pause = (FIRST_PAUSE, LONGEST_PAUSE)
        self.every = AT_MOST_EVERY
        threading.Thread(target=self._run, daemon=True, name="mqtt").start()

    # ---- for the page
    def status(self):
        return dict(self._status, still_there=len([1 for b in self._published() if not self._is_current(b)]))

    def wake(self):
        """The settings changed."""
        self._wake.set()

    def messages(self, snap):
        s = self.sharing
        return messages(snap, s.ident(), s.settings()["mqtt"]["prefix"], s.version)

    def _say(self, state, problem=None, sensors=None):
        old = self._status
        self._status = {"state": state, "problem": problem, "since": old["since"] if old["state"] == state else int(time.time()), "sensors": old["sensors"] if sensors is None else sensors}
        kept = getattr(self.sharing, "state", None)
        if (old["state"], old["problem"]) != (state, problem) and hasattr(kept, "touch"):
            kept.touch("share")                          # the Settings page shows it

    # ---- what is at which broker
    def _published(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def _remember(self, entries):
        entries = [e for e in entries if e["topics"]]
        if not entries:
            try:
                os.remove(self.path)
            except OSError:
                pass
            return
        tmp = self.path + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(entries, f)
        os.replace(tmp, self.path)

    @staticmethod
    def _place(m):
        return [m["host"].lower(), m["port"]]

    def _current(self):
        """The broker's settings when it is to be used, else None."""
        s = self.sharing.settings()
        return s["mqtt"] if s["enabled"] and s["mqtt"]["enabled"] and s["mqtt"]["host"] else None

    def _is_current(self, entry):
        m = self._current()
        return bool(m) and self._place(m) == self._place(entry["broker"])

    def _password(self, m):
        if not m.get("password"):
            return ""
        box = self.sharing.box()
        if box is None:
            raise Broken("The password can't be read: PROXY_VAULT_KEY is missing.")
        try:
            return box.open_text(m["password"], b"mqtt")
        except ValueError:
            raise Broken("The password can't be read with this PROXY_VAULT_KEY. Enter it again.") from None

    def _connect(self, m):
        ident = self.sharing.ident()
        return Client(m, self._password(m), f"llmproxy-{ident}", (f"llmproxy/{ident}/available", "offline"))

    # ---- the thread
    def _run(self):
        pause, clean_at = self.pause[0], 0.0
        while True:
            self._wake.clear()
            m = self._current()
            try:
                if time.time() >= clean_at and not self._clean_up():
                    clean_at = time.time() + self.pause[1]
                if m is None:
                    self._say("off", sensors=0)
                    pause = self.pause[0]
                    self._wake.wait(self.pause[1] if self._published() else None)
                    clean_at = 0.0
                    continue
                self._say("trying", self._status["problem"])
                if self._session(m):
                    pause = self.pause[0]                  # the settings changed: at once
                    clean_at = 0.0
                    continue
            except Broken as e:
                worked = self._status["state"] == "connected"
                self._say("trying", str(e))
                pause = self.pause[0] if worked else min(pause * 2, self.pause[1])
            except Exception as e:  # noqa: BLE001  (this thread has to live on)
                self._say("trying", f"Unexpected problem: {type(e).__name__}.")
                pause = min(pause * 2, self.pause[1])
            if self._wake.wait(pause * random.uniform(0.8, 1.2)):
                pause, clean_at = self.pause[0], 0.0

    def _session(self, m):
        """Sends until the settings change (True) or the connection breaks (Broken)."""
        c = self._connect(m)
        available = f"llmproxy/{self.sharing.ident()}/available"
        self.sharing.listen(True)
        try:
            sent, seen, last, pinged = {}, None, 0.0, time.time()
            while not self._wake.is_set():
                if seen is None or time.time() - last >= self.every:
                    number, snap = self.sharing.wait(seen, 1.0) if seen is not None else (self.sharing.news[0], self.sharing.figures.snapshot())
                    if number != seen:
                        self._send(c, m, dict(self.messages(snap)), sent, available, first=seen is None)
                        seen, last, pinged = number, time.time(), time.time()
                        self._say("connected", sensors=sum(1 for t in sent if t.endswith("/config")))
                else:
                    self._wake.wait(0.5)
                if c.closed():
                    raise Broken("The broker closed the connection.")
                if time.time() - pinged >= KEEP_ALIVE / 2:
                    c.ping()
                    pinged = time.time()
            if self._same(m):
                return True
            c.publish(available, "offline")
            return True
        finally:
            self.sharing.listen(False)
            c.close()

    def _same(self, m):
        return self._current() == m

    def _send(self, c, m, new, sent, available, first):
        rest = [e for e in self._published() if self._place(e["broker"]) != self._place(m)]
        mine = [e for e in self._published() if self._place(e["broker"]) == self._place(m)]
        there = {t for e in mine for t in e["topics"]} | set(sent)
        if first or set(new) - there or there - set(new) - {available}:      # written down before it is sent: nothing is forgotten
            self._remember(rest + [{"broker": m, "since": int(time.time()), "topics": sorted(there | set(new) | {available})}])
        for topic in sorted(there - set(new) - {available}):                 # a machine or model that is gone
            c.publish(topic, "")
            sent.pop(topic, None)
        for topic, payload in new.items():
            if sent.get(topic) != payload:
                c.publish(topic, payload)
                sent[topic] = payload
        if first:
            c.publish(available, "online")
        if there - set(new) - {available}:
            self._remember(rest + [{"broker": m, "since": int(time.time()), "topics": sorted(set(new) | {available})}])

    def _clean_up(self):
        """Removes the sensors from brokers that aren't used any more. False if one couldn't be reached."""
        entries, fine = self._published(), True
        for e in list(entries):
            if self._is_current(e):
                continue
            try:
                c = self._connect(e["broker"])
                try:
                    for t in e["topics"]:                  # the descriptions first, so that no sensor shows an odd value
                        c.publish(t, "")
                finally:
                    c.close()
                entries.remove(e)
            except Broken:
                fine = False
                if time.time() - e.get("since", 0) > GIVE_UP_CLEANING:
                    entries.remove(e)
            self._remember(entries)
        return fine
