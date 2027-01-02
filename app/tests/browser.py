"""A real browser for the tests of the pages: Chrome or Chromium without a window, with a profile of its own that is thrown away. Standard
library only. Without such a browser the tests skip. LLMPROXY_TEST_BROWSER names another one ("none": don't use any)."""
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request


def find():
    named = os.environ.get("LLMPROXY_TEST_BROWSER")
    if named:
        return None if named == "none" else named
    for path in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        if os.path.exists(path):
            return path
    return next(filter(None, map(shutil.which, ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"))), None)


class Socket:
    """As much of a WebSocket as Chrome's debugging port needs."""

    def __init__(self, url):
        host, port, path = re.match(r"ws://([^:/]+):(\d+)(/.*)", url).groups()
        self.s = socket.create_connection((host, int(port)), timeout=60)
        self.s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        self.f = self.s.makefile("rb")
        while self.f.readline().strip():
            pass

    def send(self, text):
        data, mask = text.encode(), os.urandom(4)
        n = len(data)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else b"\xfe" + n.to_bytes(2, "big") if n < 65536 else b"\xff" + n.to_bytes(8, "big"))
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def receive(self):
        out = b""
        while True:
            a, b = self.f.read(2)
            n = b & 127
            if n > 125:
                n = int.from_bytes(self.f.read(2 if n == 126 else 8), "big")
            part = self.f.read(n)
            if a & 15 < 3:
                out += part
                if a & 128:
                    return out.decode()


class Page:
    """One window. What a person does goes through the mouse and the keyboard (press, type_text, key), because that moves the focus as it
    does for them; element.click() in js() doesn't."""

    def __init__(self, url):
        self.ws, self.n, self.errors, self.answers, self.asked, self.requests = Socket(url), 0, [], [], [], []
        self.call("Runtime.enable")
        self.call("Page.enable")

    def call(self, method, **params):
        self.n += 1
        mine = self.n
        self.ws.send(json.dumps({"id": mine, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.receive())
            event = m.get("method")
            if event == "Runtime.exceptionThrown":
                d = m["params"]["exceptionDetails"]
                self.errors.append((d.get("exception") or {}).get("description") or d.get("text"))
            elif event == "Network.requestWillBeSent":
                self.requests.append(m["params"]["request"]["method"] + " " + re.sub(r"^https?://[^/]+", "", m["params"]["request"]["url"]))
            elif event == "Page.javascriptDialogOpening" and m["params"]["type"] != "beforeunload":        # confirm, prompt, alert: yes, with what `answers` says
                self.asked.append(m["params"]["message"])
                text = self.answers.pop(0) if self.answers and m["params"]["type"] == "prompt" else m["params"].get("defaultPrompt") or ""
                self.n += 1
                self.ws.send(json.dumps({"id": self.n, "method": "Page.handleJavaScriptDialog", "params": {"accept": True, "promptText": str(text)}}))
            elif event == "Page.javascriptDialogOpening":
                self.asked.append("leave?")
                self.n += 1
                self.ws.send(json.dumps({"id": self.n, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
            if m.get("id") == mine:
                if "error" in m:
                    raise RuntimeError(m["error"])
                return m["result"]

    def js(self, code):
        r = self.call("Runtime.evaluate", expression=f"(async () => {{ {code} }})()", awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def wait(self, condition, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(f"return !!({condition})"):
                return
            time.sleep(0.1)
        raise AssertionError("the page never came to: " + condition)

    def look(self, width, height, dark=False):
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=width < 600)
        self.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": "dark" if dark else "light"}])

    def shot(self, path):
        with open(path, "wb") as f:
            f.write(base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]))

    def go(self, url, ready):
        self.call("Page.navigate", url="about:blank")
        self.wait("location.href === 'about:blank' && document.readyState === 'complete'")       # a second address too soon gets no answer
        self.call("Page.navigate", url=url)
        self.wait(f"location.href !== 'about:blank' && document.readyState === 'complete' && ({ready})")

    # ---- mouse and keyboard
    def reveal(self, element):
        """If it is on another tab of the dashboard, press that tab first, as a person has to."""
        if self.js(f"const e = {element}, t = e && e.closest('[data-tab][hidden]'), a = t && document.querySelector(`#parts a[href=\"#${{t.dataset.tab}}\"]`); if (a) a.click(); return !!a;"):
            self.wait(f"!({element}).closest('[data-tab][hidden]')", 3)

    def point(self, element):
        """The middle of an element (a js expression), scrolled into view and standing still."""
        code = f"const e = {element}; if (!e) return null; "
        self.reveal(element)
        end = time.time() + 2                    # a person sees what they press
        while self.js(code + "e.scrollIntoView({ block: 'center', behavior: 'instant' }); return true") is None:
            if time.time() > end:
                raise AssertionError("not on the page: " + element)
            time.sleep(0.05)
        return self.js(f"const at = () => {{ const e = {element}; if (!e) return [0, 0]; const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }}, wait = () => new Promise(f => setTimeout(f, 40)); "
                       "let a = at(), same = 0; for (let i = 0; i < 40 && same < 2; i++) { await wait(); const b = at(); if (b[1] < 0 || b[1] > innerHeight) " + f"{{ const e = {element}; if (e) e.scrollIntoView({{ block: 'center', behavior: 'instant' }}); }} " +
                       "same = b[0] === a[0] && b[1] === a[1] ? same + 1 : 0; a = b; } return a;")

    def mouse(self, kind, x, y, count=1):
        self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", buttons=1 if kind == "mousePressed" else 0, clickCount=count)

    def press(self, element):
        at = self.point(element)
        self.mouse("mouseMoved", *at)
        self.mouse("mousePressed", *at)
        self.mouse("mouseReleased", *at)

    def type_text(self, element, text):
        """Press into a field, take away what is there, and write."""
        self.press(element)
        self.js(f"const e = {element}; if (e.select) e.select();")
        self.key("Backspace", 8)
        if str(text):
            self.call("Input.insertText", text=str(text))

    def key(self, key, code):
        for kind in ("keyDown", "keyUp"):
            self.call("Input.dispatchKeyEvent", type=kind, key=key, code=key, windowsVirtualKeyCode=code)

    def choose(self, element, value):
        """Choose in a list. The open list is drawn by the system, so the choice itself is made as the page sees it: focus, value, input, change."""
        self.reveal(element)
        self.js(f"const e = {element}; e.scrollIntoView({{ block: 'center', behavior: 'instant' }}); e.focus(); e.value = {json.dumps(value)}; if (e.value !== {json.dumps(value)}) throw new Error('no such choice: ' + {json.dumps(value)}); "
                "for (const n of ['input', 'change']) e.dispatchEvent(new Event(n, { bubbles: true }));")


class Browser(Page):
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="llmproxy-browser-")
        self.log = open(os.path.join(self.dir, "log"), "w+")
        self.p = subprocess.Popen([find(), "--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + os.path.join(self.dir, "profile"), "--no-first-run",
                                   "--no-default-browser-check", "--disable-background-networking", "--disable-gpu", "--hide-scrollbars", "about:blank"]
                                  + (["--no-sandbox"] if hasattr(os, "geteuid") and os.geteuid() == 0 else []), stdout=subprocess.DEVNULL, stderr=self.log)
        try:
            end, found = time.time() + 40, None
            while not found and time.time() < end and self.p.poll() is None:
                time.sleep(0.1)
                with open(self.log.name) as f:
                    found = re.search(r"ws://([\d.:]+)/", f.read())
            if not found:
                raise RuntimeError("the browser didn't start")
            self.address = found.group(1)
            super().__init__(next(t for t in self.targets() if t["type"] == "page")["webSocketDebuggerUrl"])
        except BaseException:
            self.close()
            raise

    def targets(self):
        with urllib.request.urlopen(f"http://{self.address}/json", timeout=20) as r:
            return json.load(r)

    def window(self):
        """One more window of the same browser: signed in where this one is."""
        tid = self.call("Target.createTarget", url="about:blank", newWindow=True)["targetId"]
        return Page(next(t for t in self.targets() if t["id"] == tid)["webSocketDebuggerUrl"])

    def close(self):
        self.p.terminate()
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.log.close()
        shutil.rmtree(self.dir, ignore_errors=True)
