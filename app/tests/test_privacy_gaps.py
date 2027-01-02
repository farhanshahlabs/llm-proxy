"""Leaks found by the privacy review of 4.0.0 (2026-12): secrets the detector let through although every other test
passed. Fake values only. Each case: (what, request, strings that must not be left in the outgoing request)."""
import base64
import json
import os
import sys
import tempfile
import time
import unicodedata
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloudroute  # noqa: E402
from privacykit import gatekeeper  # noqa: E402
from privacykit import restore  # noqa: E402
from privacykit import sanitize  # noqa: E402
from privacykit import vault  # noqa: E402


def u(t):
    return {"messages": [{"role": "user", "content": t}]}


def call(a):
    return {"messages": [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "write", "arguments": json.dumps(a, ensure_ascii=False)}}]}]}


P="Zk7wolfram"
C=[
("toolarg password key",call({"password":P}),[P]),
("toolarg nested password",call({"config":{"mqtt":{"password":P}}}),[P]),
("toolarg numeric pin",call({"alarm_code":4471}),["4471"]),
("toolarg numeric gps",call({"latitude":60.1712345,"longitude":24.9412345}),["60.1712345","24.9412345"]),
("toolarg email as key",call({"users":{"maija.meik@posti.fi":1}}),["maija.meik@posti.fi"]),
("toolarg ip as key",call({"hosts":{"192.168.50.23":"nas"}}),["192.168.50.23"]),
("tool default password",{"messages":[],"tools":[{"type":"function","function":{"name":"x","parameters":{"properties":{"password":{"type":"string","default":P}}}}}]},[P]),
("escaped json",u('curl -d "{\\"password\\": \\"%s\\"}" http://x.test'%P),[P]),
("double escaped json",u('{\\\\\\"token\\\\\\": \\\\\\"%s\\\\\\"}'%P),[P]),
("xml element",u("<config><password>%s</password></config>"%P),[P]),
("xml attribute",u('<user name="bob" password="%s"/>'%P),[P]),
("markdown table",u("| field | value |\n|---|---|\n| password | %s |"%P),[P]),
("yaml block scalar",u("mqtt:\n  password: |\n    %s\n  port: 1883"%P),[P]),
("yaml folded",u("password: >-\n  %s"%P),[P]),
("yaml list",u("passwords:\n  - %s\n  - Other9wolf"%P),[P,"Other9wolf"]),
("inline list",u('api_tokens: ["%s", "Other9wolf"]'%P),[P,"Other9wolf"]),
("env starts with !",u("DB_PASSWORD=!%s"%P),[P]),
("env starts with *",u("DB_PASSWORD=*%s"%P),[P]),
("env starts with #",u("DB_PASSWORD=#%s"%P),[P]),
("password with paren",u("password: Zk7(wolfram"),["Zk7(wolfram"]),
("password with %d",u("password: Zk7%dwolfram"),["Zk7%dwolfram"]),
("password with {}",u('password: "Zk7{}wolfram"'),["Zk7{}wolfram"]),
("bracket inside a line",u("wifi: password: tammi(kuu)9, ask"),["tammi",")9"]),
("dotted password",u("password: Summer.House"),["Summer.House"]),
("numbered key",u("password1: %s\nwifi_password_2: Other9wolf"%P),[P,"Other9wolf"]),
("pw key",u("mqtt_pw: %s"%P),[P]),
("credential key",u("credentials: %s"%P),[P]),
("finnish key",u("salasana: %s"%P),[P]),
("german key",u("Passwort: %s"%P),[P]),
("swedish key",u("lösenord: %s"%P),[P]),
("spanish key",u("contraseña: %s"%P),[P]),
("french key",u("mot de passe : %s"%P),[P]),
("spaced key",u("Wi-Fi password: %s"%P),[P]),
("redis url no user",u("redis://:%s@cache:6379/0"%P),[P]),
("url creds slash",u("postgres://bob:Zk7/wolfram@db/x"),["Zk7/wolfram"]),
("token-only url",u("git clone https://%s@git.corp.fi/x.git"%"a8Kd93mfpQ2z"),["a8Kd93mfpQ2z"]),
("hex near id",u('{"id": 5, "value": "3fa94bc01de27788aa61b0cc94de1f27"}'),["3fa94bc01de27788aa61b0cc94de1f27"]),
("uuid api key",u("X-Api-Key: 7d3f1c2a-9b4e-4f6a-8c1d-2e5b7a9c0d1f"),["7d3f1c2a-9b4e-4f6a-8c1d-2e5b7a9c0d1f"]),
("npm token",u("npm_"+"aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"),["npm_aB3dE5"]),
("base64 of known pw",u("password: %s\nencoded %s"%(P,base64.b64encode(P.encode()).decode())),[P,base64.b64encode(P.encode()).decode()]),
("urlencoded known pw",u("password: Zk7@wolf/ram\nGET /login?x=%s"%urllib.parse.quote("Zk7@wolf/ram",safe="")),["Zk7%40wolf%2Fram"]),
("k8s secret b64",u("kind: Secret\ndata:\n  password: %s"%base64.b64encode(b"Zk7wolf").decode()),[base64.b64encode(b"Zk7wolf").decode()]),
("text data uri",u("data:text/plain;base64,"+base64.b64encode(("password: "+P).encode()).decode()),[base64.b64encode(("password: "+P).encode()).decode()]),
("zero-width email",u("mail maija\u200b.meik@posti.fi"),["posti.fi"]),
("fullwidth at",u("mail maija.meik＠posti.fi"),["maija.meik"]),
("nbsp phone",u("call +358\u00a040\u00a01234\u00a0567"),["1234"]),
("nbsp key",u("password:\u00a0%s"%P),[P]),
("smart quotes",u("password: “%s”"%P),[P]),
("crlf env",u("A=1\r\nPASSWORD=%s\r\nB=2"%P),[P]),
("quoted key py dict",u("{'password': '%s'}"%P),[P]),
("indented env",u("    PASSWORD=%s"%P),[P]),
("docker -e",u("docker run -e MYSQL_ROOT_PASSWORD=%s mysql"%P),[P]),
("sshpass",u("sshpass -p %s ssh bob@host"%P),[P]),
("mysql -p",u("mysql -uroot -p%s db"%P),[P]),
("alpha only mid",u("run with password=correcthorsebattery now"),["correcthorsebattery"]),
("cookie header",u("Cookie: session=%s; theme=dark"%P),[P]),
("set-cookie",u("Set-Cookie: sid=%s; Path=/"%P),[P]),
("netrc",u("machine git.corp.fi login bob password %s"%P),[P]),
("ip after host-",u("ping host-192.168.50.23"),["192.168.50.23"]),
("ip after fw",u("fw 192.168.50.23 is down"),["192.168.50.23"]),
("name field",{"messages":[{"role":"user","name":"maija.meik@posti.fi","content":"hi"}]},["maija.meik@posti.fi"]),
]
NF="Mäkinen"
W=[("word plain",u("terve Mäkinen"),["Mäkinen"]),
("word NFD",u(unicodedata.normalize("NFD","terve Mäkinen")),[unicodedata.normalize("NFD","Mäkinen")]),
("word possessive s",u("Rosewoods iPhone"),["Rosewoods"]),
("word inflected fi",u("Mäkisen Mäkinenin koti"),["Mäkinenin"]),
("word camel",u("sensor.RosewoodRouter and rosewoodwifi"),["RosewoodRouter","rosewoodwifi"])]
OK=["connect(user=name, password=get_pw(x), port=1)","The password is required and must be at least 12 characters.","def login(password: str, token: Optional[str] = None): return check(password)","password: !secret mqtt_password","password = os.environ['DB_PASSWORD']","token = get_token(user.id)","if (token == null) return;","max_tokens: 4096\ntokens: 512","<input type=\"password\" name=\"password\">","password: ${DB_PASSWORD}","const { password, token } = req.body;","Release 4.2.1.0 fixed the pin code: see docs","commit 3fa94bc01de27788aa61b0cc94de1f27aabbccdd","<password>your password here</password>","| password | string | yes |","tokenizer: fast\npassword_reset: true\npasswords: []","error_code: 40412\nstatus code: 2004","id: 7d3f1c2a-9b4e-4f6a-8c1d-2e5b7a9c0d1f","self.password = password","token: process.env.TOKEN","credentials: include","type Creds = { password: string; token: string }"]


def run(body, settings=None):
    """The code half of cloudroute.check(): (outgoing body, session), or (None, session) when it stays local."""
    scan = sanitize.scan_request(body, settings)
    s = vault.Vault(tempfile.gettempdir(), None).session("t")
    if scan["verdict"] == "keep_local":
        return None, s
    new, _ = sanitize.anonymise_request(body, s, scan["findings"], settings)
    if sanitize.final_check(new, settings, s) or sanitize.leftovers(new, scan["findings"]):
        return None, s
    return new, s


def flat(obj):
    if isinstance(obj, dict):
        return "\n".join(str(k) + "\n" + flat(v) for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join(flat(v) for v in obj)
    return "" if obj is None else str(obj)


class GapTests(unittest.TestCase):
    def check(self, cases, settings=None):
        for what, body, needles in cases:
            with self.subTest(what):
                new, session = run(body, settings)
                self.assertIsNotNone(new, "kept local: usable, but this case should be anonymised")
                out = flat(new)
                for n in needles:
                    self.assertNotIn(n, out)
                    self.assertNotIn(json.dumps(n)[1:-1], out)
                text = body["messages"][0].get("content") if body["messages"] else None
                if isinstance(text, str):         # the reply gets every real value back, character for character
                    self.assertEqual(restore.restore_text(new["messages"][0]["content"], session.mappings()), text)

    def test_nothing_gets_through(self):
        self.check(C)

    def test_always_hide_words(self):
        self.check(W, {"extra_words": ["M\u00e4kinen", "Rosewood"]})

    def test_harmless_text_is_untouched(self):
        for text in OK:
            with self.subTest(text):
                self.assertEqual(run(u(text))[0], u(text))

    def test_unchecked_attachments_stay_local(self):
        for part in ({"type": "file", "file": {"filename": "a.docx", "file_data": "data:application/x;base64,UEsDBA"}},
                     {"type": "input_audio", "input_audio": {"data": "UklGRg", "format": "wav"}},
                     {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAAA"}}):
            self.assertEqual(sanitize.scan_request({"messages": [{"role": "user", "content": [part]}]})["verdict"],
                             "keep_local")

    def test_screenshot_inside_a_text_is_hidden(self):
        payload = "iVBORw0KGgo" + "Ab3/" * 1000
        new, _ = run({"messages": [{"role": "tool", "tool_call_id": "x", "content": "data:image/png;base64," + payload}]})
        self.assertNotIn(payload, flat(new))

    def test_parts_and_forms_of_a_name(self):
        body = u("Mikko Virtanen wrote. Virtanen agreed. Virtanens house, light.mikko_room. Will you go?")
        s = vault.Vault(tempfile.gettempdir(), None).session("n")
        new, _ = sanitize.anonymise_request(body, s, [{"kind": "person", "text": "Mikko Virtanen", "source": "model"}])
        out = flat(new)
        self.assertNotIn("irtanen", out)
        self.assertNotIn("mikko", out.lower())
        self.assertIn("Will you go?", out)

    def test_leftovers(self):
        f = [{"kind": "secret", "text": "Zk7wolfram"}]
        self.assertTrue(sanitize.leftovers(u("xZk7wolframx"), f))
        self.assertFalse(sanitize.leftovers(u("x"), f))

    def test_non_latin_text_reaches_the_model(self):
        for t in ("\u0627\u0633\u0645\u064a \u062e\u0627\u0644\u062f", "\u041c\u0435\u043d\u044f \u0437\u043e\u0432\u0443\u0442 \u0418\u0432\u0430\u043d"):
            self.assertEqual(len(sanitize.scan_request(u(t))["texts"]), 1)

    def test_model_items(self):
        item = lambda t: {"verdict": "anonymise", "items": [{"text": t, "type": "person"}]}  # noqa: E731
        self.assertEqual(gatekeeper.check_items(item("matti_1980"), "by matti_1980")[1][0]["text"], "matti_1980")
        self.assertEqual(gatekeeper.check_items(item("person_1"), "light.person_1")[1], [])
        self.assertEqual(gatekeeper.check_items(item("__PERSON_1__ Virtanen"), "__PERSON_1__ Virtanen")[1][0]["text"],
                         "Virtanen")
        nfd = unicodedata.normalize("NFD", "M\u00e4kinen")
        self.assertEqual(gatekeeper.check_items(item("M\u00e4kinen"), "hi " + nfd)[1][0]["text"], nfd)

    def test_speed_on_large_and_hostile_text(self):
        for name, text in (("quotes", '\\\\"' * 40000), ("open tags", "<a" * 60000), ("pipes", "| password " * 15000),
                           ("spaces", "password:" + " " * 100000), ("keys", "password: |\n" * 12000),
                           ("commas", "password," * 15000), ("brackets", "token: [" * 15000), ("a", "a" * 150000),
                           ("mysql", "mysql " * 25000), ("urls", "http://a:" * 15000), ("xml", "<password>" * 12000),
                           ("tabs", "password:\\n  \\t" * 9000), ("element", "<password>" + " " * 100000),
                           ("pair", "- name: A" + " " * 100000), ("pair value", "name: A\nvalue: b" + " " * 100000),
                           ("round", "password=" + "(a" * 50000), ("round pairs", "x password=" + "(a)" * 33000 + "("),
                           ("list", "tokens: [" + "a, " * 1300 + "]"), ("table", ("a|password|c\n" + "1|2|3\n" * 5) * 2000)):
            with self.subTest(name):
                t0 = time.perf_counter()
                sanitize.scan_text(text)
                self.assertLess(time.perf_counter() - t0, 4)


class CommandTests(unittest.TestCase):
    def test_long_commands_are_split_fast(self):
        t0 = time.perf_counter()
        self.assertFalse(sanitize._command_touches("echo a" + " " * 100000 + "b"))
        self.assertTrue(sanitize._command_touches("cd /config && cat secrets.yaml | head"))
        self.assertLess(time.perf_counter() - t0, 4)


class SettingsTests(unittest.TestCase):
    def test_wrong_settings_are_refused(self):
        for body in ({"privacy": {"extra_word": ["x"]}}, {"privacy": {"extra_words": "Virtanen"}},
                     {"privacy": {"kinds": {"emails": True}}}, {"privacy": {"kinds": {"email": "no"}}},
                     {"privacy": {"entropy_min_length": 500}}, {"privacy": {"structure": "off"}}, {"privacy": []},
                     {"gatekeeper": {"modle": "fast"}}, {"gatekeeper": {"timeout": 0}},
                     {"gatekeeper": {"model_required": "no"}}):
            self.assertTrue(cloudroute.settings_error(body), body)

    def test_good_settings_pass(self):
        self.assertIsNone(cloudroute.settings_error({
            "gatekeeper": {"model": "fast", "timeout": 60, "images": False},
            "privacy": {"kinds": {"email": True}, "extra_words": ["Virtanen"], "extra_secret_keys": ["pairing_code"],
                        "allow_words": ["hub"], "structure": True, "entropy_min_length": 20}}))


if __name__ == "__main__":
    unittest.main()
