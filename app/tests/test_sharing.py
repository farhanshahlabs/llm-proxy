"""Sharing the figures: who may read them, what is in them, the stream, Prometheus and MQTT. Home Assistant and the broker are
stand-ins (fake_broker.py)."""
import http.client
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import secretbox  # noqa: E402
from fake_broker import FakeBroker  # noqa: E402
from test_cloud_e2e import ADMIN  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8  # noqa: E402

SECRETS = ("Sunflower77x", "alice-phone", "Virtanen", "192.168.7.21", "saras")


class SharingCase(ProxyCase):
    machines = {"saras-macbook": {"models": [Q8, Q4], "loaded": Q8}, "m1": {"models": [Q4], "loaded": Q4}}
    config = {"default_chain": [Q8, Q4]}
    extra_env = {"LLM_PROXY_ADMIN_KEY": "admin-key-for-tests-123", "PROXY_VAULT_KEY": "vault-key-for-tests-0123456789"}

    def setUp(self):
        super().setUp()
        self.key = self.share("keys", name="Grafana")["key"]

    def share(self, action, method="POST", status=200, **body):
        st, data, _ = self.req(method, "/api/share/" + action, body, headers=ADMIN)
        self.assertEqual(st, status, data)
        return data

    def on(self, **more):
        self.share("settings", enabled=True, **more)

    def get(self, path, key=None, **headers):
        return self.req("GET", path, headers=dict(headers, **({"Authorization": "Bearer " + key} if key else {})))

    def private_traffic(self):
        """Requests with something private in every place a client can write to."""
        for h in ({"X-Client": "alice-phone"}, {"X-Client": "Virtanen"}, {"Authorization": "Bearer Sunflower77x"}):
            self.assertEqual(self.chat(Q8, headers=h, text="my password: Sunflower77x", user="Virtanen")[0], 200)
        self.chat("Sunflower77x", headers={"X-Client": "alice-phone"})                          # a model nobody has
        db = os.path.join(self.tmp.name, "data", "requests.db")
        self.wait_for(lambda: sqlite3.connect(db).execute("SELECT COUNT(*) FROM requests WHERE status = 'ok'").fetchone()[0] >= 3)

    def clean(self, text):
        for s in SECRETS:
            self.assertNotIn(s, text)


class TestWhoMayRead(SharingCase):
    def test_off_until_switched_on(self):
        for path in ("/v1/stats", "/v1/stats/stream"):
            self.assertEqual(self.get(path, self.key)[0], 403)
            self.assertEqual(self.req("GET", path, headers=ADMIN)[0], 403)
        self.assertEqual(self.get("/metrics", self.key)[0], 403)
        self.assertEqual(self.get("/metrics")[0], 200)     # as it always was
        self.assertNotIn("llmproxy_tokens_total", str(self.get("/metrics")[1]))

    def test_keys(self):
        self.on()
        self.assertEqual(self.get("/v1/stats", self.key)[0], 200)
        self.assertEqual(self.req("GET", "/v1/stats", headers={"X-Api-Key": self.key})[0], 200)
        self.assertEqual(self.req("GET", "/v1/stats", headers=ADMIN)[0], 200)
        ordinary = self.req("POST", "/api/keys/create", {"name": "alice"}, headers=ADMIN)[1]["key"]
        for k in (None, "llmstats_wrong", ordinary, self.key[:-1]):
            self.assertEqual(self.get("/v1/stats", k)[0], 401, k)
            self.assertEqual(self.get("/v1/stats/stream", k)[0], 401, k)
        kept = open(os.path.join(self.tmp.name, "data", "state.json")).read()
        self.assertNotIn(self.key, kept)
        kid = self.req("GET", "/api/share", headers=ADMIN)[1]["keys"][0]
        self.assertTrue(kid["last_used"])
        self.share("keys", "DELETE", id=kid["id"])
        self.assertEqual(self.get("/v1/stats", self.key)[0], 401)

    def test_a_key_for_figures_opens_nothing_else(self):
        self.on(prometheus=True)
        for h in ({"Authorization": "Bearer " + self.key}, {"X-Api-Key": self.key}, {"X-Admin-Key": self.key}):
            for method, path in (("GET", "/v1/models"), ("GET", "/api/state"), ("GET", "/api/stats"), ("GET", "/api/export"), ("GET", "/api/share"), ("GET", "/v1/queue"), ("GET", "/api/cloud/status"),
                                 ("POST", "/v1/chat/completions"), ("POST", "/api/import"), ("POST", "/api/share/settings"), ("DELETE", "/api/keys"), ("POST", "/v1/stats")):
                body = {"messages": [{"role": "user", "content": "hi"}]} if method != "GET" else None
                st, data, _ = self.req(method, path, body, headers=h)
                self.assertEqual((st, data["error"]["code"]), (403, "stats_key_only"), path)
        self.assertEqual(self.req("GET", "/api/state", headers=ADMIN)[1]["keys"]["pending"], [])   # not even a trace

    def test_the_settings_need_the_admin(self):
        for path in ("/api/share", "/api/share/preview", "/api/export"):
            self.assertEqual(self.get(path)[0], 401)
        for a in ("settings", "keys", "names", "mqtt"):
            self.assertEqual(self.req("POST", "/api/share/" + a, {"enabled": True})[0], 401)
        self.assertFalse(self.req("GET", "/api/share", headers=ADMIN)[1]["enabled"])


class TestWhatIsShared(SharingCase):
    def test_nothing_private_in_any_way_out(self):
        broker = FakeBroker()
        self.addCleanup(broker.stop)
        self.on(prometheus=True)
        self.share("mqtt", enabled=True, host="127.0.0.1", port=broker.port)
        self.private_traffic()
        time.sleep(2.5)
        st, snap, _ = self.get("/v1/stats", self.key)
        self.assertGreaterEqual(snap["totals"]["today"]["ok"], 3)
        self.assertEqual({m["name"] for m in snap["machines"]}, {"Machine 1", "Machine 2"})
        self.clean(json.dumps(snap))
        self.clean(self.get("/metrics", self.key)[1].decode())
        self.clean(json.dumps(self.req("GET", "/api/share/preview", headers=ADMIN)[1]))
        self.wait_for(lambda: any(t.endswith("/state") and json.loads(p)["requests"] for _w, t, p in broker.log), timeout=25)
        self.clean(json.dumps(broker.log))
        self.assertNotIn(self.env["LLM_PROXY_DATA_DIR"], json.dumps(broker.log))

    def test_names(self):
        self.on()
        for bad in ("Sara's Mac", "Matti Virtanen", "nas.koti.fi", "Machine 1"):
            self.share("names", status=400, id="m1", name=bad)
        self.share("names", id="m1", name="Office Mac")
        self.share("names", status=400, id="saras-macbook", name="office mac")
        self.assertIn("Office Mac", json.dumps(self.get("/v1/stats", self.key)[1]))
        # a word that is hidden from now on disappears at once
        self.assertEqual(self.req("POST", "/api/cloud/gatekeeper", {"privacy": {"extra_words": ["Office"]}}, headers=ADMIN)[0], 200)
        self.assertNotIn("Office", json.dumps(self.get("/v1/stats", self.key)[1]))

    def test_the_preview_is_what_is_sent(self):
        self.on()
        self.chat(Q8)
        time.sleep(1)
        seen, sent = self.req("GET", "/api/share/preview", headers=ADMIN)[1]["json"], self.get("/v1/stats", self.key)[1]
        for x in (seen, sent):
            x.pop("generated")
        self.assertEqual(seen, sent)


class Reader(threading.Thread):
    """Reads the stream and notes when each event came."""

    def __init__(self, port, key):
        super().__init__(daemon=True)
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        self.conn.request("GET", "/v1/stats/stream", headers={"Authorization": "Bearer " + key})
        self.r = self.conn.getresponse()
        self.events, self.ended = [], False
        self.start()

    def run(self):
        try:
            for line in self.r:
                if line.startswith(b"data: "):
                    self.events.append((time.time(), json.loads(line[6:])))
        except OSError:
            pass
        self.ended = True


class TestStream(SharingCase):
    def test_start_change_and_end(self):
        self.on()
        r = Reader(self.port, self.key)
        self.wait_for(lambda: r.events)
        self.assertEqual(r.r.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        t0 = time.time()
        self.chat(Q8)
        self.wait_for(lambda: r.events[-1][1]["totals"]["today"]["requests"] == 1)
        self.assertLess(r.events[-1][0] - t0, 5)
        n = len(r.events)
        time.sleep(5)
        self.assertLessEqual(len(r.events) - n, 1)         # nothing new, nothing sent (the queue may just have emptied)
        self.share("settings", enabled=False)              # switched off: the stream ends
        self.wait_for(lambda: r.ended, timeout=10)

    def test_at_most_20_and_places_come_back(self):
        self.on()
        rs = [Reader(self.port, self.key) for _ in range(20)]
        self.wait_for(lambda: all(r.events for r in rs))
        st, data, h = self.get("/v1/stats/stream", self.key)
        self.assertEqual((st, h["Retry-After"]), (503, "60"))
        self.assertEqual(self.chat(Q8)[0], 200)            # requests are answered all the same
        for r in rs[:5]:
            r.r.close()
            r.conn.close()
        self.wait_for(lambda: self.req("GET", "/api/share", headers=ADMIN)[1]["readers"] <= 15)
        Reader(self.port, self.key)

    def test_a_reader_that_takes_nothing_holds_nobody_up(self):
        self.on()
        lazy = [http.client.HTTPConnection("127.0.0.1", self.port) for _ in range(10)]
        for c in lazy:
            c.request("GET", "/v1/stats/stream", headers={"Authorization": "Bearer " + self.key})        # and never read
        r = Reader(self.port, self.key)
        self.wait_for(lambda: r.events)
        t0 = time.time()
        for _ in range(5):
            self.assertEqual(self.chat(Q8)[0], 200)
        self.assertLess(time.time() - t0, 5)
        self.wait_for(lambda: r.events[-1][1]["totals"]["today"]["requests"] == 5)
        for c in lazy:
            c.close()


def parse_prometheus(text):
    """A strict reader of the text format: {(name, ((label, value), ...)): number}. Raises on anything that isn't right."""
    out, types = {}, {}
    line_rx = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{((?:[a-zA-Z_]\w*="(?:[^"\\\n]|\\["\\n])*",?)*)\})? (-?(?:\d+(?:\.\d+)?(?:e[+-]?\d+)?|Inf)|NaN)$')
    assert text.endswith("\n")
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            _, _, name, kind = line.split(" ")
            assert name not in types, name
            types[name] = kind
        elif not line.startswith("# HELP "):
            m = line_rx.match(line)
            assert m, line
            base = re.sub(r"_(?:bucket|sum|count)$", "", m.group(1))
            assert m.group(1) in types or types.get(base) == "histogram", line
            key = (m.group(1), tuple(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or "")))
            assert key not in out, line
            out[key] = float(m.group(3))
    return out


class TestPrometheus(SharingCase):
    def test_counters(self):
        self.on(prometheus=True)
        self.assertEqual(self.get("/metrics")[0], 401)
        for _ in range(3):
            self.chat(Q8)
        self.chat("no-such-model")
        time.sleep(0.5)
        m = parse_prometheus(self.get("/metrics", self.key)[1].decode())
        snap = self.get("/v1/stats", self.key)[1]["totals"]["today"]
        total = lambda name, **want: sum(v for (n, lab), v in m.items() if n == name and all(dict(lab).get(k) == x for k, x in want.items()))  # noqa: E731
        self.assertEqual(total("llmproxy_requests_total", result="ok"), 3)
        self.assertEqual(total("llmproxy_requests_total"), snap["requests"])
        self.assertEqual((total("llmproxy_tokens_total", direction="in"), total("llmproxy_tokens_total", direction="out")), (snap["tokens_in"], snap["tokens_out"]))
        self.assertEqual(total("llmproxy_wait_seconds_count"), total("llmproxy_wait_seconds_bucket", le="+Inf"))
        self.assertEqual({dict(lab)["machine"] for (n, lab) in m if n == "llmproxy_machine_up"}, {"Machine 1", "Machine 2"})
        for name in {n[:-7] for n, _l in m if n.endswith("_bucket")}:                           # a distribution never goes down
            by = {}
            for (n, lab), v in m.items():
                if n == name + "_bucket":
                    by.setdefault(tuple(x for x in lab if x[0] != "le"), []).append(v)
            for steps in by.values():
                self.assertEqual(steps, sorted(steps), name)

    def test_an_import_or_a_new_name_never_lowers_a_counter(self):
        self.on(prometheus=True)
        self.chat(Q8)
        time.sleep(0.5)
        before = parse_prometheus(self.get("/metrics", self.key)[1].decode())
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", "/api/export", headers=ADMIN)
        data = c.getresponse().read()
        c.request("POST", "/api/import", body=data, headers=ADMIN)
        seen = json.loads(c.getresponse().read())
        self.assertEqual(self.req("POST", "/api/import/apply", {"id": seen["id"]}, headers=ADMIN)[0], 200)
        after = parse_prometheus(self.get("/metrics", self.key)[1].decode())
        for k, v in before.items():
            if k[0].endswith(("_total", "_bucket", "_count")):
                self.assertGreaterEqual(after[k], v, k)


@unittest.skipUnless(secretbox.AESGCM, "the broker's password needs the cryptography package")
class TestMqtt(SharingCase):
    def setUp(self):
        super().setUp()
        self.broker = FakeBroker("proxy", "Broker-pass-77")
        self.addCleanup(self.broker.stop)
        self.on()

    def mqtt(self, status=200, **kw):
        return self.share("mqtt", status=status, **dict({"enabled": True, "host": "127.0.0.1", "port": self.broker.port, "user": "proxy", "password": "Broker-pass-77"}, **kw))

    def status(self):
        return self.req("GET", "/api/share", headers=ADMIN)[1]["mqtt_status"]

    def connected(self, timeout=20):
        self.wait_for(lambda: self.status()["state"] == "connected", timeout=timeout, msg="connected")

    def value(self, end):
        return next((json.loads(p) for t, p in self.broker.retained.items() if t.endswith(end)), None)

    def test_home_assistant_finds_the_sensors(self):
        self.mqtt()
        self.connected()
        keep = self.broker.retained
        configs = {t: json.loads(p) for t, p in keep.items() if t.endswith("/config")}
        self.assertEqual(len(configs), self.status()["sensors"])
        ids = [c["unique_id"] for c in configs.values()]
        self.assertEqual(len(ids), len(set(ids)))
        for t, c in configs.items():
            self.assertRegex(t, r"^homeassistant/(sensor|binary_sensor)/llmproxy_[0-9a-f]{8}/[\w\-]+/config$")
            self.assertIn(c["state_topic"], keep)          # its value is there
            field = re.fullmatch(r"\{\{ value_json\.(\w+) \}\}", c["value_template"]).group(1)
            self.assertIn(field, json.loads(keep[c["state_topic"]]))
            self.assertEqual(keep[c["availability_topic"]], "online")
            if c.get("device_class") == "monetary":        # rules of Home Assistant for its long-term statistics
                self.assertEqual((c["state_class"], c["unit_of_measurement"]), ("total", "USD"))
                self.assertIn("last_reset_value_template", c)
            elif c.get("device_class") == "duration":
                self.assertEqual((c["state_class"], c["unit_of_measurement"]), ("measurement", "s"))
            elif c.get("device_class") == "connectivity":
                self.assertTrue(t.startswith("homeassistant/binary_sensor/"))
                self.assertNotIn("state_class", c)
            else:
                self.assertIn(c["state_class"], ("total_increasing", "measurement"))
        self.assertEqual(self.broker.problems, [])
        self.chat(Q8)
        self.wait_for(lambda: self.value("/state")["requests"] == 1, timeout=20, msg="the new value")

    def test_offline_when_the_proxy_stops(self):
        self.mqtt()
        self.connected()
        self.proxy.kill()
        self.wait_for(lambda: [p for t, p in self.broker.retained.items() if t.endswith("/available")] == ["offline"], timeout=10)

    def test_switched_off_removes_everything(self):
        self.mqtt()
        self.connected()
        self.assertTrue(self.broker.retained)
        self.mqtt(enabled=False)
        self.wait_for(lambda: not self.broker.retained, timeout=20, msg="all removed")
        self.wait_for(lambda: self.status()["state"] == "off" and self.status()["still_there"] == 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "data", "mqtt_published.json")))

    def test_the_main_switch_too_and_after_a_restart(self):
        self.mqtt()
        self.connected()
        self.broker.mode = "silent"                        # the broker can't be told now
        self.broker.drop()
        self.share("settings", enabled=False)
        self.assertEqual(self.status()["still_there"], 1)
        self.proxy.terminate()
        self.proxy.wait(10)
        self.broker.mode = "ok"
        import subprocess
        self.proxy = subprocess.Popen([sys.executable, self.program], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: self.ok_get("/health"))
        self.wait_for(lambda: not self.broker.retained, timeout=20, msg="removed after the restart")

    def test_another_broker(self):
        self.mqtt()
        self.connected()
        other = FakeBroker()
        self.addCleanup(other.stop)
        self.mqtt(port=other.port, user="", password="")
        self.wait_for(lambda: other.retained and not self.broker.retained, timeout=20)

    def test_a_machine_that_is_gone(self):
        self.mqtt()
        self.connected()
        n = len(self.broker.retained)
        self.req("DELETE", "/api/machines", {"id": "m1"}, headers=ADMIN)
        self.wait_for(lambda: len(self.broker.retained) < n and "Machine 2 online" not in json.dumps(self.broker.retained), timeout=25)

    def test_the_password_is_kept_encrypted_and_never_shown(self):
        self.mqtt()
        self.connected()
        for root, _d, files in os.walk(os.path.join(self.tmp.name, "data")):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    self.assertNotIn(b"Broker-pass-77", fh.read(), f)
        self.assertNotIn("Broker-pass-77", json.dumps(self.req("GET", "/api/share", headers=ADMIN)[1]) + json.dumps(self.req("GET", "/api/state", headers=ADMIN)[1]))
        self.share("mqtt", prefix="ha2")                   # other settings keep it
        self.connected()
        self.assertEqual(self.broker.connects[-1][3], "Broker-pass-77")
        self.wait_for(lambda: all(not t.startswith("homeassistant/") for t in self.broker.retained), timeout=15)

    def test_bad_brokers_never_delay_a_request(self):
        for change in ({"password": "wrong"}, {"port": 1}, {"host": "192.0.2.1"}, "silent", "deaf"):
            if isinstance(change, str):
                self.broker.mode = change
                self.mqtt()
            else:
                self.mqtt(**change)
            t0 = time.time()
            for _ in range(3):
                self.assertEqual(self.chat(Q8)[0], 200)
            self.assertLess(time.time() - t0, 3, change)
            if change in ({"password": "wrong"}, {"port": 1}):
                self.wait_for(lambda: self.status()["problem"], timeout=15)
                self.assertRegex(self.status()["problem"], "wrong user name or password|Nothing listens")

    def test_it_waits_longer_each_time(self):
        self.broker.mode = "refuse"
        self.mqtt()
        time.sleep(16)
        self.assertLessEqual(len(self.broker.connects), 4)
        self.broker.mode = "ok"
        self.mqtt()                                        # saved again: at once
        self.connected(8)

    def test_wrong_settings(self):
        for bad in ({"host": "mqtt://x"}, {"host": "a b"}, {"host": ""}, {"port": 0}, {"port": 70000}, {"prefix": "a/#"}, {"port": "x"}):
            self.assertTrue(self.mqtt(status=400, **bad)["error"], bad)


class TestHistoryThroughTheProxy(SharingCase):
    def export(self, path="/api/export", headers=ADMIN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request("GET", path, headers=headers)
        r = c.getresponse()
        return r.status, r.read(), dict(r.getheaders())

    def bring_in(self, data, headers=ADMIN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request("POST", "/api/import", body=data, headers=headers)
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def test_round_trip(self):
        self.private_traffic()
        st, data, h = self.export()
        self.assertEqual((st, h["Content-Type"]), (200, "application/gzip"))
        self.assertRegex(h["Content-Disposition"], r'filename="llmproxy-history-\d{4}-\d\d-\d\d\.jsonl\.gz"')
        st, seen = self.bring_in(data)
        self.assertEqual((st, seen["tables"]["requests"]["new"]), (200, 0))
        self.assertTrue(seen["file"]["private"])
        db = os.path.join(self.tmp.name, "data", "requests.db")
        before = self.req("GET", "/api/stats?range=all&group=tag", headers=ADMIN)[1]
        c = sqlite3.connect(db)                            # the history is lost
        c.execute("DELETE FROM requests")
        c.commit()
        c.close()
        time.sleep(5.2)                                    # the page remembers its figures for 5 seconds
        self.assertEqual(self.req("GET", "/api/stats?range=all&group=tag", headers=ADMIN)[1]["kpis"]["requests"], 0)
        st, seen = self.bring_in(data)
        st, done, _ = self.req("POST", "/api/import/apply", {"id": seen["id"]}, headers=ADMIN)
        self.assertEqual((st, done["added"]["requests"]), (200, before["kpis"]["requests"]))
        after = self.req("GET", "/api/stats?range=all&group=tag", headers=ADMIN)[1]
        for part in ("kpis", "by_tag", "by_model", "by_backend"):
            self.assertEqual(after[part], before[part])
        self.assertIn("imported: ", json.dumps(after["events"]))

    def test_without_the_private_parts(self):
        import gzip
        self.private_traffic()
        st, data, h = self.export("/api/export?private=0")
        self.assertIn("without-names", h["Content-Disposition"])
        self.clean(gzip.decompress(data).decode())

    def test_only_with_the_admin_key(self):
        ordinary = {"Authorization": "Bearer " + self.req("POST", "/api/keys/create", {"name": "alice", "cloud": True}, headers=ADMIN)[1]["key"]}
        for h in ({}, ordinary):
            self.assertEqual(self.export(headers=h)[0], 401)
            self.assertEqual(self.bring_in(b"x" * 100, headers=h)[0], 401)
            self.assertEqual(self.req("POST", "/api/import/apply", {"id": "x"}, headers=h)[0], 401)

    def test_bad_files(self):
        st, seen = self.bring_in(b"no export")
        self.assertEqual((st, seen["ok"]), (400, False))
        self.assertIn("not an export", seen["error"])
        self.assertEqual(self.req("POST", "/api/import/apply", {"id": "x"}, headers=ADMIN)[0], 400)
        self.assertEqual([n for n in os.listdir(os.path.join(self.tmp.name, "data")) if n.startswith("import-")], [])


class TestWithoutAnAdminKey(ProxyCase):
    """Open settings (an old install): the export still needs an admin key."""

    def test_export_is_refused(self):
        self.assertEqual(self.req("GET", "/api/export")[0], 403)
        self.assertEqual(self.req("POST", "/api/import", {})[0], 403)
        self.assertEqual(self.req("GET", "/v1/stats")[0], 403)
        self.assertEqual(self.req("POST", "/api/share/settings", {"enabled": True})[0], 200)
        self.assertEqual(self.req("GET", "/v1/stats")[0], 401)                                   # a key is needed all the same


if __name__ == "__main__":
    unittest.main()
