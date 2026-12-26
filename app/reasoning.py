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


_DEFAULT_RES = [
    re.compile(r"reasoning_effort\s+if\s+reasoning_effort\s+is\s+(?:not\s+none|defined)\s+else\s+['\"]([A-Za-z]+)['\"]"),
    re.compile(r"reasoning_effort\s*\|\s*default\(\s*['\"]([A-Za-z]+)['\"]"),
    re.compile(r"set\s+reasoning_effort\s*=\s*['\"]([A-Za-z]+)['\"]"),  # gpt-oss: {% set reasoning_effort = "medium" %}
]
OPEN_LEVELS = ["high", "medium", "low"]  # offered when a template takes any level without listing them (gpt-oss)


def default_from_template(text):
    """The level a chat template uses when the request names none, or None if it doesn't say."""
    if not isinstance(text, str):
        return None
    for rx in _DEFAULT_RES:
        m = rx.search(text)
        if m:
            return m.group(1).lower()
    return None


def thinks(text):
    """True if a chat template has a thinking mode (an enable_thinking switch, effort levels or <think> tags)."""
    return isinstance(text, str) and any(k in text for k in ("enable_thinking", "reasoning_effort", "<think>"))


def describe(text):
    """What a model's chat template offers for thinking, in the shapes clients read from /v1/models:
    {"thinking": bool, "efforts": [...] or None, "default": level or None}."""
    efforts = supported_from_template(text)
    # A template that uses reasoning_effort without a fixed list (gpt-oss) takes the usual levels: offer those.
    # "efforts" stays None (no restriction to map requests onto); "levels" is only what apps are shown.
    open_levels = OPEN_LEVELS if not efforts and isinstance(text, str) and "reasoning_effort" in text else None
    can_off = bool(efforts and any(e in OFF for e in efforts)) or (isinstance(text, str) and "enable_thinking" in text)
    return {"thinking": bool(efforts) or thinks(text), "efforts": efforts, "levels": efforts or open_levels,
            "can_disable": can_off, "default": default_from_template(text) if efforts or open_levels else None,
            "tools": isinstance(text, str) and "tools" in text}


def model_fields(info, vision=False):
    """Extra /v1/models fields for a model, from describe(). Several naming styles, because clients differ:
    "reasoning_efforts" (inference.net, LocalLLMProxy), "reasoning" {supported_efforts, ...} (OpenRouter),
    "supported_parameters" (OpenRouter) and "capabilities" (Ollama, LM Studio)."""
    out = {}
    caps = ["completion"]
    if vision:
        caps.append("vision")
    if info and info.get("thinking"):
        caps.append("thinking")
        efforts = info.get("efforts")
        shown = efforts or info.get("levels")
        # OpenAI/OpenRouter call "thinking off" "none"; a template may call it "off".
        levels = [("none" if e in OFF else e) for e in shown] if shown else ["high"]
        if info.get("can_disable") and "none" not in levels:
            levels.append("none")  # normalize() turns "none" into enable_thinking=false
        if efforts:
            out["reasoning_efforts"] = efforts  # the levels this model accepts (others are mapped onto them)
        out["reasoning"] = {"supported_efforts": levels,
                            "default_effort": info.get("default") or next((x for x in levels if x != "none"), None),
                            "default_enabled": True, "mandatory": "none" not in levels}
        out["supported_parameters"] = ["reasoning", "reasoning_effort", "include_reasoning",
                                       "max_tokens", "temperature", "top_p", "stop"] + (
                                       ["tools", "tool_choice"] if info.get("tools") else [])
    out["capabilities"] = caps
    return out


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


def effective(body, info):
    """The thinking level a request runs with, for logs and dashboards: "low", "off", "high (default)"
    (the model's own default: the request named none; just "default" when the template doesn't say which),
    "on" (no levels, thinking on) or None (no thinking mode).
    Call it after normalize()."""
    if not isinstance(body, dict) or not info or not info.get("thinking"):
        return None
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    level = requested(body)
    if level and level.lower() in OFF:
        return "off"
    switch = ctk.get("enable_thinking", body.get("enable_thinking"))
    if switch is False:
        return "off"
    if level:
        return level.lower()
    dflt = info.get("default") or (None if info.get("efforts") or info.get("levels") else "on")  # None: not known
    if switch is True:
        return dflt or "on"
    return f"{dflt} (default)" if dflt else "default"


def normalize(body, supported):
    """Rewrite the request's reasoning level for a model accepting `supported` (None = no restriction).
    Returns a short note when something changed, else None. "none"/"off" always means thinking off."""
    level = requested(body)
    if level is None:
        return None
    low = level.lower()
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else None
    if low not in OFF:
        # A level means thinking on. Clients often also send enable_thinking=false (a "thinking off" switch next
        # to a level picker); templates such as Qwen4's then fail the request ("Conflicting thinking settings").
        for d in (body, ctk or {}):
            if d.get("enable_thinking") is False:
                d["enable_thinking"] = True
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
