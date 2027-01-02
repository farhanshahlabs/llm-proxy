#!/usr/bin/env python3
"""Does an update keep everything? Installs an older version in Docker, sets it up, updates it to this one, and compares.

  python3 tools/update_test.py <folder of the older version> [--port 18333]

Everything has a name of its own (llmproxy-update-test) and is removed at the end: an LLMProxy that runs on this computer is not touched."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

NAME = "llmproxy-update-test"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY, VAULT = "update-test-admin-key", "update-test-vault-key-0123456789"

ap = argparse.ArgumentParser()
ap.add_argument("old")
ap.add_argument("--port", type=int, default=18333)
A = ap.parse_args()


def call(path, body=None, key=KEY):
    r = urllib.request.Request(f"http://127.0.0.1:{A.port}{path}", json.dumps(body).encode() if body is not None else None,
                               {"Content-Type": "application/json", "X-Admin-Key": key})
    try:
        with urllib.request.urlopen(r, timeout=20) as f:
            return json.load(f)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{path}: {e.code} {e.read()[:300]}")


def compose(folder, tag, *args, quiet=False):
    over = os.path.join(TMP, tag + ".yml")
    with open(over, "w") as f:
        f.write(f"services:\n  llm-proxy:\n    image: {NAME}:{tag}\n    container_name: {NAME}\n    restart: \"no\"\n")
    subprocess.run(["docker", "compose", "-p", NAME, "-f", "docker-compose.yml", "-f", over, *args], cwd=folder, check=not quiet,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL if quiet else None)


def start(folder, tag):
    with open(os.path.join(folder, ".env"), "w") as f:
        f.write(f"PROXY_ADMIN_KEY={KEY}\nPROXY_VAULT_KEY={VAULT}\nPROXY_DATA_VOLUME={NAME}\nPROXY_PORT={A.port}\nPROXY_BIND=127.0.0.1\n")
    compose(folder, tag, "up", "-d", "--build")
    for _ in range(90):
        try:
            return call("/api/state")
        except OSError:
            time.sleep(1)
    subprocess.run(["docker", "logs", "--tail", "40", NAME])
    raise SystemExit(f"{tag}: it did not start")


def kept():
    """What somebody set up, as the admin sees it."""
    s = call("/api/state")
    drop = ("last_seen", "requests", "ip")
    keys = [{k: v for k, v in x.items() if k not in drop} for x in s["keys"]["approved"]]
    accounts = call("/api/cloud/accounts")
    accounts = accounts.get("accounts", accounts) if isinstance(accounts, dict) else accounts
    return {"machines": [{k: m.get(k) for k in ("id", "name", "url", "enabled", "concurrency", "has_key")} for m in s["machines"]],
            "categories": {n: c["models"] for n, c in s["categories"].items()}, "tags": s.get("tags"), "keys": keys,
            "accounts": [{k: a.get(k) for k in ("id", "provider", "label", "enabled")} for a in accounts],
            "budgets": [{k: b.get(k) for k in ("scope", "unit", "period", "limit")} for b in call("/api/cloud/budgets")["limits"]],
            "requests": call("/api/stats?range=all")["kpis"]["requests"]}


TMP = tempfile.mkdtemp(prefix=NAME)
old, new = os.path.join(TMP, "old"), os.path.join(TMP, "new")
try:
    skip = shutil.ignore_patterns(".git", ".env", "__pycache__", "dist")
    shutil.copytree(A.old, old, ignore=skip)
    shutil.copytree(HERE, new, ignore=skip)
    before = start(old, "old")["version"]
    call("/api/machines", {"name": "Studio", "url": "http://127.0.0.1:9101"})
    call("/api/machines/settings", {"id": "studio", "concurrency": 3, "api_key": "made-up-machine-key"})
    call("/api/categories", {"name": "best", "models": ["org/a", "org/b"], "priority": "normal"})
    call("/api/tags", {"tag": "alice", "priority": "high", "max_per_hour": 50})
    call("/api/keys/create", {"name": "alice", "weight": 2, "cloud": True})
    call("/api/cloud/accounts", {"provider": "openai", "label": "made up", "api_key": "sk-made-up-key-000000000001"})
    call("/api/cloud/budgets", {"scope": "all", "unit": "usd", "period": "month", "limit": 12.5})
    try:                                     # one request for the history: nothing can answer it
        call("/v1/chat/completions", {"model": "best", "messages": [{"role": "user", "content": "hi"}]})
    except SystemExit:
        pass
    time.sleep(1)
    a = kept()
    if not (a["machines"] and a["keys"] and a["accounts"] and a["budgets"] and a["requests"]):
        raise SystemExit(f"the older version was not set up: {a}")
    compose(old, "old", "stop")
    compose(old, "old", "rm", "-f")
    after = start(new, "new")["version"]
    b = kept()
    wrong = [k for k in a if a[k] != b[k]]
    for k in wrong:
        print(f"{k}: {a[k]}\n   -> {b[k]}")
    if wrong:
        raise SystemExit(f"{before} -> {after}: not kept: {', '.join(wrong)}")
    print(f"{before} -> {after}: kept {', '.join(a)}")
finally:
    if os.path.isdir(new):
        compose(new, "new", "down", "-v", "--remove-orphans", quiet=True)
        compose(old, "old", "down", "-v", "--remove-orphans", quiet=True)
    subprocess.run(["docker", "image", "rm", "-f", NAME + ":old", NAME + ":new"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(TMP, ignore_errors=True)
sys.exit(0)
