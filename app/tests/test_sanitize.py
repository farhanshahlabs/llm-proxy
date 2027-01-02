"""Tests for sanitize.py: every pattern and key name (hits and near misses), a realistic corpus (Home Assistant YAML,
a log, Python code, chat) measured for catches AND false positives, request walking, keep_local, anonymising,
final_check, and speed on a 200 KB agent request.

All secrets here are fake. Key-shaped values are assembled at run time so the file itself holds no string that a
secret scanner (e.g. GitHub push protection) would flag.

Run from app/:  python -m unittest tests.test_sanitize"""
import base64
import copy
import json
import os
import random
import string
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from privacykit import restore  # noqa: E402
from privacykit import sanitize  # noqa: E402
from privacykit import vault  # noqa: E402

_rng = random.Random(2026)


def rand(n, alphabet=string.ascii_letters + string.digits):
    return "".join(_rng.choice(alphabet) for _ in range(n))


def b64url(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


# Fake key-shaped values, built at run time.
GH_TOKEN = "gh" + "p_" + rand(36)
OPENAI_KEY = "sk-" + "proj-" + rand(40)
ANTHROPIC_KEY = "sk-" + "ant-" + "api03-" + rand(40)
SLACK_TOKEN = "xo" + "xb-" + "123456789012-" + rand(24)
AWS_KEY = "AK" + "IA" + rand(16, string.ascii_uppercase + string.digits)
GOOGLE_KEY = "AI" + "za" + rand(35)
HF_TOKEN = "hf" + "_" + rand(34)
PROXY_KEY = "llm" + "_" + rand(32)
HA_TOKEN = ".".join([b64url({"alg": "HS256", "typ": "JWT"}),
                     b64url({"iss": rand(32, "0123456789abcdef"), "iat": 1734700000, "exp": 2050060000}),
                     rand(43, string.ascii_letters + string.digits + "-_")])
OWM_APPID = rand(32, "0123456789abcdef")
ESPHOME_KEY = base64.b64encode(bytes(_rng.randrange(256) for _ in range(32))).decode()
SESSION_KEY = "Zx8kQ2mN7vB4cR1tY6uI3oP9aS5dF0gH"
PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "\n".join(rand(70) for _ in range(5)) + \
      "\n-----END OPENSSH PRIVATE KEY-----"

HA_CONFIG = """homeassistant:
  name: Koti
  latitude: 60.16952
  longitude: 24.93545
  elevation: 112
  unit_system: metric
  time_zone: Europe/Helsinki
  external_url: https://kotimatti.duckdns.org:8123
  internal_url: http://192.168.50.10:8123
  allowlist_external_dirs:
    - /config/www

http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 172.30.33.0/24
    - 127.0.0.1

mqtt:
  broker: 192.168.50.2
  username: mqtt_matti
  password: !secret mqtt_password

recorder:
  db_url: postgresql://hauser:Pg-Pa55w0rd@192.168.50.3/homeassistant
  purge_keep_days: 10

notify:
  - name: phone
    platform: smtp
    sender: matti.home@gmail.com
    recipient: matti.virtanen@koti.fi

light:
  - platform: group
    name: Kitchen Lights
    entities:
      - light.kitchen_ceiling
      - light.bedroom_ceiling

automation:
  - id: '1672531200000'
    alias: Turn on kitchen light at sunset
    trigger:
      - platform: sun
        event: sunset
        offset: "-00:30:00"
    condition: []
    action:
      - device_id: 7f3b2c1d4e5f6a7b8c9d0e1f2a3b4c5d
        domain: light
        entity_id: light.kitchen_ceiling
        type: turn_on
        brightness_pct: 80
  - id: b0d1a2c3-4e5f-6789-abcd-ef0123456789
    alias: Arm alarm when leaving
    trigger:
      platform: state
      entity_id: binary_sensor.garage_door
      to: "on"
    action:
      service: alarm_control_panel.alarm_arm_away
      data:
        code: 4471
      target:
        entity_id: alarm_control_panel.home_alarm

rest_command:
  shelly_reboot:
    url: http://admin:ShellyPass9@192.168.50.21/reboot

sensor:
  - platform: rest
    resource: https://api.openweathermap.org/data/2.5/weather?lat=60.16952&lon=24.93545&appid=%(appid)s
    headers:
      Authorization: Bearer %(ha_token)s
    value_template: "{{ value_json.main.temp }}"

zha:
  zigpy_config:
    ota:
      ikea_provider: true
# coordinator ieee 0x00158d0001a2b3c4
""" % {"appid": OWM_APPID, "ha_token": HA_TOKEN}

HA_CONFIG_EXPECTED = {"60.16952", "24.93545", "112", "https://kotimatti.duckdns.org:8123", "http://192.168.50.10:8123",
                      "192.168.50.2", "mqtt_matti", "hauser:Pg-Pa55w0rd", "192.168.50.3",
                      "matti.home@gmail.com", "matti.virtanen@koti.fi", "4471", "admin:ShellyPass9", "192.168.50.21",
                      OWM_APPID, HA_TOKEN, "0x00158d0001a2b3c4"}

ESPHOME = """esphome:
  name: kitchen-sensor
  friendly_name: Kitchen Sensor

esp32:
  board: esp32dev

api:
  encryption:
    key: "%s"

ota:
  - platform: esphome
    password: "e5f2a9c1b3d4"

wifi:
  ssid: !secret wifi_ssid
  password: !secret wifi_password
  ap:
    ssid: "Kitchen-Sensor Fallback"
    password: "Fallb4ckPass"

binary_sensor:
  - platform: gpio
    pin: GPIO4
    name: Kitchen motion

sensor:
  - platform: dht
    pin: 5
    temperature:
      name: Kitchen temperature
    update_interval: 60s
""" % ESPHOME_KEY
ESPHOME_EXPECTED = {ESPHOME_KEY, "e5f2a9c1b3d4", "Kitchen-Sensor Fallback", "Fallb4ckPass"}

LOG = """2024-12-20 10:15:30.123 INFO (MainThread) [homeassistant.components.mqtt] Connected to MQTT server 192.168.50.2:1883 (0)
2024-12-20 10:15:31.456 WARNING (MainThread) [homeassistant.components.http.ban] Login attempt or request with invalid authentication from 85.76.123.45 (85-76-123-45.elisa-mobile.fi). Requested URL: '/api/websocket'. (Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36)
2024-12-20 10:15:32.789 ERROR (MainThread) [homeassistant.components.zha.core.device] [0x1A2B:1:0x0006]: device 00:15:8d:00:01:a2:b3:c4 did not respond
2024-12-20 10:15:33.000 INFO (SyncWorker_3) [homeassistant.components.unifi] Client aa:bb:cc:dd:ee:01 connected to AP 74:83:c2:11:22:33 at fe80::7683:c2ff:fe11:2233
2024-12-20 10:15:34.000 DEBUG (MainThread) [custom_components.hacs] Version 1.34.0 installed, frontend 20240101.0, core 2024.12.4
2024-12-20 10:15:35.000 ERROR (MainThread) [homeassistant.components.shelly] Error fetching http://192.168.50.21/status: Cannot connect to host 192.168.50.21:80 ssl:default [Connect call failed ('192.168.50.21', 80)]
2024-12-20 10:15:36.000 INFO (MainThread) [homeassistant.setup] Setting up esphome took 0.25 seconds, firmware 2024.11.1
2024-12-20 10:15:37.000 INFO (MainThread) [homeassistant.core] Bus:Handling <Event state_changed[L]: entity_id=sensor.living_room_temperature, old_state=<state sensor.living_room_temperature=21.5; unit_of_measurement=°C @ 2024-12-20T10:15:30.123456+02:00>, context_id=01JFDX8Z3K4M5N6P7Q8R9S0T1V>
Traceback (most recent call last):
  File "/usr/src/homeassistant/homeassistant/components/zha/core/gateway.py", line 245, in async_initialize
    await self.application_controller.startup(auto_form=True)
OSError: [Errno 113] Connect call failed ('192.168.50.30', 6638)
"""
LOG_EXPECTED = {"192.168.50.2", "85.76.123.45", "85-76-123-45", "00:15:8d:00:01:a2:b3:c4", "aa:bb:cc:dd:ee:01",
                "74:83:c2:11:22:33", "fe80::7683:c2ff:fe11:2233", "192.168.50.21", "192.168.50.30"}

CODE = '''import hashlib
import os
import unittest
from dataclasses import dataclass
from typing import Optional

API_URL = "https://api.example.com/v1"
TIMEOUT = 30


@dataclass
class Config:
    username: str
    password: str = ""
    token: Optional[str] = None
    retries: int = 3


def load_config(path: str) -> Config:
    token = os.environ.get("HA_TOKEN")
    password = get_password(path)
    user = User(name="kitchen")
    cfg = Config(username=user.name, password=password, token=token)
    digest = hashlib.sha256(b"abc").hexdigest()
    expected = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"  # sha256 of abc
    assert digest == expected
    session_key = "%s"
    commit = "3f2a9c1e5b7d4f6a8c0e2b4d6f8a0c2e4b6d8f0a"
    light_id = "light.bedroom_ceiling_main_switch_2024"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for i in range(10):
        if i %% 2 == 0 and i >= 4:
            pass
    return cfg


class TestRestore(unittest.TestCase):
    def test_restore_split_invariance_with_200_random_trials(self):
        self.assertEqual(restore_text("x", {}), "x")
        value = 3.14159, 2.71828
        uid = "123e4567-e89b-12d3-a456-426614174000"


if __name__ == "__main__":
    print(f"{TIMEOUT=} {API_URL}")
''' % SESSION_KEY
CODE_EXPECTED = {SESSION_KEY}

CHAT = """Hi! I'm setting up Home Assistant. My router is at 192.168.1.1 and the NAS at 192.168.1.20.
My email is matti.virtanen@outlook.com, call me at +358 50 123 4567 or 040 765 4321 if needed.
Can you help me write an automation for the Kitchen and the living room? It should run at 07:30 on weekdays
(Mon-Fri) and on 24.12.2024. Use light.kitchen_ceiling and switch.coffee_maker.
The Hue bridge MAC is 00:17:88:aa:bb:cc. My GitHub token is %s and my OpenAI key is %s.
Card 4539 1488 0343 6467, IBAN DE89 3704 0044 0532 0130 00. Home is at 60.1699, 24.9384.
HA version 2024.12.4, release v1.2.3.4, order #12345678, it costs 12.50 EUR, 3 of 4 tests pass.
Wi-Fi QR: WIFI:S:Virtanen 5G;T:WPA;P:kissa-koira-2024;;
""" % (GH_TOKEN, OPENAI_KEY)
CHAT_EXPECTED = {"192.168.1.1", "192.168.1.20", "matti.virtanen@outlook.com", "+358 50 123 4567", "040 765 4321",
                 "00:17:88:aa:bb:cc", GH_TOKEN, OPENAI_KEY, "4539 1488 0343 6467", "DE89 3704 0044 0532 0130 00",
                 "60.1699, 24.9384", "Virtanen 5G", "kissa-koira-2024"}

CORPUS = [("ha_config", HA_CONFIG, HA_CONFIG_EXPECTED), ("esphome", ESPHOME, ESPHOME_EXPECTED),
          ("log", LOG, LOG_EXPECTED), ("code", CODE, CODE_EXPECTED), ("chat", CHAT, CHAT_EXPECTED)]


def texts(findings):
    return {f["text"] for f in findings}


class CorpusTests(unittest.TestCase):
    def test_corpus_catches_and_false_positives(self):
        caught = expected_total = false_pos = 0
        report = []
        for name, text, expected in CORPUS:
            found = texts(sanitize.scan_text(text))
            missed = expected - found
            extra = found - expected
            caught += len(expected) - len(missed)
            expected_total += len(expected)
            false_pos += len(extra)
            report.append("%s: %d/%d caught, missed %s, false positives %s"
                          % (name, len(expected) - len(missed), len(expected), sorted(missed), sorted(extra)))
        msg = "\n".join(report)
        self.assertEqual(caught, expected_total, msg)
        self.assertEqual(false_pos, 0, msg)


class PatternTests(unittest.TestCase):
    def hits(self, text, **settings):
        return texts(sanitize.scan_text(text, settings or None))

    def kinds(self, text):
        return {f["text"]: f["kind"] for f in sanitize.scan_text(text)}

    def assertFinds(self, text, *expected):
        found = self.hits(text)
        for e in expected:
            self.assertIn(e, found, "%r not found in %r (got %r)" % (e, text, found))

    def assertClean(self, text):
        self.assertEqual(self.hits(text), set(), "false positive in %r" % text)

    def test_ip_addresses(self):
        self.assertFinds("ping 10.0.0.5 and 8.8.8.8, host 192.168.1.10:8123", "10.0.0.5", "8.8.8.8", "192.168.1.10")
        self.assertFinds("addr 2a00:1450:4001:82b::200e and fe80::1%eth0 ::ffff:10.1.2.3",
                         "2a00:1450:4001:82b::200e", "fe80::1%eth0", "10.1.2.3")
        self.assertEqual(self.kinds("x 10.0.0.5 y")["10.0.0.5"], "ip")
        for clean in ("v1.2.3.4", "version 10.0.0.1", "firmware: 4.3.2.1", "127.0.0.1", "0.0.0.0",
                      "255.255.255.0", "1.2.3.4.5", "Chrome/120.0.0.0", "192.0.2.5 and 198.51.100.7",
                      "std::vector<int> a; x[1::2]; [::2]", "12:34:56", "::1", "dead::beef", "2001:db8::1",
                      "mDNS 224.0.0.251", "python3.9 pkg-1.2.3.4"):
            self.assertClean(clean)

    def test_mac(self):
        self.assertFinds("mac AA:BB:CC:DD:EE:FF; 00-1a-2b-3c-4d-5e; zigbee 00:17:88:01:02:03:04:05; 001a.2b3c.4d5e",
                         "AA:BB:CC:DD:EE:FF", "00-1a-2b-3c-4d-5e", "00:17:88:01:02:03:04:05", "001a.2b3c.4d5e")
        self.assertEqual(self.kinds("00:17:88:01:02:03:04:05")["00:17:88:01:02:03:04:05"], "mac")
        self.assertClean("02:00:00:00:00:01 00:00:00:00:00:00 at 12:34:56")

    def test_email(self):
        self.assertFinds("write to first.last+ha@gmail.com.", "first.last+ha@gmail.com")
        self.assertClean("git@github.com:user/repo.git noreply@anthropic.com user1@example.com @property a@b")

    def test_phone(self):
        self.assertFinds("+358 40 123 4567, +358401234567, 0401234567, 09 1234 5678, (09) 123 4567, "
                         "+49 30 12345678, +44 20 7946 0958, 0046 70 123 45 67, (555) 123-4567",
                         "+358 40 123 4567", "+358401234567", "0401234567", "09 1234 5678", "(09) 123 4567",
                         "+49 30 12345678", "+44 20 7946 0958", "0046 70 123 45 67", "(555) 123-4567")
        self.assertClean("ts 1734700000 date 2024-12-20 01-12-2024 at 07:30 tz +02:00 digits 0123456789 "
                         "00 00 00 00 00 port 8123 build 20240101 pid 12345")

    def test_url_credentials_and_hosts(self):
        self.assertFinds("mqtt://ha:Sup3r$ecret@10.0.0.2:1883 https://abcdefghij.ui.nabu.casa x.duckdns.org",
                         "ha:Sup3r$ecret", "abcdefghij.ui.nabu.casa", "x.duckdns.org")
        self.assertClean("https://github.com/home-assistant/core and http://homeassistant.local:8123")

    def test_tokens_and_keys(self):
        for key in (GH_TOKEN, OPENAI_KEY, ANTHROPIC_KEY, SLACK_TOKEN, AWS_KEY, GOOGLE_KEY, HF_TOKEN, PROXY_KEY):
            found = sanitize.scan_text("key = foo; value " + key + " end")
            self.assertIn(key, texts(found), key[:6])
            self.assertEqual({f["kind"] for f in found if f["text"] == key}, {"api_key"}, key[:6])
        self.assertEqual(self.kinds("Authorization: Bearer " + HA_TOKEN)[HA_TOKEN], "jwt")
        self.assertFinds("curl -H 'Authorization: Bearer abcDEF0123456789ghiJKL'", "abcDEF0123456789ghiJKL")
        self.assertFinds("https://hooks.slack.com/services/T000/B000/" + rand(24),)
        self.assertClean("sk-learn-compatible-estimator and llm_proxy_improvements_ideas_folder_xyz")

    def test_private_key(self):
        found = sanitize.scan_text("here:\n" + PEM + "\nthanks")
        self.assertEqual([f["kind"] for f in found], ["private_key"])
        self.assertClean("-----BEGIN CERTIFICATE-----\n" + "\n".join(rand(64) for _ in range(4)) +
                         "\n-----END CERTIFICATE-----")

    def test_card_iban(self):
        self.assertFinds("cards 4539148803436467 and 5555-5555-5555-4444", "4539148803436467", "5555-5555-5555-4444")
        self.assertFinds("IBAN FI21 1234 5600 0007 85 or FI2112345600000785.", "FI21 1234 5600 0007 85",
                         "FI2112345600000785")
        self.assertClean("ms 1734700000000, 4539148803436468, FI21 1234 5600 0007 86, ns 1734700000000000000")

    def test_gps_and_serial(self):
        self.assertFinds("at 60.1699, 24.9384 or 60°10'11.6\"N 24°56'18.2\"E", "60.1699, 24.9384",
                         "60°10'11.6\"N 24°56'18.2\"E")
        self.assertFinds("Serial Number: SN8X2Q4471; s/n: ABC-12345-X", "SN8X2Q4471", "ABC-12345-X")
        self.assertClean("weights [0.1234, 0.5678] pi 3.14159, 2.71828? no: lat 0.0001, 0.0002")

    def test_entropy(self):
        self.assertFinds("cookie " + SESSION_KEY + " and hex " + OWM_APPID, SESSION_KEY, OWM_APPID)
        self.assertClean("light.bedroom_ceiling_main_switch_2024 test_restore_split_invariance_with_200_trials "
                         "/usr/lib/python3.9/site-packages/homeassistant_frontend/ "
                         "123e4567-e89b-12d3-a456-426614174000 AppleWebKit/537.36 __URL_CREDENTIALS_12__ "
                         "getUserAuthenticationTokenFromCache2")
        self.assertClean("commit 3f2a9c1e5b7d4f6a8c0e2b4d6f8a0c2e4b6d8f0a\ndevice_id: 7f3b2c1d4e5f6a7b8c9d0e1f2a3b4c5d")

    def test_structure_hits(self):
        cases = {
            "export OPENAI_API_KEY=abc123xyz789": "abc123xyz789",
            '{"apiKey": "abc123xyz789", "n": 1}': "abc123xyz789",
            "password = my secret pass  # comment": "my secret pass",
            "GET /x?api_key=abc123def456&page=2": "abc123def456",
            "mysql --password 'Hunter2Pass' db": "Hunter2Pass",
            "  clientSecret: \"XyZ123abc\"": "XyZ123abc",
            "wpa_passphrase=Koti-Wlan-2024": "Koti-Wlan-2024",
            "  psk=\"Koti-Wlan-2024\"": "Koti-Wlan-2024",
            "alarm_code: 1234": "1234",
            "  webhook_id: kitchen_motion_hook_7": "kitchen_motion_hook_7",
            '"serial_number": "QX1234567"': "QX1234567",
            "  username: matti_virtanen": "matti_virtanen",
            "    ssid: \"Virtanen 5G\"": "Virtanen 5G",
            "self.password = 'Tr0ub4dor&3'": "Tr0ub4dor&3",
            "mqtt_pass: abcd1234": "abcd1234",
        }
        for text, value in cases.items():
            if value:
                self.assertFinds(text, value)
        self.assertFinds("vault_token: s3cr3t-value", "s3cr3t-value")
        self.assertIn("s3cr3t-value", self.hits("shh: s3cr3t-value", extra_secret_keys=["shh"]))

    def test_structure_near_misses(self):
        for clean in (
                "password: !secret wifi_password",
                "token: \"{{ states('input_text.token') }}\"",
                '"password": {"type": "string", "description": "the password"}',
                "ssid: Home\nThis is Home Assistant.",
                "username: admin",
                "pin: GPIO4\npin: 5",
                '{"code": 404, "error": "not found"}',
                "country_code: FI\nstatus_code: 2001",
                "max_tokens: 4096\ntoken_type: bearer\nprompt_tokens: 12345",
                "fetch(url, {credentials: 'include'})",
                "password = get_password()\ntoken = self.token\npassword=password",
                "password: str\ntoken: Optional[str] = None",
                "use --token to pass it",
                "password: ''",
                "password: ********",
                "latitude: \"{{ state_attr('zone.home', 'latitude') }}\"",
                "elevation: 25",
                "internal_url: http://homeassistant.local:8123",
                "user: User",
        ):
            self.assertClean(clean)

    def test_curl_user_and_password_without_separator(self):
        self.assertFinds("curl -s -u admin:3CCT_nK#EBJM http://192.168.40.31/settings", "3CCT_nK#EBJM")
        self.assertEqual(self.hits("curl --user 'matti:wIqulpwIKa' https://x.test"), {"matti", "wIqulpwIKa"})
        self.assertFinds("curl --proxy-user=bob:Pr0xyPass1 https://x.test", "Pr0xyPass1")
        self.assertFinds("  # broker: 192.168.40.5, user mosquitto, password Sunflower77\n", "Sunflower77")
        self.assertFinds("The Wi-Fi password is Koti-2024-wlan.", "Koti-2024-wlan")
        self.assertFinds("wifi password wIqulpwIKa", "wIqulpwIKa")
        for clean in ("curl -u $USER:$PASS https://x.test", "curl -u admin:__SECRET_1__ x",
                      "the password is reset daily", "Password manager and password protected areas",
                      "if password is not None: password = self._password",
                      "password = os.environ.get('X')", "change your password hunter",
                      "password_reset_token password-protected", "password hashing uses bcrypt",
                      "a password /etc/shadow entry", "password is {{ states('input_text.pw') }}"):
            self.assertClean(clean)

    def test_network_addresses_are_not_personal(self):
        self.assertClean("trusted_proxies:\n  - 172.30.33.0/24\n  - 192.168.1.0/24\nnet 10.20.0.0")
        self.assertFinds("host 172.30.33.5", "172.30.33.5")

    def test_kinds_off_and_extra_words(self):
        self.assertEqual(self.hits("ip 10.0.0.5", kinds={"ip": False}), set())
        self.assertEqual(self.hits("Sara's room and light.sara_room", extra_words=["sara"]), {"Sara", "sara"})
        self.assertEqual({f["source"] for f in sanitize.scan_text("Sara", {"extra_words": ["sara"]})}, {"word_list"})


class RequestTests(unittest.TestCase):
    def body(self):
        return {
            "model": "claude-sonnet",
            "user": "matti@gmail.com",
            "metadata": {"owner": "matti.virtanen@outlook.com"},
            "messages": [
                {"role": "system", "content": "You help with Home Assistant at 192.168.50.10."},
                {"role": "user", "content": [
                    {"type": "text", "text": "My key is " + OPENAI_KEY},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + rand(400)}}]},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_" + rand(24), "type": "function", "function": {
                        "name": "read", "arguments": json.dumps({"path": "/config/configuration.yaml"})}},
                    {"id": "call_2", "type": "function", "function": {
                        "name": "edit", "arguments": json.dumps({"path": "/config/mqtt.yaml",
                                                                 "content": 'password: "pa\\"ss-123"\n'})}}]},
                {"role": "tool", "tool_call_id": "call_2", "content": "mqtt:\n  broker: 192.168.50.2\n"},
            ],
            "tools": [{"type": "function", "function": {"name": "read", "description":
                       "Reads files. Owner contact: +358 40 123 4567",
                       "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}],
        }

    def test_scan_request_covers_every_part(self):
        r = sanitize.scan_request(self.body())
        found = texts(r["findings"])
        for v in ("matti@gmail.com", "matti.virtanen@outlook.com", "192.168.50.10", OPENAI_KEY, 'pa\\"ss-123',
                  "192.168.50.2", "+358 40 123 4567"):
            self.assertIn(v, found)
        self.assertEqual(r["verdict"], "anonymise")
        self.assertGreater(r["parts"], 8)
        paths = [p for p, _t in r["texts"]]
        self.assertIn("messages[2].tool_calls[1].function.arguments.content", paths)
        self.assertFalse(any("image_url" in p for p in paths))
        self.assertFalse(any(t.startswith("call_") for _p, t in r["texts"]))

    def test_keep_local(self):
        b = self.body()
        b["messages"].append({"role": "user", "content": "my key:\n" + PEM})
        r = sanitize.scan_request(b)
        self.assertEqual(r["verdict"], "keep_local")
        self.assertTrue(any("private key" in x for x in r["reasons"]))
        self.assertEqual(sanitize.scan_request(b, {"keep_local_private_keys": False})["verdict"], "anonymise")

        def with_call(args, result):
            return {"messages": [
                {"role": "user", "content": "check my config"},
                {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "bash", "arguments": json.dumps(args)}}]},
                {"role": "tool", "tool_call_id": "c1", "content": result}]}

        r = sanitize.scan_request(with_call({"command": "cat /config/secrets.yaml"}, "wifi_password: abcd1234\n"))
        self.assertEqual(r["verdict"], "keep_local")
        r = sanitize.scan_request(with_call({"command": "grep -rn mqtt /config"},
                                            "/config/secrets.yaml:3:mqtt_password: abcd1234\n"))
        self.assertEqual(r["verdict"], "keep_local")
        r = sanitize.scan_request(with_call({"filePath": "/config/.storage/auth"},
                                            '{"version": 1, "key": "auth", "data": {"users": []}}'))
        self.assertEqual(r["verdict"], "keep_local")
        r = sanitize.scan_request({"messages": [{"role": "user", "content": "Here is my secrets.yaml:\n"
                                                 "wifi_password: abcd1234\nmqtt_password: xyz98765\n"}]})
        self.assertEqual(r["verdict"], "keep_local")
        r = sanitize.scan_request({"messages": [{"role": "assistant", "tool_calls": [
            {"id": "c9", "type": "function", "function": {"name": "write", "arguments": json.dumps(
                {"path": "secrets.yaml", "content": "x: 1"})}}]}]})
        self.assertEqual(r["verdict"], "keep_local")
        # mentioning secrets.yaml is fine; so are !secret references
        r = sanitize.scan_request({"messages": [{"role": "user", "content":
                                                 "Put the password in secrets.yaml and use it like this:\n"
                                                 "mqtt:\n  password: !secret mqtt_password\n"}]})
        self.assertEqual(r["verdict"], "send")

    def test_tool_argument_keys_never_hide_content(self):
        """Regression: request-level skip keys (file, id, type, image ...) must not hide decoded argument content."""
        v = vault.Vault("/nonexistent-not-used", box=None)
        for args, secret in (({"file": {"path": "/x/.env", "content": "MQTT_PASSWORD=GIEV45gO-V_R"}}, "GIEV45gO-V_R"),
                             ({"id": GH_TOKEN}, GH_TOKEN), ({"type": OPENAI_KEY}, OPENAI_KEY),
                             ({"image": {"url": "https://x.test/?api_key=Zq8vN2kP4m"}}, "Zq8vN2kP4m"),
                             ({"model": "x", "role": "user", "index": SESSION_KEY}, SESSION_KEY)):
            body = {"messages": [{"role": "assistant", "tool_calls": [{"id": "call_q8Zr2LmXv5Tn7Yp1Wk3Jd9", "type":
                    "function", "function": {"name": "write_files", "arguments": json.dumps(args)}}]}]}
            r = sanitize.scan_request(body)
            self.assertIn(secret, texts(r["findings"]), args)
            self.assertTrue(any(secret in t for _p, t in r["texts"]), args)
            out, _ = sanitize.anonymise_request(body, v.session(str(args)), r["findings"])
            self.assertNotIn(secret, json.dumps(out))
            self.assertEqual(sanitize.final_check(out), [])
            self.assertIn(secret, texts(sanitize.final_check(body)))
        # the request's own structural fields: key-shaped values are still caught, random call ids are not
        body = {"id": GH_TOKEN, "messages": [{"role": "tool", "tool_call_id": "call_q8Zr2LmXv5Tn7Yp1Wk3Jd9",
                                              "content": "ok"}]}
        self.assertEqual(texts(sanitize.scan_request(body)["findings"]), {GH_TOKEN})

    def test_secrets_yaml_mentions_are_not_keep_local(self):
        def call(args, result="ok"):
            return [{"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "tool", "arguments": json.dumps(args)}}]},
                {"role": "tool", "tool_call_id": "c1", "content": result}]

        cases = [
            [{"role": "system", "content": "Never read or print secrets.yaml.\nNote: configs live in /config."}],
            [{"role": "assistant", "content": "Put it in secrets.yaml, then:\n```yaml\nmqtt:\n"
                                              "  broker: core-mosquitto\n```"}],
            call({"filePath": "/config/configuration.yaml",
                  "newString": "  password: !secret mqtt_password  # defined in secrets.yaml"}, "Edited."),
            call({"command": "grep -rn mqtt /config --exclude=secrets.yaml"}, "/config/mqtt.yaml:1:mqtt:"),
            call({"command": "ls -la /config && find /config -name secrets.yaml"}, "secrets.yaml\n"),
        ]
        for msgs in cases:
            r = sanitize.scan_request({"messages": msgs})
            self.assertNotEqual(r["verdict"], "keep_local", (msgs, r["reasons"]))
        for args in ({"command": "cd /config && cat secrets.yaml"}, {"path": "/config/secrets.yaml"},
                     {"command": "sudo grep -n mqtt /config/secrets.yaml"},
                     {"file_path": "/config/.storage/auth_provider.homeassistant"}):
            r = sanitize.scan_request({"messages": call(args, "something")})
            self.assertEqual(r["verdict"], "keep_local", args)
        r = sanitize.scan_request({"messages": call({"command": "echo 'x_pw: abc12345' >> /config/secrets.yaml"})})
        self.assertTrue(any("written" in x for x in r["reasons"]), r["reasons"])

    def test_anonymise_final_check_and_restore(self):
        v = vault.Vault("/nonexistent-not-used", box=None)
        s = v.session("conv")
        body = self.body()
        body["messages"].append({"role": "user", "content": HA_CONFIG + "\n" + LOG + "\n" + CHAT})
        original = copy.deepcopy(body)
        scan = sanitize.scan_request(body)
        findings = scan["findings"] + [{"kind": "person", "text": "Sara", "source": "model"}]
        body["messages"].append({"role": "user", "content": "Sara's lamp is light.sara_room; Saraswati is fine"})
        out, report = sanitize.anonymise_request(body, s, findings)
        self.assertEqual(body["messages"][:-1], original["messages"])            # not mutated
        self.assertEqual(report["verdict"], "anonymise")
        self.assertGreater(report["replaced"], 30)
        dumped = json.dumps(out)
        for f in scan["findings"]:
            self.assertNotIn(json.dumps(f["text"])[1:-1], dumped.replace("\\\\", "\\"), f)
        last = out["messages"][-1]["content"]
        self.assertEqual(last, "__PERSON_1__'s lamp is light.person_1_room; Saraswati is fine")
        args = out["messages"][2]["tool_calls"][1]["function"]["arguments"]
        self.assertIn("__SECRET_", json.loads(args)["content"])                    # still valid JSON
        self.assertEqual(out["messages"][2]["tool_calls"][0]["function"]["arguments"],
                         original["messages"][2]["tool_calls"][0]["function"]["arguments"])   # untouched: same text
        self.assertEqual(out["messages"][1]["content"][1], original["messages"][1]["content"][1])  # image as is
        self.assertEqual(sanitize.final_check(out), [])
        self.assertEqual(sanitize.final_check(out, session=s), [])
        # next turn: same placeholders
        out2, _ = sanitize.anonymise_request(body, s, findings)
        self.assertEqual(out2, out)
        # restoring the anonymised text gives back the original
        m = s.mappings()
        self.assertEqual(restore.restore_text(out["messages"][-2]["content"], m), original["messages"][-1]["content"])
        self.assertEqual(restore.restore_text(last, m), body["messages"][-1]["content"])

    def test_final_check_catches_leftovers(self):
        left = sanitize.final_check({"messages": [{"role": "user", "content": "ip 10.1.2.3 and 192.0.2.1"}]})
        self.assertEqual(texts(left), {"10.1.2.3"})


def big_request(target=200_000):
    """A realistic agent request: system prompt, tools, many turns of tool calls with YAML, logs and code."""
    msgs = [{"role": "system", "content": "You are a coding agent. " * 200}]
    tools = [{"type": "function", "function": {"name": n, "description": "Tool %s. " % n * 20,
                                               "parameters": {"type": "object", "properties": {
                                                   "path": {"type": "string", "description": "file path"}}}}}
             for n in ("read", "write", "edit", "bash", "grep", "glob")]
    i = 0
    samples = [HA_CONFIG, ESPHOME, LOG, CODE, CHAT]
    while len(json.dumps(msgs)) < target:
        sample = samples[i % len(samples)]
        msgs.append({"role": "assistant", "content": "Let me look at file %d." % i, "tool_calls": [
            {"id": "call_%d" % i, "type": "function", "function": {"name": "read", "arguments": json.dumps(
                {"path": "/config/packages/file_%d.yaml" % i})}}]})
        msgs.append({"role": "tool", "tool_call_id": "call_%d" % i, "content": sample})
        msgs.append({"role": "user", "content": "Thanks, now change step %d." % i})
        i += 1
    return {"model": "claude-sonnet", "messages": msgs, "tools": tools, "stream": True}


class SpeedTests(unittest.TestCase):
    def test_200kb_request(self):
        body = big_request()
        size = len(json.dumps(body))
        t0 = time.perf_counter()
        r = sanitize.scan_request(body)
        t_scan = time.perf_counter() - t0
        s = vault.Vault("/nonexistent-not-used", box=None).session("big")
        t0 = time.perf_counter()
        out, _rep = sanitize.anonymise_request(body, s, r["findings"])
        t_anon = time.perf_counter() - t0
        t0 = time.perf_counter()
        left = sanitize.final_check(out)
        t_final = time.perf_counter() - t0
        sys.stderr.write("\n[speed] %d KB request: scan_request %.0f ms, anonymise_request %.0f ms, "
                         "final_check %.0f ms\n" % (size // 1000, t_scan * 1000, t_anon * 1000, t_final * 1000))
        self.assertEqual(left, [])
        self.assertLess(t_scan, 1.0)          # target is well under 0.2 s; generous bound against slow CI


if __name__ == "__main__":
    unittest.main()
