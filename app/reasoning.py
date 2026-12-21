"""Reasoning levels a model's chat template accepts, and mapping a request's level onto them.

Clients ask for a level in different ways (OpenAI "reasoning_effort", Responses-style "reasoning": {"effort"},
chat_template_kwargs.reasoning_effort) and with different vocabularies (OpenCode: low/medium/high, others:
minimal, xhigh, max). Some templates accept only a fixed set and *fail the whole request* on anything else, e.g.
Qwen3.8: "Unexpected reasoning effort high. Supported types are xhigh (default), medium, and low."

normalize() rewrites the level to the nearest one the model supports (a tie goes to the higher level), and turns
"none"/"off" into thinking off. Standard library only; shared by LocalLLMServer and LocalLLMProxy.
"""
import json
import os
import re

LEVELS = ["minimal", "low", "medium", "high", "xhigh", "max"]
OFF = {"none", "off", "disabled", "disable", "false", "0", "no"}
_IN_RE = re.compile(r"reasoning_effort\s+(?:not\s+)?in\s*[\(\[]([^\)\]]*)[\)\]]")
_QUOTED = re.compile(r"""['"]([A-Za-z]+)['"]""")


def supported_from_template(text):
    """Levels a chat template accepts (in its own order), or None if it doesn't restrict them."""
    if not isinstance(text, str) or "reasoning_effort" not in text:
        return None
    for m in _IN_RE.finditer(text):
        levels = [v.lower() for v in _QUOTED.findall(m.group(1))]
        if levels:
            return list(dict.fromkeys(levels))
    return None


def supported_from_message(msg):
    """Levels named in a template's error message ("Supported types are xhigh (default), medium, and low.")."""
    m = re.search(r"[Ss]upported (?:types|values|levels|efforts)?\s*(?:are|:)\s*([^.\n]+)", msg or "")
    if not m:
        return None
    words = [w.lower() for w in re.findall(r"[A-Za-z]+", m.group(1))
             if w.lower() not in ("and", "or", "default", "the")]
    return list(dict.fromkeys(words)) or None


def template_text(model_dir):
    """The chat template of a model folder (chat_template.jinja, else tokenizer_config.json), or None."""
    if not model_dir:
        return None
    try:
        with open(os.path.join(model_dir, "chat_template.jinja"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        pass
    try:
        with open(os.path.join(model_dir, "tokenizer_config.json"), encoding="utf-8") as f:
            t = json.load(f).get("chat_template")
    except (OSError, ValueError):
        return None
    if isinstance(t, list):
        t = next((x.get("template") for x in t if isinstance(x, dict) and x.get("name") == "default"), None)
    return t if isinstance(t, str) else None


def nearest(level, supported):
    """The supported level closest to `level` (ties: the higher one). Unknown words count as "medium"."""
    if not supported:
        return None
    level = (level or "").lower()
    if level in supported:
        return level
    rank = {v: i for i, v in enumerate(LEVELS)}
    want = rank.get(level, rank["medium"])
    known = [s for s in supported if s in rank]
    if not known:
        return supported[0]
    return min(known, key=lambda s: (abs(rank[s] - want), -rank[s]))


def requested(body):
    """The level a request asks for (string), or None."""
    if not isinstance(body, dict):
        return None
    r = body.get("reasoning")
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    for v in (body.get("reasoning_effort"), r.get("effort") if isinstance(r, dict) else r, ctk.get("reasoning_effort")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def normalize(body, supported):
    """Rewrite the request's reasoning level for a model accepting `supported` (None = no restriction).
    Returns a short note when something changed, else None. "none"/"off" always means thinking off."""
    level = requested(body)
    if level is None:
        return None
    low = level.lower()
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else None
    if low in OFF:
        if not supported:
            return None  # the template doesn't care about the level; the server handles "none" itself
        body.pop("reasoning_effort", None)
        if isinstance(body.get("reasoning"), (dict, str)):
            body.pop("reasoning", None)
        if ctk is not None:
            ctk.pop("reasoning_effort", None)
            ctk["enable_thinking"] = False
        body["enable_thinking"] = False
        return f"reasoning effort {level}: thinking off"
    if not supported or low in supported:
        return None
    new = nearest(low, supported)
    if "reasoning_effort" in body:
        body["reasoning_effort"] = new
    if isinstance(body.get("reasoning"), dict) and "effort" in body["reasoning"]:
        body["reasoning"]["effort"] = new
    elif isinstance(body.get("reasoning"), str):
        body["reasoning"] = new
    if ctk is not None and "reasoning_effort" in ctk:
        ctk["reasoning_effort"] = new
    return f"reasoning effort {level} -> {new} (this model supports {', '.join(supported)})"
