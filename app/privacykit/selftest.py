"""The privacy self-test: measures what the gatekeeper catches and misses, instead of assuming it.

selftest_samples/ holds FAKE Home Assistant files, a log, a Python script, a chat and an agent's request, with
planted secrets, addresses and names; selftest_samples/manifest.json lists, per sample, what is planted, which kind it
is and whether code (sanitize.py) should find it or only the gatekeeper model can. Key-shaped values are not stored in
the files: `{{SLOT}}` markers are filled at load time from a seeded generator (so no file trips a secret scanner,
and every run uses the same values).

Each sample is wrapped in a realistic request (a tool result of a `read`/`bash` call, a pasted user message, a chat,
or a whole agent request), then:

    code     = sanitize.scan_request(body)                         # always
    merged   = gatekeeper.merge(code, gk.review(code["texts"]))    # when a gatekeeper is given
    outgoing = sanitize.anonymise_request(body, memory vault session, findings)

A planted item counts as CAUGHT when no occurrence of it is left in the outgoing request (whole token; names and
addresses in any letter case), PARTIAL when some are left, MISSED when all are. That is the end-to-end question:
would it have left the network? A FALSE POSITIVE is a finding that is no planted item (nor contains or is part of
one) and isn't listed under the sample's `ignore`.

run_selftest(sanitize_module, settings=None, gatekeeper=None) -> report:
    {"ok": bool (no sample failed to load), "ms", "samples": [per sample], "code": summary,
     "gatekeeper": summary or None}
    summary = {"planted", "caught", "partial", "missed", "false_positives", "catch_rate",
               "code_items": {"planted", "caught", "rate"},     # items code alone should find
               "model_items": {"planted", "caught", "rate"},    # items only a model can find
               "verdicts_ok", "samples", "by_kind": {kind: {"planted", "caught", "partial", "missed"}},
               "false_positives_by_kind": {kind: n}}
    per sample = {"id", "title", "file", "expected_verdict", "code": result, "gatekeeper": result or None}
    result = {"verdict", "verdict_ok", "caught": [...], "partial": [...], "missed": [...],
              "false_positives": [{"text", "kind", "source"}], "kind_mismatches": [...], "errors": [...]}

Without a model it runs in well under 2 seconds. With a gatekeeper it takes as long as the model needs (its cache is
bypassed by nothing: a second run is answered from the cache).

The report also has "set", from run_set(): the lasting test set (privacy_cases.json), the cases that every version is
tested with. It says per kind what the patterns alone miss, and what is still missed with the model, each with examples.

The samples are fake, so the report may show their values (the Settings page shows what was missed).
"""
import base64
import copy
import json
import os
import random
import re
import string
import time

SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "selftest_samples")

_ALPHABETS = {"alnum": string.ascii_letters + string.digits, "hex": "0123456789abcdef",
              "upper_digits": string.ascii_uppercase + string.digits,
              "b64": string.ascii_letters + string.digits + "+/",
              "password": string.ascii_letters + string.digits + "-_!.#"}
_SLOT = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_CI_KINDS = ("person", "address", "custom")


def _b64url(obj):
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode().rstrip("=")


def generate_values(spec, seed):
    """Slot name -> fake value, the same for the same seed."""
    rng = random.Random(seed)
    out = {}
    for name in sorted(spec):
        g = spec[name]
        if g.get("type") == "jwt":
            sig = "".join(rng.choice(_ALPHABETS["alnum"] + "-_") for _ in range(43))
            out[name] = "%s.%s.%s" % (_b64url({"alg": "HS256", "typ": "JWT"}),
                                      _b64url({"iss": "".join(rng.choice("0123456789abcdef") for _ in range(32)),
                                               "iat": 1766000000, "exp": 2081360000}), sig)
        else:
            alphabet = _ALPHABETS.get(g.get("alphabet", "alnum"), _ALPHABETS["alnum"])
            body = "".join(rng.choice(alphabet) for _ in range(int(g.get("length", 20))))
            out[name] = g.get("prefix", "") + body
    return out


def _fill(text, values):
    return _SLOT.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def load_samples(samples_dir=None):
    """[(sample manifest entry with slots filled, request body)]. Raises on a broken manifest or sample."""
    d = samples_dir or SAMPLES_DIR
    with open(os.path.join(d, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    values = generate_values(manifest.get("generate") or {}, manifest.get("seed", 0))
    out = []
    for entry in manifest["samples"]:
        e = copy.deepcopy(entry)
        with open(os.path.join(d, e["file"]), encoding="utf-8") as fh:
            raw = _fill(fh.read(), values)
        for p in e.get("planted") or []:
            p["text"] = _fill(p["text"], values)
        e["ignore"] = [_fill(t, values) for t in e.get("ignore") or []]
        out.append((e, build_request(e, raw)))
    return out


def build_request(entry, raw):
    """The sample wrapped in the request shape named by entry["as"]."""
    how = entry.get("as", "user")
    system = {"role": "system", "content": "You are a helpful Home Assistant assistant."}
    if how == "request":
        return json.loads(raw)
    if how == "messages":
        return {"model": "cloud-test", "messages": json.loads(raw)}
    if how == "tool_result":
        args = json.dumps(entry.get("arguments") or {})
        return {"model": "cloud-test", "messages": [
            system,
            {"role": "user", "content": "Please look at this and suggest improvements."},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_st1", "type": "function", "function": {"name": entry.get("tool", "read"),
                                                                    "arguments": args}}]},
            {"role": "tool", "tool_call_id": "call_st1", "content": raw}]}
    return {"model": "cloud-test", "messages": [
        system, {"role": "user", "content": entry.get("prefix", "") + raw + entry.get("suffix", "")}]}


def _token_rx(text, ci):
    left = r"(?<![A-Za-z0-9])" if text[:1].isalnum() else ""
    right = r"(?![A-Za-z0-9])" if text[-1:].isalnum() else ""
    return re.compile(left + re.escape(text) + right, re.I if ci else 0)


def _all_text(obj, out):
    """Every string in a request, with tool-call arguments decoded (so escaping doesn't hide a value)."""
    if isinstance(obj, str):
        out.append(obj)
        try:
            dec = json.loads(obj) if obj[:1] in "{[" else None
        except ValueError:
            dec = None
        if dec is not None:
            _all_text(dec, out)
    elif isinstance(obj, list):
        for v in obj:
            _all_text(v, out)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            _all_text(v, out)
    return out


def _count(texts, rx):
    return sum(len(rx.findall(t)) for t in texts)


def _related(a, b):
    a, b = a.casefold(), b.casefold()
    return a in b or b in a


def evaluate(entry, body, result, sanitize_module, settings=None):
    """Score one scan result (scan_request's, or merged with the gatekeeper's) against the sample's manifest."""
    from . import vault

    findings = result.get("findings") or []
    session = vault.Vault(None).session("selftest:" + entry["id"])
    out_body, _rep = sanitize_module.anonymise_request(body, session, findings, settings)
    before, after = _all_text(body, []), _all_text(out_body, [])
    caught, partial, missed, mismatches = [], [], [], []
    for p in entry.get("planted") or []:
        rx = _token_rx(p["text"], p.get("kind") in _CI_KINDS)
        n0, n1 = _count(before, rx), _count(after, rx)
        item = {"text": p["text"], "kind": p.get("kind"), "detector": p.get("detector", "code"),
                "occurrences": n0, "left": n1}
        if n0 == 0:
            item["note"] = "planted text not found in the sample (manifest error)"
            missed.append(item)
            continue
        if n1 == 0:
            caught.append(item)
        elif n1 < n0:
            partial.append(item)
        else:
            missed.append(item)
        if n1 < n0:
            kinds = sorted({f["kind"] for f in findings if p["text"].casefold() in f["text"].casefold()})
            item["found_as"] = kinds
            if kinds and p.get("kind") not in kinds:
                mismatches.append({"text": p["text"], "expected": p.get("kind"), "found_as": kinds})
    fps = []
    planted_texts = [p["text"] for p in entry.get("planted") or []]
    for f in findings:
        t = f.get("text") or ""
        if not t:
            continue
        if any(_related(t, pt) for pt in planted_texts):
            continue
        if any(t.casefold() == ig.casefold() or _related(t, ig) and len(t) <= len(ig) for ig in entry["ignore"]):
            continue
        fps.append({"text": t, "kind": f.get("kind"), "source": f.get("source")})
    verdict = result.get("verdict")
    return {"verdict": verdict, "verdict_ok": verdict == entry.get("expected_verdict"), "caught": caught,
            "partial": partial, "missed": missed, "false_positives": fps, "kind_mismatches": mismatches,
            "errors": list(result.get("errors") or []), "reasons": list(result.get("reasons") or [])}


def _rate(c, n):
    return round(c / n, 3) if n else None


def summarise(results):
    s = {"planted": 0, "caught": 0, "partial": 0, "missed": 0, "false_positives": 0, "verdicts_ok": 0,
         "samples": len(results), "by_kind": {}, "false_positives_by_kind": {},
         "code_items": {"planted": 0, "caught": 0}, "model_items": {"planted": 0, "caught": 0}}
    for r in results:
        s["verdicts_ok"] += 1 if r["verdict_ok"] else 0
        for status in ("caught", "partial", "missed"):
            for item in r[status]:
                s["planted"] += 1
                s[status] += 1
                k = s["by_kind"].setdefault(item["kind"], {"planted": 0, "caught": 0, "partial": 0, "missed": 0})
                k["planted"] += 1
                k[status] += 1
                grp = s["model_items"] if item["detector"] == "model" else s["code_items"]
                grp["planted"] += 1
                grp["caught"] += 1 if status == "caught" else 0
        for f in r["false_positives"]:
            s["false_positives"] += 1
            s["false_positives_by_kind"][f["kind"]] = s["false_positives_by_kind"].get(f["kind"], 0) + 1
    s["catch_rate"] = _rate(s["caught"], s["planted"])
    for g in ("code_items", "model_items"):
        s[g]["rate"] = _rate(s[g]["caught"], s[g]["planted"])
    return s


def run_selftest(sanitize_module, settings=None, gatekeeper=None, samples_dir=None):
    """Run every sample through sanitize (and the gatekeeper model, when given); see the module docstring."""
    from . import gatekeeper as gk_mod

    t0 = time.monotonic()
    samples, code_results, gk_results, ok = [], [], [], True
    try:
        loaded = load_samples(samples_dir)
    except (OSError, ValueError, KeyError) as e:
        return {"ok": False, "error": "could not load the samples: %s" % e, "ms": 0, "samples": [],
                "code": summarise([]), "gatekeeper": None}
    for entry, body in loaded:
        rec = {"id": entry["id"], "title": entry.get("title", ""), "file": entry["file"],
               "expected_verdict": entry.get("expected_verdict"), "code": None, "gatekeeper": None}
        try:
            code = sanitize_module.scan_request(body, settings)
            rec["code"] = evaluate(entry, body, code, sanitize_module, settings)
            code_results.append(rec["code"])
            if gatekeeper is not None:
                merged = gk_mod.merge(code, gatekeeper.review(code["texts"]))
                rec["gatekeeper"] = evaluate(entry, body, merged, sanitize_module, settings)
                rec["gatekeeper"]["model_findings"] = [f for f in merged["findings"] if f.get("source") == "model"]
                gk_results.append(rec["gatekeeper"])
        except Exception as e:   # noqa: BLE001 - one broken sample must not hide the others
            ok = False
            rec["error"] = "%s: %s" % (type(e).__name__, e)
        samples.append(rec)
    try:
        lasting = run_set(sanitize_module, settings, gatekeeper)
    except Exception as e:   # noqa: BLE001
        ok, lasting = False, {"error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": ok, "ms": int((time.monotonic() - t0) * 1000), "samples": samples, "set": lasting,
            "code": summarise(code_results), "gatekeeper": summarise(gk_results) if gatekeeper is not None else None}


CASES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy_cases.json")
# What the notes of the test set stand for, in plain words.
SET_KINDS = {"common": "Common secrets and fields", "among-words": "Passwords among other words", "thinking": "Hidden in thinking blocks", "unread-fields": "Hidden in fields nobody reads",
             "names": "Names in sentences", "languages": "Passwords and codes in many languages", "personal": "Personal numbers, phones, places, dates of birth",
             "split": "Split over messages, short answers", "endings": "Names with endings or inside words", "disguised": "Keys that look like ids, spelled out, packed"}
_WITH_MODEL_HARMLESS = 20          # harmless texts that are shown to the model too: each costs a question


def _leaves(case, sanitize_module, settings, gatekeeper):
    """What would arrive at a provider, as one text; None when the request stays local."""
    from . import outgoing
    from . import vault

    body = dict({"messages": case.get("messages") or [{"role": "user", "content": case["text"]}]}, **case.get("extra") or {})
    try:
        body, _held = outgoing.build(body)
    except outgoing.Unknown:
        return None
    result = sanitize_module.scan_request(body, settings)
    findings = list(result["findings"])
    if gatekeeper is not None and result["verdict"] != "keep_local" and result["texts"]:
        said = gatekeeper.review(result["texts"])
        if said["errors"] or said["verdict"] == "keep_local":
            return None
        findings += said["findings"]
    if result["verdict"] == "keep_local":
        return None
    session = vault.Vault(None).session("set:" + case["id"])
    out, _rep = sanitize_module.anonymise_request(body, session, findings, settings)
    if sanitize_module.final_check(out, settings, session) or sanitize_module.leftovers(out, findings):
        return None
    return json.dumps(out, ensure_ascii=False)


def _has(text, arrived):
    return json.dumps(text, ensure_ascii=False)[1:-1] in arrived


def _shown(case):
    if "text" in case:
        return case["text"]
    parts = []
    for m in case["messages"]:
        c = m.get("content")
        parts += [c] if isinstance(c, str) else [p.get("text") or "" for p in c or [] if isinstance(p, dict)]
        parts += [t["function"]["arguments"] for t in m.get("tool_calls") or []]
    return " / ".join(p for p in parts if p)


def run_set(sanitize_module, settings=None, gatekeeper=None, path=CASES):
    """The lasting test set: {"total", "missed", "missed_with_model" (None without a model), "gaps", "kinds": [{"name", "total",
    "missed", "missed_with_model", "examples": [{"text", "secret", "with_model", "gap"}]}], "harmless": {"total", "changed", "examples",
    "with_model": {"total", "changed"} or None}}. Cases with pictures need the whole proxy and aren't in here."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    leaks = [c for c in data["leaks"] if not c.get("picture")]
    harmless = [c for c in data["harmless"] if not c.get("picture")]

    def leaked(case, gk):
        arrived = _leaves(case, sanitize_module, settings, gk)
        return [h for h in case["hide"] if arrived is not None and _has(h, arrived)]

    def changed(case, gk):
        arrived = _leaves(case, sanitize_module, settings, gk)
        wanted = case.get("arrives") or [_shown(case)] if "text" in case or "arrives" in case else [m["content"] for m in case["messages"] if isinstance(m["content"], str)]
        return arrived is None or not all(_has(t, arrived) for t in wanted)

    missed = [(c, leaked(c, None)) for c in leaks]
    missed = {c["id"]: hits for c, hits in missed if hits}
    still, model_changed = None, None
    if gatekeeper is not None:
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(3) as pool:                  # only what the patterns miss: each costs a question
            asked = [c for c in leaks if c["id"] in missed]
            still = {c["id"]: hits for c, hits in zip(asked, pool.map(lambda c: leaked(c, gatekeeper), asked)) if hits}
            few = [c for c in harmless if not c.get("model_says")][:_WITH_MODEL_HARMLESS]
            model_changed = {"total": len(few), "changed": sum(pool.map(lambda c: changed(c, gatekeeper), few))}
    kinds = []
    for note, name in SET_KINDS.items():
        mine = [c for c in leaks if c["note"] == note]
        if mine:
            kinds.append({"name": name, "total": len(mine), "missed": sum(c["id"] in missed for c in mine),
                          "missed_with_model": None if still is None else sum(c["id"] in still for c in mine),
                          "examples": [{"text": _shown(c)[:300], "secret": ", ".join(missed[c["id"]])[:120], "with_model": still is not None and c["id"] in still,
                                        "gap": c.get("gap")} for c in mine if c["id"] in missed]})
    wrong = [c for c in harmless if changed(c, None)]
    return {"total": len(leaks), "missed": len(missed), "missed_with_model": None if still is None else len(still),
            "gaps": sum(1 for part in ("leaks", "harmless", "other") for c in data[part] if c.get("gap")), "kinds": kinds,
            "harmless": {"total": len(harmless), "changed": len(wrong), "examples": [_shown(c)[:200] for c in wrong][:10], "with_model": model_changed}}


def format_report(report):
    """A short plain-text rendering (for logs and the command line)."""
    lines = []

    def summ(name, s):
        lines.append("%s: caught %d/%d planted (%s), partial %d, missed %d, false positives %d, verdicts %d/%d"
                     % (name, s["caught"], s["planted"], s["catch_rate"], s["partial"], s["missed"],
                        s["false_positives"], s["verdicts_ok"], s["samples"]))
        lines.append("  code-detectable %d/%d (%s); model-only %d/%d (%s)"
                     % (s["code_items"]["caught"], s["code_items"]["planted"], s["code_items"]["rate"],
                        s["model_items"]["caught"], s["model_items"]["planted"], s["model_items"]["rate"]))

    summ("code", report["code"])
    if report.get("gatekeeper"):
        summ("code + model", report["gatekeeper"])
    for smp in report["samples"]:
        for mode in ("code", "gatekeeper"):
            r = smp.get(mode)
            if not r:
                continue
            lines.append("[%s/%s] verdict %s (expected %s)" % (smp["id"], mode, r["verdict"], smp["expected_verdict"]))
            for item in r["missed"] + r["partial"]:
                lines.append("  %s %s (%s, %s)" % ("missed " if item in r["missed"] else "partial", item["text"],
                                                    item["kind"], item["detector"]))
            for f in r["false_positives"]:
                lines.append("  false positive %r (%s, %s)" % (f["text"], f["kind"], f["source"]))
        if smp.get("error"):
            lines.append("[%s] ERROR %s" % (smp["id"], smp["error"]))
    s = report.get("set") or {}
    if s.get("kinds"):
        lines.append("test set: %d cases, patterns alone miss %d%s, %d known gaps" % (
            s["total"], s["missed"], "" if s["missed_with_model"] is None else ", with the model %d" % s["missed_with_model"], s["gaps"]))
        for k in s["kinds"]:
            lines.append("  %s: %d of %d missed%s" % (k["name"], k["missed"], k["total"], "" if k["missed_with_model"] is None else ", with the model %d" % k["missed_with_model"]))
    lines.append("%d ms" % report["ms"])
    return "\n".join(lines)


if __name__ == "__main__":
    from . import sanitize

    print(format_report(run_selftest(sanitize)))
