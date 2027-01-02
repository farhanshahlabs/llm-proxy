"""Backup and restore of everything that was set up: machines, categories, API keys, limits, cloud accounts with their keys, budgets,
privacy settings, sharing. One file, for a new computer or for the day after a mistake.

The file: one readable line (what it is, who made it and when, the salt), then the rest, encrypted with the vault key. The
line is part of what is authenticated, so nobody can change it unnoticed. The vault key is NOT in the file: without it nobody
can open the file, and with both everybody can, so they belong in different places. The page says so.

Inside, the keys of machines and accounts are in plain text, and only there: they are opened with the key of this installation
when a backup is made, and sealed again with the key of the other one when it is restored. So the new installation may have a
vault key of its own; then the old one is typed in once, for this file.

Not in it: the admin key, the vault key, .env and config.json (they belong to the computer); the statistics (history.py has a
file of its own for them); what was hidden from cloud models and the 7-day records, because they are promised to disappear.

Restore has two halves, like the import. check() opens the file and says what is in it and what is here; nothing is changed.
apply() replaces the settings as a whole, after a backup of the ones before, and puts those back if anything fails.
"""
import base64
import json
import os
import re
import secrets
import threading
import time
import zlib

from privacykit import secretbox

NAME, FORMAT = "llmproxy-backup", 1
MAX_BYTES = 30 * 1024 ** 2
KEEP_CHECKED = 900          # seconds: a file that was opened and not restored is forgotten
KEEP_COPIES = 2
COPY_RE = re.compile(r"^before-restore-[\d\-]+\.llmproxy$")
LISTS = {"default_chain", "disabled_models", "_seeded_disabled", "_seeded_categories", "compare"}      # all others are objects


class Refused(ValueError):
    """The backup can't be made or restored. The text says why, for the owner."""


def _version(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


class Backup:
    """state: the proxy's State. accounts, budgets: of the cloud part, or None. One restore at a time."""

    def __init__(self, data_dir, state, accounts, budgets, box, version, vault_key=None):
        self.data_dir, self.state, self.accounts, self.budgets, self.box, self.version = data_dir, state, accounts, budgets, box, version
        self.vault_key = vault_key
        self.lock = threading.Lock()
        self.checked = None                 # {"id", "until", "content"}: only in the memory

    def problem(self):
        """Why there can't be a backup, or None."""
        if self.box is None:
            return "A backup is encrypted with the vault key, and there is none: " + (secretbox.why_unavailable(self.vault_key) or "the cloud part didn't start") + "."
        if self.accounts is None or self.budgets is None:
            return "The part with the cloud accounts and budgets didn't start, so a backup would not be complete."
        return None

    def _ready(self):
        why = self.problem()
        if why:
            raise Refused(why)

    # ---------------------------------------------------------------- make
    def _collect(self):
        """Everything, with readable keys, and what could not be read."""
        notes = []
        with self.state.lock:
            settings = json.loads(json.dumps(self.state.data))
        for b in settings["backends"].values():
            if b.pop("api_key_sealed", None) and not b.get("api_key"):
                notes.append(f"The key of the machine {b.get('name')} can't be read here, so it isn't in the backup.")
        broker = (settings.get("share") or {}).get("mqtt") or {}
        if broker.get("password"):
            try:
                broker["password"] = self.box.open_text(broker["password"], b"mqtt")
            except ValueError:
                broker["password"] = ""
                notes.append("The password of the MQTT broker can't be read here, so it isn't in the backup.")
        accounts, unread = self.accounts.with_keys()
        notes += [f"The key of the cloud account {x} can't be read here, so it isn't in the backup." for x in unread]
        return {"settings": settings, "accounts": accounts, "limits": self.budgets.limits(), "notes": notes}

    def make(self, now=None):
        """(name of the file, its bytes)"""
        self._ready()
        now = now or time.time()
        return time.strftime("llmproxy-backup-%Y-%m-%d.llmproxy", time.localtime(now)), self._sealed(self._collect(), now)

    def _sealed(self, content, now):
        head = json.dumps({"format": NAME, "format_version": FORMAT, "made_by": f"LocalLLMProxy {self.version}", "made_at": int(now),
                           "salt": base64.b64encode(self.box.salt).decode(), "key_id": self.box.key_id,
                           "note": "Encrypted with the vault key (PROXY_VAULT_KEY), which is not in this file."}).encode()
        return head + b"\n" + self.box.seal(zlib.compress(json.dumps(content, ensure_ascii=False).encode("utf-8", "surrogatepass"), 6), head)

    # ---------------------------------------------------------------- look
    def _open(self, data, vault_key):
        head, line, sealed = data[:4096].partition(b"\n")[0], b"\n" in data[:4096], None
        try:
            h = json.loads(head) if line else None
        except (ValueError, RecursionError):
            h = None
        if not isinstance(h, dict) or h.get("format") != NAME or not isinstance(h.get("format_version"), int):
            raise Refused("This is not a backup of this proxy. (Statistics and logs, a file ending in .jsonl.gz, go to Import.)")
        if h["format_version"] > FORMAT or _version(h.get("made_by")) > _version(self.version):
            raise Refused(f"The backup was made by a newer version ({str(h.get('made_by'))[:60]}). Update this proxy first, then restore it.")
        sealed = data[len(head) + 1:]
        try:
            box = secretbox.Box(None, vault_key or self.vault_key, salt=base64.b64decode(str(h.get("salt")), validate=True))
        except (ValueError, RuntimeError) as e:
            raise Refused(f"The backup can't be opened: {e}.") from None
        if box.key_id != h.get("key_id"):
            raise Refused("That is not the vault key this backup was made with." if vault_key else
                          "The backup was made with another vault key than the one of this proxy. Enter the vault key it was made with.")
        try:
            content = json.loads(zlib.decompress(box.open(sealed, head)).decode("utf-8", "surrogatepass"))
        except (ValueError, zlib.error):
            raise Refused("The file is cut off or was changed. Copy or download it again.") from None
        return h, self._sound(content)

    def _sound(self, c):
        """Nobody without the vault key can have written it, so this is about versions and accidents, not about attacks."""
        settings, accounts, limits = c.get("settings"), c.get("accounts"), c.get("limits")
        if not isinstance(settings, dict) or not isinstance(accounts, dict) or not isinstance(limits, list):
            raise Refused("The backup is not complete.")
        settings = {k: v for k, v in settings.items() if k in self.state.data}
        for k, v in settings.items():
            if not isinstance(v, list if k in LISTS else dict):
                raise Refused(f"The backup holds something for '{k}' that this version can't read.")
        if not isinstance(settings.get("backends"), dict) or not all(isinstance(b, dict) for b in settings["backends"].values()):
            raise Refused("The backup is not complete.")
        return dict(c, settings=settings)

    @staticmethod
    def _summary(c):
        s = c["settings"]
        cloud, share = s.get("cloud") or {}, s.get("share") or {}
        return {"machines": sorted(str(b.get("name") or i) for i, b in s["backends"].items()), "categories": len(s.get("categories") or {}),
                "api_keys": sorted(str(k.get("name")) for k in (s.get("approved") or {}).values() if isinstance(k, dict)),
                "accounts": [str(a.get("label")) for a in c["accounts"].get("accounts") or []], "budgets": len(c["limits"]),
                "cloud_on": bool(cloud.get("enabled")), "trial_on": bool((cloud.get("trial") or {}).get("on")), "sharing_on": bool(share.get("enabled"))}

    def check(self, data, vault_key=None):
        """Opens the file: {"id", "made_by", "made_at", "in_file": {...}, "here": {...}, "notes": [...]}. Nothing is changed."""
        self._ready()
        if len(data) > MAX_BYTES:
            raise Refused("The file is too large for a backup of this proxy.")
        with self.lock:
            self.checked = None
            head, content = self._open(data, (vault_key or "").strip() or None)
            self.checked = {"id": secrets.token_hex(8), "until": time.time() + KEEP_CHECKED, "content": content}
            return {"id": self.checked["id"], "made_by": str(head.get("made_by"))[:60], "made_at": head.get("made_at") if isinstance(head.get("made_at"), int) else None,
                    "in_file": self._summary(content), "here": self._summary(self._collect()), "notes": [str(n)[:300] for n in content.get("notes") or []]}

    # ---------------------------------------------------------------- restore
    def _put(self, content):
        settings = json.loads(json.dumps(content["settings"]))
        broker = (settings.get("share") or {}).get("mqtt") or {}
        if broker.get("password"):
            broker["password"] = self.box.seal_text(broker["password"], b"mqtt")
        self.accounts.replace(content["accounts"])         # the two that may refuse come first
        self.budgets.set_limits(content["limits"])
        self.state.update(lambda d: d.update(settings))

    def apply(self, wanted):
        """Replaces the settings with those of the checked file: {"copy": name of the backup of the ones before}."""
        self._ready()
        with self.lock:
            k, self.checked = self.checked, None
            if not k or k["id"] != wanted or k["until"] < time.time():
                raise Refused("Choose the file again: it was opened too long ago, or another one was opened since.")
            copy = self._copy(self._collect())
            with self.state.lock:                          # as it stands, also keys that can't be read right now
                settings = json.loads(json.dumps(self.state.data))
            accounts, limits = self.accounts.raw(), self.budgets.limits()
            try:
                self._put(k["content"])
            except Exception as e:
                self.accounts.replace(accounts, sealed=True)
                self.budgets.set_limits(limits)
                self.state.update(lambda d: d.update(settings))
                raise Refused(f"The backup couldn't be restored ({e}). The settings are as they were before.") from e
            return {"copy": copy}

    def _copy(self, content):
        name = time.strftime("before-restore-%Y%m%d-%H%M%S.llmproxy")
        n = 1
        while os.path.exists(os.path.join(self.data_dir, name)):
            n += 1
            name = re.sub(r"(?:-\d)?\.llmproxy$", f"-{n}.llmproxy", name)
        path = os.path.join(self.data_dir, name)
        with os.fdopen(os.open(path + ".part", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(self._sealed(content, time.time()))
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".part", path)
        copies = sorted((x for x in os.listdir(self.data_dir) if COPY_RE.match(x)), key=lambda x: os.path.getmtime(os.path.join(self.data_dir, x)))
        for x in copies[:-KEEP_COPIES]:
            os.remove(os.path.join(self.data_dir, x))
        return name
