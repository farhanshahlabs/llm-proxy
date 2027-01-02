"""Alerts for LocalLLMProxy: macOS notifications and/or a webhook (ntfy, Slack, Discord or any URL).

Settings live in state.json under "alerts" (edited on the dashboard):
  {"macos": true, "webhook": "https://ntfy.sh/my-topic", "webhook_kind": "ntfy|slack|discord|json",
   "queue_backlog": 5, "error_rate_pct": 30, "repeat_minutes": 30}
Standard library only. Sending never blocks or breaks routing.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

# LLM_PROXY_MACOS_ALERTS=0: never on this Mac's screen, whatever the settings say. For tests and trials: what they make up isn't news for its owner.
MACOS = sys.platform == "darwin" and os.environ.get("LLM_PROXY_MACOS_ALERTS", "1").strip().lower() not in ("0", "false", "no", "off")
DEFAULTS = {"macos": MACOS, "webhook": "", "webhook_kind": "ntfy", "queue_backlog": 5,
            "queue_wait_minutes": 5, "error_rate_pct": 30, "repeat_minutes": 30, "machine_offline": True}


class Alerts:
    def __init__(self, get_settings, log_event):
        self.get_settings = get_settings    # () -> dict (merged with DEFAULTS)
        self.log_event = log_event
        self._last = {}
        self._lock = threading.Lock()
        self.sent = []                      # recent alerts for the dashboard

    def settings(self):
        return dict(DEFAULTS, **(self.get_settings() or {}))

    def notify(self, key, title, text, force=False):
        """Send once per `repeat_minutes` per key (force: always, e.g. the dashboard's Test button)."""
        cfg = self.settings()
        now = time.time()
        with self._lock:
            if not force and now - self._last.get(key, 0) < cfg["repeat_minutes"] * 60:
                return False
            self._last[key] = now
            self.sent = ([{"ts": int(now), "title": title, "text": text}] + self.sent)[:30]
        threading.Thread(target=self._send, args=(cfg, title, text), daemon=True).start()
        return True

    def clear(self, key):
        with self._lock:
            self._last.pop(key, None)

    def _send(self, cfg, title, text):
        errors = []
        if cfg.get("macos") and MACOS:
            script = f'display notification {json.dumps(text)} with title {json.dumps(title)}'
            try:
                subprocess.run(["osascript", "-e", script], timeout=10, capture_output=True)
            except (OSError, subprocess.SubprocessError) as e:
                errors.append(f"macOS: {e}")
        url = (cfg.get("webhook") or "").strip()
        if url:
            kind = cfg.get("webhook_kind") or "ntfy"
            if kind == "ntfy":
                data, headers = text.encode(), {"Title": title.encode("ascii", "replace").decode(), "Tags": "robot"}
            elif kind == "slack":
                data, headers = json.dumps({"text": f"*{title}*\n{text}"}).encode(), {"Content-Type": "application/json"}
            elif kind == "discord":
                data, headers = json.dumps({"content": f"**{title}**\n{text}"}).encode(), {"Content-Type": "application/json"}
            else:
                data, headers = json.dumps({"title": title, "text": text}).encode(), {"Content-Type": "application/json"}
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                urllib.request.urlopen(req, timeout=10).read()
            except Exception as e:  # noqa: BLE001
                errors.append(f"webhook: {e}")
        if errors:
            self.log_event("alert", f"could not send alert '{title}': {'; '.join(errors)}"[:400])
