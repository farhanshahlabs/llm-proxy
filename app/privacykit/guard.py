"""The whole check of a request in the right order. What is uncertain stays at home: every step that can't say "fine" raises Kept.

check(body, session) is for a program that has nothing of its own: it says what may leave, or raises Kept. LLMProxy reads pictures and asks a
second model besides, so it calls hide() for the part in the middle.
"""
from . import outgoing, sanitize
from .checker import Kept

RANK = {"send": 0, "anonymise": 1, "keep_local": 2}


def _kinds(found):
    return ", ".join(sorted({f["kind"] for f in found}))


def hide(body, session, checks=sanitize, gatekeeper=None, model_required=True, settings=None):
    """-> (body with placeholders, report, findings, what the patterns saw). checks: the module sanitize, or Checker().at(...), which does the same in
    a process of its own. gatekeeper: a gatekeeper.Gatekeeper, or None for patterns alone; they don't know a name in a sentence."""
    settings = settings or {}
    scan = checks.scan_request(body, settings)
    findings, verdict = list(scan["findings"]), scan["verdict"]
    if verdict == "keep_local":
        raise Kept("; ".join(scan.get("reasons") or ["sensitive content"]))
    if gatekeeper is not None and scan.get("texts"):
        r = gatekeeper.review(scan["texts"])
        if r.get("errors") and model_required:
            raise Kept("the gatekeeper model didn't answer (" + str(r["errors"][0])[:120] + ")")
        findings += r.get("findings") or []
        if RANK.get(r.get("verdict"), 2) > RANK[verdict]:
            verdict = r.get("verdict")
        if RANK.get(verdict, 2) == 2:
            raise Kept("the checking model found something that can't be placed in the text"
                       if any("can't be placed" in n for n in r.get("notes") or []) else
                       "the gatekeeper model judged it too sensitive")
    new, report, left, still = checks.replaced(body, session, findings, settings)
    if left:
        raise Kept("the final check still found " + _kinds(left))
    if still:                                          # whatever the reason: a known secret is still readable
        raise Kept("a secret could not be removed completely (" + _kinds(still) + ")")
    return new, report, findings, scan


def known_fields(body, session):
    """Only the fields that are known leave (outgoing.py): (body, what is put back after the check)."""
    try:
        return outgoing.build(body, lambda b: session.knows_block(outgoing.fingerprint(b)))
    except outgoing.Unknown as e:
        raise Kept(str(e))


def check(body, session, gatekeeper=None, model_required=True, settings=None, checks=sanitize):
    """A chat request (OpenAI format) -> (what may leave, report). Raises Kept when it must not."""
    body, held = known_fields(body, session)
    for m in body["messages"]:
        for p in m["content"] if isinstance(m.get("content"), list) else []:
            if p.get("type") in outgoing.IMAGE_PARTS | outgoing.ATTACHMENTS:
                raise Kept("it has a picture or a file: let a local model describe it first, see images.py")
    new, report, _, _ = hide(body, session, checks, gatekeeper, model_required, settings)
    report["verdict"] = "anonymised" if report.get("replaced") else "sent"
    return outgoing.put_back(new, held), report
