"""Names of machines and tools in any script or with emoji: normal answers, and no two machines taken for one."""
import json
import os
import subprocess
import sys
import unittest
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cloud_e2e import CloudCase  # noqa: E402
from test_proxy import ProxyCase, Q4, Q8, free_port  # noqa: E402

MAC, STUDIO, OFFICE = "Mac \U0001F34E", "\u5de5\u4f5c\u5ba4", "B\u00fcro \U0001F468\u200D\U0001F4BB\r\nx"


class TestMachineNames(ProxyCase):
    machines = {"m5": {"models": [Q8, Q4], "loaded": Q8}, "m1": {"models": [Q4], "loaded": Q4}}

    def add(self, name, machine="m1", status=200):
        st, d, _ = self.req("POST", "/api/machines", {"name": name, "url": f"http://127.0.0.1:{self.ports[machine]}"})
        self.assertEqual(st, status, d)
        return d.get("id")

    def test_normal_answers(self):
        for name in (MAC, STUDIO, OFFICE):
            bid = self.add(name)
            for m in self.state()["machines"]:
                self.req("POST", "/api/machines/enable", {"id": m["id"], "enabled": m["id"] == bid})
            st, text, _, h = self.chat(Q4)
            self.assertEqual((st, text), (200, f"m1:{Q4}"), name)
            if name != OFFICE:
                self.assertEqual(unquote(h["X-LocalLLM-Machine"]), name)
            st, raw, h = self.req("POST", "/v1/chat/completions", {"model": Q4, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(st, 200)
            self.assertIn(b"[DONE]", raw)
            self.assertNotIn(b'"error"', raw)
        self.assertEqual(self.req("GET", "/metrics")[0], 200)
        self.assertEqual(self.req("GET", "/api/stats?group=machine")[0], 200)

    def test_names_that_differ_only_in_such_letters(self):
        names = ("Studio", "Studio \U0001F3AC", "Studio \u5bb6", "\u5de5\u4f5c\u5ba4", "\u5ba2\u5385", "\U0001F34E")
        ids = [self.add(n) for n in names]
        self.assertEqual(ids, ["studio", "studio-2", "studio-3", "machine", "machine-2", "machine-3"])
        self.assertEqual([m["name"] for m in self.state()["machines"] if m["id"] in ids], list(names))
        for again in ("Studio", "studio ", "STUDIO \U0001F3AC", "\u5ba2\u5385", "m5"):
            self.add(again, status=400)
        self.req("DELETE", "/api/machines", {"id": "studio-2"})                    # and one can go without the others
        self.assertEqual([m["name"] for m in self.state()["machines"] if m["id"].startswith("studio")], ["Studio", "Studio \u5bb6"])


class TestConfigFile(ProxyCase):
    def test_names_in_the_file_and_no_doubles_after_a_restart(self):
        path = self.env["LLM_PROXY_CONFIG"]
        cfg = json.load(open(path))
        cfg["backends"] += [{"name": n, "url": f"http://127.0.0.1:{free_port()}"} for n in ("Studio", "Studio \U0001F3AC", "\u5de5\u4f5c\u5ba4")]
        json.dump(cfg, open(path, "w"))
        for _ in range(3):
            self.proxy.terminate()
            self.proxy.wait(10)
            self.proxy = subprocess.Popen(self.proxy.args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.wait_for(lambda: self.ok_get("/health"))
            self.assertEqual([(m["id"], m["name"]) for m in self.state()["machines"]],
                             [("m5", "m5"), ("m1", "m1"), ("studio", "Studio"), ("studio-2", "Studio \U0001F3AC"), ("machine", "\u5de5\u4f5c\u5ba4")])


class TestToolNames(CloudCase):
    def test_a_chinese_tool_name_in_a_request_that_stays_here(self):
        tool = {"type": "function", "function": {"name": "\u67e5\u8be2\u5929\u6c14", "description": "x", "parameters": {"type": "object", "properties": {}}}}
        for stream in (False, True):
            st, data, h = self.req("POST", "/v1/chat/completions", {"model": "gpt-6-luna", "stream": stream, "tools": [tool], "tool_choice": {"type": "function", "function": {"name": "\u67e5\u8be2\u5929\u6c14"}}, "messages": [
                {"role": "user", "content": "-----BEGIN PRIV" "ATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----"}]}, headers={"Authorization": "Bearer " + self.key})
            self.assertEqual(st, 200, data)
            self.assertIn("kept local", h["X-LocalLLM-Note"])
            self.assertEqual(self.sent(), [])
            if stream:
                self.assertIn(b"[DONE]", data)
        self.assertEqual(self.chat(Q8)[0], 200)


del CloudCase, ProxyCase


if __name__ == "__main__":
    unittest.main()
