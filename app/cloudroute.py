"""Cloud models behind the privacy gatekeeper: the request flow and the admin API (LocalLLMProxy 4.0).

A request for a cloud model (a name from the price list, e.g. "claude-sonnet-5-5") or a cloud category goes here
instead of to the machines. In order:

1. Is the cloud on at all? It stays off - in code, not just by default - unless ALL of these hold: an admin key is
   set, PROXY_VAULT_KEY is set and the `cryptography` package is installed (keys and the vault are encrypted), the
   cloud is switched on in Settings, and the privacy modules load. `problems()` lists what is missing.
2. Who is asking: only an approved API key with "cloud allowed" ticked (names and IP addresses can be faked).
3. Privacy (sanitize.py, then the local gatekeeper model, gatekeeper.py; images via images.py): every part of the
   request is checked; secrets and personal data are replaced by placeholders that are the same for the whole
   conversation (vault.py); one more scan of the outgoing request; anything doubtful -> the request is answered by a
   LOCAL model instead ("kept local"), never sent.
4. Budget (budget.py): the most the request could cost is reserved first; refused when a limit would be passed.
5. Account (accounts.py): the best account that offers the same model; on rate limits, empty balance, bad keys or
   provider trouble the next one (only before anything reached the client).
6. Send (cloud.py / claude_code.py) with fresh headers: nothing that identifies the client goes out.
7. Reply: placeholders turned back into the real values (restore.py, also inside streamed tool-call arguments),
   cost settled, the anonymised request kept 7 days for the admin to inspect (cloud_log).
"""
import hashlib
import json
import re
import sqlite3
import threading
import time
import zlib

import accounts as accounts_mod
import budget as budget_mod
import anthropic_api
import cloud
import secretbox

try:  # the privacy modules; without them the cloud stays off
    import restore
    import sanitize
    import vault as vault_mod
    _PRIVACY_ERROR = None
except Exception as e:  # noqa: BLE001
    restore = sanitize = vault_mod = None
    _PRIVACY_ERROR = f"privacy modules failed to load: {e!r}"
try:
    import gatekeeper as gatekeeper_mod
except Exception:  # noqa: BLE001
    gatekeeper_mod = None
try:
    import images as images_mod
except Exception:  # noqa: BLE001
    images_mod = None
try:
    import claude_code
except Exception:  # noqa: BLE001
    claude_code = None

VERDICT_RANK = {"send": 0, "anonymise": 1, "keep_local": 2}
LOG_DAYS = 7
DEFAULT_SETTINGS = {
    "enabled": False,
    "categories": {},              # name -> {"models": [canonical, ...], "description": ""}
    "models": {},                  # canonical -> {"enabled": bool, "price": {...} override}
    "keep_local_category": "best", # what answers a request that must not leave
    "gatekeeper": {
        "model": "fast",           # local model/category that reviews text code can't judge ("" = code only)
        "fallback": "best",
        "model_required": True,    # True: no gatekeeper answer -> keep local (fail closed)
        "timeout": 90,
        "images": True,            # images: read by a local vision model first (else they never leave)
        "vision_model": "best",
    },
    "privacy": {},                 # sanitize settings: kinds on/off, extra_words, extra_secret_keys
    "claude_code": {"enabled": False},
}
PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "deepseek": "DeepSeek", "openrouter": "OpenRouter",
                  "claude_code": "Claude Code subscription (chat only, personal use)"}


def _merge(defaults, saved):
    out = json.loads(json.dumps(defaults))
    for k, v in (saved or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _has_files(body):
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in ("file", "input_file") for p in c):
            return True
    return False


def _has_images(body):
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in c):
            return True
    return False


class CloudLog:
    """The anonymised requests as sent (compressed), kept LOG_DAYS days, for the admin only."""

    def __init__(self, db_path):
        self.path = db_path
        self.lock = threading.Lock()
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                c.execute("""CREATE TABLE IF NOT EXISTS cloud_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             ts INTEGER, client TEXT, model TEXT, provider TEXT, account TEXT, verdict TEXT,
                             counts TEXT, cost_usd REAL, request BLOB)""")
                c.execute("CREATE INDEX IF NOT EXISTS idx_cloud_log_ts ON cloud_log(ts)")
                c.commit()
            finally:
                c.close()

    def add(self, **row):
        blob = zlib.compress(json.dumps(row.pop("request"), ensure_ascii=False).encode(), 6)
        with self.lock:
            c = sqlite3.connect(self.path, timeout=10)
            try:
                c.execute("INSERT INTO cloud_log (ts, client, model, provider, account, verdict, counts, cost_usd, request)"
                          " VALUES (?,?,?,?,?,?,?,?,?)",
                          (int(time.time()), row.get("client"), row.get("model"), row.get("provider"), row.get("account"),
                           row.get("verdict"), json.dumps(row.get("counts") or {}), row.get("cost_usd"), blob))
                c.execute("DELETE FROM cloud_log WHERE ts < ?", (int(time.time()) - LOG_DAYS * 86400,))
                c.commit()
            finally:
                c.close()

    def list(self, limit=50, with_request=False, entry_id=None):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            if entry_id:
                rows = c.execute("SELECT * FROM cloud_log WHERE id = ?", (int(entry_id),)).fetchall()
            else:
                rows = c.execute("SELECT * FROM cloud_log ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        finally:
            c.close()
        out = []
        for r in rows:
            e = {k: r[k] for k in ("id", "ts", "client", "model", "provider", "account", "verdict", "cost_usd")}
            e["counts"] = json.loads(r["counts"] or "{}")
            if with_request:
                e["request"] = json.loads(zlib.decompress(r["request"]).decode())
            out.append(e)
        return out


class Kept(Exception):
    """The request must not leave: answer it locally (reason goes into X-LocalLLM-Note)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class CloudGateway:
    def __init__(self, data_dir, db_path, state, admin_key_set, ask_local, ask_vision, notify=None, log_event=None):
        """state: the proxy's State (settings under "cloud"); ask_local(model, messages, max_tokens, timeout) and
        ask_vision(...) send a request to a LOCAL model through the proxy's own scheduler."""
        self.data_dir, self.db_path, self.state = data_dir, db_path, state
        self.admin_key_set = admin_key_set
        self.ask_local, self.ask_vision = ask_local, ask_vision
        self.notify = notify or (lambda key, title, text: None)
        self.log_event = log_event or (lambda kind, text: None)
        self.catalog_base = budget_mod.load_models()
        self.box = None
        self.box_problem = secretbox.why_unavailable()
        if not self.box_problem:
            try:
                self.box = secretbox.Box(data_dir)
            except Exception as e:  # noqa: BLE001
                self.box_problem = f"could not open the vault: {e}"
        self.budgets = budget_mod.Budgets(db_path, data_dir, alert=self._alert)
        self.accounts = None
        self.vault = None
        if self.box is not None:
            self.accounts = accounts_mod.Accounts(data_dir, self.box, budget_left=self._budget_left,
                                                  spend_of=self._spend_of, alert=self._alert)
            if vault_mod is not None:
                self.vault = vault_mod.Vault(data_dir, self.box, ttl_days=7)
        self.log = CloudLog(db_path)
        self._gk = None
        self._gk_key = None

    # ------------------------------------------------------------------ settings and readiness
    def settings(self):
        return _merge(DEFAULT_SETTINGS, self.state.view("cloud") or {})

    def save_settings(self, fn):
        def upd(d):
            cur = _merge(DEFAULT_SETTINGS, d.get("cloud") or {})
            fn(cur)
            d["cloud"] = cur
        self.state.update(upd)

    def catalog(self):
        """The price list with the admin's overrides (prices, disabled models, extra models)."""
        cat = json.loads(json.dumps(self.catalog_base))
        for name, ov in (self.settings().get("models") or {}).items():
            entry = cat["models"].setdefault(name, {"providers": ov.get("providers") or {}, "price": None})
            if ov.get("price"):
                entry["price"] = dict(entry.get("price") or {}, **ov["price"])
            if ov.get("providers"):
                entry["providers"] = dict(entry.get("providers") or {}, **ov["providers"])
            if "enabled" in ov:
                entry["enabled"] = bool(ov["enabled"])
        if self.settings().get("claude_code", {}).get("enabled"):
            for name, entry in cat["models"].items():
                if name.startswith("claude-") and entry.get("providers", {}).get("anthropic"):
                    entry["providers"].setdefault("claude_code", entry["providers"]["anthropic"])
        return cat

    def problems(self):
        """Why cloud requests can't be served right now ([] = ready)."""
        p = []
        if not self.admin_key_set:
            p.append("no admin key is set (LLM_PROXY_ADMIN_KEY): cloud features need one")
        if self.box_problem:
            p.append(self.box_problem)
        if _PRIVACY_ERROR:
            p.append(_PRIVACY_ERROR)
        s = self.settings()
        if not s.get("enabled"):
            p.append("cloud models are switched off (Settings, Cloud)")
        gk = s.get("gatekeeper") or {}
        if gk.get("model") and gatekeeper_mod is None:
            p.append("the gatekeeper module failed to load")
        if self.accounts is not None and not any(a.get("enabled") for a in self.accounts.list()):
            p.append("no cloud account is set up yet")
        return p

    def ready(self):
        return not self.problems()

    # ------------------------------------------------------------------ names
    def targets(self, requested):
        """[canonical model names] if `requested` names a cloud model or cloud category, else None."""
        name = (requested or "").strip()
        if not name:
            return None
        s = self.settings()
        cat = (s.get("categories") or {}).get(name.lower())
        if cat:
            return [m for m in cat.get("models") or [] if m]
        models = self.catalog()["models"]
        if name in models:
            return [name]
        low = {k.lower(): k for k in models}
        if name.lower() in low:
            return [low[name.lower()]]
        return None

    def models_list(self):
        """Entries for /v1/models (only when the cloud is ready)."""
        if not self.ready():
            return []
        cat = self.catalog()["models"]
        out = []
        for name, e in sorted(cat.items()):
            if e.get("enabled") is False:
                continue
            item = {"id": name, "object": "model", "owned_by": "cloud"}
            if e.get("context"):
                item.update(context_length=e["context"], max_context_length=e["context"], max_model_len=e["context"])
            if "vision" in e:
                item["vision"] = bool(e["vision"])
            out.append(item)
        for name, c in sorted((self.settings().get("categories") or {}).items()):
            out.append({"id": name, "object": "model", "owned_by": "cloud-category",
                        "description": c.get("description") or ""})
        return out

    # ------------------------------------------------------------------ callbacks for accounts / budgets
    def _alert(self, key, title, text):
        self.log_event("cloud", f"{title}: {text}")
        self.notify("cloud:" + key, title, text)

    def _budget_left(self, model, view=None):
        return self.budgets.can_spend(model)

    def _spend_of(self, account_id):
        try:
            return self.budgets.spend("month", account=account_id)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ privacy
    def _gatekeeper(self):
        s = self.settings()
        gk = s.get("gatekeeper") or {}
        if not gk.get("model") or gatekeeper_mod is None:
            return None
        key = json.dumps([gk, s.get("privacy")], sort_keys=True)
        if self._gk is None or self._gk_key != key:
            models = [m for m in (gk.get("model"), gk.get("fallback")) if m]
            timeout = float(gk.get("timeout") or 90)

            def ask(messages, max_tokens, timeout_s=None):
                last = None
                for m in models:  # the gatekeeper model, then its fallback
                    try:
                        return self.ask_local(m, messages, max_tokens, timeout_s or timeout)
                    except Exception as e:  # noqa: BLE001
                        last = e
                raise last or RuntimeError("no gatekeeper model")
            self._gk = gatekeeper_mod.Gatekeeper(ask, {"model": gk.get("model"), "call_timeout": timeout,
                                                       "deadline": timeout * 2,
                                                       "allow_words": (s.get("privacy") or {}).get("allow_words") or []})
            self._gk_key = key
        return self._gk

    def _images(self, body, s, session):
        """Each image: read by a local vision model; nothing sensitive -> the original (metadata stripped) goes;
        else only the anonymised description. Without image checks, images never leave."""
        gk = s.get("gatekeeper") or {}
        if not _has_images(body):
            return body
        if not gk.get("images") or images_mod is None:
            raise Kept("the request has images and image checks are off")
        vision_model = gk.get("vision_model") or "best"
        msgs = []
        for m in body.get("messages") or []:
            c = m.get("content") if isinstance(m, dict) else None
            if not isinstance(c, list):
                msgs.append(m)
                continue
            parts = []
            for p in c:
                if not (isinstance(p, dict) and p.get("type") in ("image_url", "input_image")):
                    parts.append(p)
                    continue
                url = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) else p.get("image_url")
                if not isinstance(url, str) or not url.startswith("data:"):
                    raise Kept("an image given as a web link can't be checked")
                try:
                    desc = images_mod.describe_image(
                        lambda messages, max_tokens, timeout: self.ask_vision(vision_model, messages, max_tokens, timeout),
                        url, float(gk.get("timeout") or 90))
                    gk_obj = self._gatekeeper()
                    decision, text = images_mod.image_verdict(desc, sanitize, gk_obj, settings=s.get("privacy") or None,
                                                              session=session, model_check=gk_obj is not None)
                except Kept:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise Kept(f"an image could not be checked ({e})")
                if decision == "send_original":
                    try:
                        clean = images_mod.strip_image_metadata(url)
                        parts.append({"type": "image_url", "image_url": {"url": clean}})
                    except ValueError:  # a format whose metadata can't be stripped (GIF, HEIC...): text only
                        parts.append({"type": "text", "text": "[Image, described by a local model: " + text + "]"})
                elif decision == "send_description":
                    parts.append({"type": "text", "text": "[Image, described by a local model: " + text + "]"})
                else:
                    raise Kept("an image shows something that must stay private")
            msgs.append(dict(m, content=parts))
        return dict(body, messages=msgs)

    def check(self, body, conv_id):
        """The privacy pipeline. Returns (body to send, report); raises Kept when it must stay local."""
        s = self.settings()
        psettings = s.get("privacy") or {}
        # Claude's signed thinking blocks (carried back by clients in "thinking_blocks") must go back byte for byte:
        # they were produced from already-anonymised text, and any edit makes the provider refuse the request.
        held = {}
        msgs = []
        for i, m in enumerate(body.get("messages") or []):
            if isinstance(m, dict) and "thinking_blocks" in m:
                held[i] = m["thinking_blocks"]
                m = {k: v for k, v in m.items() if k != "thinking_blocks"}
            msgs.append(m)
        if held:
            body = dict(body, messages=msgs)
        session = self.vault.session(conv_id)
        body = self._images(body, s, session)
        scan = sanitize.scan_request(body, psettings)
        findings = list(scan["findings"])
        verdict = scan["verdict"]
        if verdict == "keep_local":
            raise Kept("; ".join(scan.get("reasons") or ["sensitive content"]))
        gk = self._gatekeeper()
        if gk is not None and scan.get("texts"):
            r = gk.review(scan["texts"])
            if r.get("errors") and (s.get("gatekeeper") or {}).get("model_required", True):
                raise Kept("the gatekeeper model didn't answer (" + str(r["errors"][0])[:120] + ")")
            findings += r.get("findings") or []
            if VERDICT_RANK.get(r.get("verdict"), 2) > VERDICT_RANK[verdict]:
                verdict = r.get("verdict")
            if verdict == "keep_local":
                raise Kept("the gatekeeper model judged it too sensitive")
        new_body, report = sanitize.anonymise_request(body, session, findings, psettings)
        left = sanitize.final_check(new_body, psettings, session)
        if left:
            raise Kept("the final check still found " + ", ".join(sorted({f["kind"] for f in left})))
        if held:
            new_body = dict(new_body, messages=[dict(m, thinking_blocks=held[i]) if i in held else m
                                                for i, m in enumerate(new_body.get("messages") or [])])
        report["verdict"] = "anonymised" if report.get("replaced") else "sent"
        return new_body, report, session

    def preview(self, body, use_model=True):
        """What would be sent (admin Preview): never sends anything."""
        conv = "preview-" + hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
        s = self.settings()
        try:
            scan = sanitize.scan_request(body, s.get("privacy") or {})
            if use_model:
                new_body, report, _ = self.check(body, conv)
            else:
                session = vault_mod.Vault(self.data_dir, None).session(conv)  # memory only
                new_body, report = sanitize.anonymise_request(body, session, scan["findings"], s.get("privacy") or {})
                if scan["verdict"] == "keep_local":
                    raise Kept("; ".join(scan.get("reasons") or []))
            verdict = {"anonymise": "anonymised", "send": "sent"}.get(report["verdict"], report["verdict"])
            return {"verdict": verdict, "counts": report.get("counts"), "findings": scan["findings"],
                    "body": new_body}
        except Kept as k:
            return {"verdict": "kept_local", "reason": k.reason, "findings": scan.get("findings", [])}

    # ------------------------------------------------------------------ the request
    def handle(self, h, body, requested, targets, caller, conv_id, est_tokens, rec):
        """Serve a cloud request on handler `h`. Returns None when answered, or (category, reason) when it must
        be answered locally instead. caller: {"tag", "cloud_allowed", "approved_key"}."""
        problems = self.problems()
        if problems:
            rec["status"] = "client_error"
            h._error(503, "Cloud models are not available on this proxy" + (": " + problems[0] if h._is_admin() else
                                                                             ". Ask the proxy's admin.") + ".",
                     code="cloud_unavailable", etype="server_error")
            return None
        if not (caller.get("approved_key") and caller.get("cloud_allowed")):
            rec["status"] = "client_error"
            h._error(403, "This API key may not use cloud models. The proxy's admin can allow it (Clients, cloud "
                          "allowed).", code="cloud_not_allowed", etype="permission_error")
            return None
        s = self.settings()
        try:
            out_body, report, session = self.check(body, conv_id)
        except Kept as k:
            rec["verdict"] = "kept_local"
            self.log_event("cloud", f"kept local ({caller.get('tag')}): {k.reason}")
            return s.get("keep_local_category") or "best", f"kept local ({k.reason})"
        rec["verdict"] = report["verdict"]
        rec["findings"] = json.dumps(report.get("counts") or {})
        stream = bool(body.get("stream"))
        catalog = self.catalog()
        last_error = None
        for model in targets:
            entry = catalog["models"].get(model)
            if not entry or entry.get("enabled") is False:
                last_error = f"{model} is not offered"
                continue
            max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 0
            # No max_tokens from the client: hold what the provider may really write (Claude gets a larger default
            # from anthropic_api; others 8192 as in budget.py).
            reserve_tokens = max_tokens or (anthropic_api.default_max_tokens(stream) if model.startswith("claude")
                                            else 8192)
            rid, refusal = self.budgets.reserve(model, budget_mod.max_price_for(catalog, model), est_tokens,
                                                reserve_tokens)
            if refusal:
                rec["status"], rec["error"] = "client_error", refusal.get("message")
                h._error(429, refusal.get("message") or "Budget reached.", code=refusal.get("code") or "budget_exceeded",
                         etype="rate_limit_error",
                         headers={"Retry-After": str(max(60, int((refusal.get("resets_at_ts") or time.time()) - time.time())))})
                return None
            settled = False
            try:
                for acc_id in self.accounts.choose(model, catalog, conv_id=conv_id):
                    acc = self.accounts.get(acc_id) or {}
                    provider = acc.get("provider")
                    pid = (entry.get("providers") or {}).get(provider)
                    if not pid:
                        continue
                    if provider == "claude_code" and (body.get("tools") or _has_images(out_body)
                                                      or _has_files(out_body)):
                        continue  # chat only: tools, images and files need an API account
                    try:
                        key = self.accounts.key_of(acc_id)
                        send = dict(out_body, model=pid)
                        if provider == "claude_code":
                            if claude_code is None:
                                raise cloud.CloudError("server", None, "claude_code module missing")
                            resp = claude_code.run(send, key, model=pid, model_name=model)
                        else:
                            resp = cloud.call(provider, key, pid, send, stream, base_url=acc.get("base_url"),
                                              model_name=model)
                    except cloud.CloudError as e:
                        self.accounts.mark(acc_id, e.kind, e.retry_after, str(e))
                        last_error = f"{acc.get('label') or provider}: {e}"
                        if e.kind == "bad_request":
                            self.budgets.release(rid)
                            settled = True
                            rec["status"], rec["error"] = "client_error", str(e)[:300]
                            h._error(400, f"The cloud provider refused the request: {e}", code="cloud_bad_request")
                            return None
                        continue
                    self.accounts.mark(acc_id, "ok", conv_id=conv_id)
                    rec.update(provider=provider, account=acc.get("label") or acc_id, model=model,
                               backend="cloud:" + provider)
                    usage = self._relay(h, resp, stream, session, model, provider, report, rec)
                    cost = self.budgets.settle(rid, acc_id, provider, usage or {}, model=model,
                                               price=budget_mod.price_for(catalog, model, provider))
                    settled = True
                    rec["cost_usd"] = cost
                    try:
                        self.log.add(client=caller.get("tag"), model=model, provider=provider,
                                     account=acc.get("label") or acc_id, verdict=report["verdict"],
                                     counts=report.get("counts"), cost_usd=cost, request=out_body)
                    except Exception:  # noqa: BLE001
                        pass
                    return None
            finally:
                if not settled:
                    self.budgets.release(rid)
        rec["status"], rec["error"] = "error", last_error
        h._error(503, f"No cloud account could serve this request ({last_error or 'no account offers this model'}).",
                 code="no_cloud_account", etype="server_error")
        return None

    def _relay(self, h, resp, stream, session, model, provider, report, rec):
        """Send the provider's reply to the client with the real values put back. Returns the usage."""
        mappings = session.mappings()
        privacy = f"{report['verdict']}" + (
            " (" + ", ".join(f"{k} {v}" for k, v in sorted((report.get("counts") or {}).items())) + ")"
            if report.get("counts") else "")
        try:
            if not stream:
                obj = resp.json()
                unknown = set()
                obj = restore.restore_obj(obj, mappings, unknown)
                data = json.dumps(obj).encode()
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(data)))
                self._headers(h, model, provider, privacy, unknown)
                h.end_headers()
                h.wfile.write(data)
                rec["status"] = "ok"
                u = resp.usage or {}
                rec["prompt_tokens"], rec["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
                rec["cached_tokens"] = u.get("cached_tokens")
                return u
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Cache-Control", "no-cache")
            h.send_header("Transfer-Encoding", "chunked")
            self._headers(h, model, provider, privacy, set())
            h.end_headers()
            r = restore.SSERestorer(mappings)
            t_first = None
            try:
                for ev in resp.events():
                    if t_first is None:
                        t_first = time.time()
                    for out in r.event(ev):
                        if not h._write(b"data: " + json.dumps(out).encode() + b"\n\n", True):
                            rec["status"] = "client_gone"
                            return resp.usage or {}
                for out in r.finish():
                    h._write(b"data: " + json.dumps(out).encode() + b"\n\n", True)
                h._write(b"data: [DONE]\n\n", True)
                h._write(b"", True, final=True)
                rec["status"] = "ok"
            except cloud.CloudError as e:  # after the first chunk: can't switch accounts any more
                err = json.dumps({"error": {"message": f"The cloud provider stopped mid-reply: {e}",
                                            "type": "upstream_interrupted"}})
                h._write(f"data: {err}\n\ndata: [DONE]\n\n".encode(), True)
                h._write(b"", True, final=True)
                rec["status"], rec["error"] = "error", str(e)[:300]
            if r.unknown_placeholders:
                self.log_event("cloud", f"{model} invented placeholders: {', '.join(sorted(r.unknown_placeholders))[:200]}")
            u = resp.usage or {}
            rec["prompt_tokens"], rec["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
            rec["cached_tokens"] = u.get("cached_tokens")
            return u
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _headers(h, model, provider, privacy, unknown):
        h.send_header("X-LocalLLM-Model", model)
        h.send_header("X-LocalLLM-Machine", "cloud:" + provider)
        h.send_header("X-LocalLLM-Privacy", privacy)
        if unknown:
            h.send_header("X-LocalLLM-Note", "the model wrote placeholders it was never given: "
                                             + ", ".join(sorted(unknown))[:200])
        h._cors()

    # ------------------------------------------------------------------ admin API (/api/cloud/...)
    def admin(self, action, method, body, query):
        """-> (status, obj). Every call needs the admin key (checked by the proxy before)."""
        s = self.settings()
        if action == "status" and method == "GET":
            cc = claude_code.available() if claude_code else (False, "module missing")
            return 200, {"ready": self.ready(), "problems": self.problems(), "enabled": bool(s.get("enabled")),
                         "encryption": not self.box_problem, "encryption_problem": self.box_problem,
                         "admin_key_set": self.admin_key_set, "key_id": getattr(self.box, "key_id", None),
                         "claude_code": {"enabled": bool((s.get("claude_code") or {}).get("enabled")),
                                         "installed": bool(cc[0]), "detail": cc[1] if not cc[0] else None},
                         "providers": PROVIDER_NAMES, "keep_local_category": s.get("keep_local_category")}
        if action == "enable" and method == "POST":
            on = bool(body.get("enabled"))
            if on and (not self.admin_key_set or self.box_problem or _PRIVACY_ERROR):
                return 409, {"ok": False, "error": "Can't switch the cloud on: " + "; ".join(
                    p for p in self.problems() if "switched off" not in p and "account" not in p)}
            self.save_settings(lambda d: d.__setitem__("enabled", on))
            self.log_event("config", f"cloud models {'on' if on else 'off'}")
            return 200, {"ok": True}
        if action.startswith("accounts"):
            if self.accounts is None:
                return 409, {"ok": False, "error": "Accounts need encryption: " + (self.box_problem or "")}
            if action == "accounts" and method == "GET":
                return 200, {"accounts": self.accounts.list(), "providers": PROVIDER_NAMES}
            if action == "accounts" and method == "POST":
                provider = str(body.get("provider") or "")
                if provider not in PROVIDER_NAMES:
                    return 400, {"ok": False, "error": "unknown provider"}
                if provider == "claude_code":
                    ok, why = claude_code.available() if claude_code else (False, "module missing")
                    if not ok:
                        return 409, {"ok": False, "error": f"Claude Code is not installed in this proxy ({why})."}
                aid = self.accounts.add(provider, str(body.get("label") or PROVIDER_NAMES[provider]),
                                        str(body.get("api_key") or ""), base_url=body.get("base_url") or None)
                self.log_event("config", f"cloud account added: {provider}")
                return 200, {"ok": True, "id": aid}
            if action == "accounts/update" and method == "POST":
                aid = str(body.get("id") or "")
                if body.get("label"):
                    self.accounts.set_label(aid, str(body["label"]))
                if "enabled" in body:
                    self.accounts.set_enabled(aid, bool(body["enabled"]))
                if body.get("api_key"):
                    self.accounts.set_key(aid, str(body["api_key"]))
                if body.get("reset"):
                    self.accounts.reset(aid)
                return 200, {"ok": True}
            if action == "accounts" and method == "DELETE":
                self.accounts.remove(str(body.get("id") or (query.get("id") or [""])[0]))
                return 200, {"ok": True}
            if action == "accounts/test" and method == "POST":
                return 200, self._test_account(str(body.get("id") or ""))
        if action == "models" and method == "GET":
            cat = self.catalog()
            return 200, {"models": [dict(e, name=n) for n, e in sorted(cat["models"].items())],
                         "source": cat.get("_source"), "updated": cat.get("_updated"),
                         "orders": self.accounts.orders() if self.accounts else {},
                         "categories": s.get("categories") or {}}
        if action == "models/order" and method == "POST":
            self.accounts.set_order(str(body.get("model")), [str(x) for x in body.get("ids") or []])
            return 200, {"ok": True}
        if action in ("models/enable", "models/price") and method == "POST":
            name = str(body.get("model") or "")

            def put(d):
                m = d.setdefault("models", {}).setdefault(name, {})
                if action == "models/enable":
                    m["enabled"] = bool(body.get("enabled"))
                else:
                    price = {k: float(v) for k, v in (body.get("price") or {}).items()
                             if k in ("in", "out", "cached_in", "cache_write") and v not in (None, "")}
                    m["price"] = price
                    if body.get("providers"):
                        m["providers"] = {str(k): str(v) for k, v in body["providers"].items() if v}
            self.save_settings(put)
            return 200, {"ok": True}
        if action == "categories" and method == "POST":
            name = re.sub(r"[^a-z0-9._-]+", "-", str(body.get("name") or "").lower()).strip("-")
            if not name:
                return 400, {"ok": False, "error": "name is required"}
            models = [str(m) for m in body.get("models") or [] if m]
            unknown = [m for m in models if m not in self.catalog()["models"]]
            if unknown:
                return 400, {"ok": False, "error": "not cloud models: " + ", ".join(unknown)}
            self.save_settings(lambda d: d.setdefault("categories", {}).__setitem__(
                name, {"models": models, "description": str(body.get("description") or "")}))
            return 200, {"ok": True}
        if action == "categories" and method == "DELETE":
            name = str(body.get("name") or "")
            self.save_settings(lambda d: (d.get("categories") or {}).pop(name, None))
            return 200, {"ok": True}
        if action == "budgets" and method == "GET":
            return 200, {"limits": self.budgets.list_limits(),
                         "spend": {p: self.budgets.spend(p) for p in ("day", "week", "month")}}
        if action == "budgets" and method == "POST":
            try:
                lid = self.budgets.add_limit(scope=str(body.get("scope") or "all"), unit=str(body.get("unit") or "usd"),
                                             period=str(body.get("period") or "month"), limit=body.get("limit"))
            except ValueError as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, {"ok": True, "id": lid.get("id") if isinstance(lid, dict) else lid}
        if action == "budgets" and method == "DELETE":
            self.budgets.remove_limit(str(body.get("id") or ""))
            return 200, {"ok": True}
        if action == "gatekeeper" and method == "GET":
            return 200, {"gatekeeper": s.get("gatekeeper"), "privacy": _merge(
                sanitize.DEFAULT_SETTINGS if sanitize else {}, s.get("privacy") or {}),
                         "keep_local_category": s.get("keep_local_category"),
                         "kinds": list(sanitize.KINDS) if sanitize else []}
        if action == "gatekeeper" and method == "POST":
            def put_gk(d):
                if isinstance(body.get("gatekeeper"), dict):
                    d["gatekeeper"] = _merge(d.get("gatekeeper") or {}, body["gatekeeper"])
                if isinstance(body.get("privacy"), dict):
                    d["privacy"] = _merge(d.get("privacy") or {}, body["privacy"])
                if body.get("keep_local_category"):
                    d["keep_local_category"] = str(body["keep_local_category"])
                if isinstance(body.get("claude_code"), dict):
                    d["claude_code"] = {"enabled": bool(body["claude_code"].get("enabled"))}
            self.save_settings(put_gk)
            return 200, {"ok": True}
        if action == "preview" and method == "POST":
            if sanitize is None:
                return 409, {"ok": False, "error": _PRIVACY_ERROR}
            req = body.get("body") if isinstance(body.get("body"), dict) else {
                "messages": [{"role": "user", "content": str(body.get("text") or "")}]}
            return 200, self.preview(req, use_model=bool(body.get("use_model", True)) and self.vault is not None)
        if action == "selftest" and method == "POST":
            try:
                import selftest
            except Exception as e:  # noqa: BLE001
                return 503, {"ok": False, "error": f"the self-test module failed to load: {e}"}
            gk = self._gatekeeper() if body.get("use_model") else None
            return 200, selftest.run_selftest(sanitize, s.get("privacy") or None, gatekeeper=gk)
        if action == "log" and method == "GET":
            eid = (query.get("id") or [None])[0]
            return 200, {"entries": self.log.list(limit=int((query.get("limit") or [50])[0]),
                                                  with_request=bool(eid), entry_id=eid)}
        return 404, {"ok": False, "error": f"unknown cloud action {method} {action}"}

    def _test_account(self, aid):
        acc = self.accounts.get(aid)
        if not acc:
            return {"ok": False, "error": "unknown account"}
        try:
            key = self.accounts.key_of(aid)
            if acc["provider"] == "claude_code":
                ok, why = claude_code.available()
                return {"ok": ok, "message": "claude is installed" if ok else why}
            bal = cloud.check_balance(acc["provider"], key, base_url=acc.get("base_url"))
            if bal is not None:
                self.accounts.mark(aid, "ok")
                return {"ok": True, "balance": bal}
            # no balance endpoint: a 1-token request to the cheapest model this provider offers
            cat = self.catalog()["models"]
            cands = sorted(((e.get("price") or {}).get("out") or 1e9, e["providers"][acc["provider"]])
                           for e in cat.values() if (e.get("providers") or {}).get(acc["provider"]))
            if not cands:
                return {"ok": False, "error": "no model in the price list is offered by this provider"}
            r = cloud.call(acc["provider"], key, cands[0][1], {"messages": [{"role": "user", "content": "Say ok"}],
                                                              "max_tokens": 5}, False, base_url=acc.get("base_url"))
            r.json()
            r.close()
            self.accounts.mark(aid, "ok")
            return {"ok": True, "message": f"answered with {cands[0][1]}"}
        except cloud.CloudError as e:
            self.accounts.mark(aid, e.kind, e.retry_after, str(e))
            return {"ok": False, "error": str(e), "kind": e.kind}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def metrics(self):
        rows = []
        try:
            rows.append(("cloud_ready", "1 when cloud requests can be served", [({}, 1 if self.ready() else 0)]))
            lim = self.budgets.list_limits()
            rows.append(("budget_used_ratio", "share of each budget limit used", [
                ({"limit": l.get("id"), "scope": l.get("scope"), "period": l.get("period")}, round((l.get("pct") or 0) / 100, 4))
                for l in lim]))
            if self.accounts:
                rows.append(("cloud_account_healthy", "1 when the account can take requests", [
                    ({"account": a.get("id"), "provider": a.get("provider")}, 1 if a.get("status") == "healthy" else 0)
                    for a in self.accounts.list()]))
        except Exception:  # noqa: BLE001
            pass
        return rows
