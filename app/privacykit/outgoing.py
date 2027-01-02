"""What may leave for a cloud model: the request is built anew from a list of known fields, before anything is checked.

A list of what is private is never complete, a list of what a provider needs is. So build() copies only fields it
knows, each with the type or the words it may have. Everything else is left out: a field nobody knows can't carry
anything out of the house, and the checks after this see every text that is left. What can't be left out without
changing the meaning (a message of an unknown role, an unknown kind of attachment) raises Unknown, and the request stays
local.

Two things are replaced instead of checked:

- Call ids. Programs choose them freely, they look random by design, and so a key used as an id would go unnoticed. The
  provider gets call_1, call_2 ... in the order they appear, the same ones on every turn of the conversation.
- Thinking blocks. Claude's signed blocks have to go back exactly as they came, so nothing in them can be hidden. Only
  blocks this proxy itself received in this conversation go back (Session.note_block in vault.py): they were written by a
  model that saw placeholders only. All others are left out, which the providers accept.

Standard library only. Nothing here changes the caller's request.
"""
import hashlib
import json


ROLES = {"system", "developer", "user", "assistant", "tool", "function"}
TEXT_PARTS = {"text", "input_text", "output_text"}
IMAGE_PARTS = {"image_url", "input_image"}
# Attachments nobody here can read. They stay in, so that sanitize.scan_request can say why the request stays local.
ATTACHMENTS = {"file", "input_file", "input_audio", "audio", "video", "video_url", "document"}
BLOCK_FIELDS = ("thinking_blocks", "reasoning_details")

_NUMBERS = {"max_tokens", "max_completion_tokens", "temperature", "top_p", "top_k", "min_p", "top_a", "n", "seed",
            "presence_penalty", "frequency_penalty", "repetition_penalty", "top_logprobs"}
_SWITCHES = {"stream", "logprobs", "parallel_tool_calls", "enable_thinking"}
# The same as in the proxy's reasoning.py; test_privacykit.py compares them.
_LEVELS = {"minimal", "low", "medium", "high", "xhigh", "max", "none", "off", "disabled", "disable", "false", "0", "no"}
_WORDS = {"service_tier": {"auto", "default", "flex", "priority", "scale"}, "verbosity": {"low", "medium", "high"},
          "reasoning_effort": _LEVELS}


class Unknown(ValueError):
    """A part of the request is of a kind that can't be checked. The text never repeats what the client wrote."""


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _pick(obj, numbers=(), switches=(), words=None):
    """The known plain fields of an object."""
    out = {}
    for k, v in obj.items() if isinstance(obj, dict) else ():
        if (k in numbers and _number(v)) or (k in switches and isinstance(v, bool)) or \
                (words and k in words and isinstance(v, str) and v.lower() in words[k]):
            out[k] = v
    return out


def _text(v):
    if v is None or isinstance(v, str):
        return v
    if _number(v):
        return str(v)
    raise Unknown("a text of a message is not a text")


def _part(p, where):
    if isinstance(p, str):
        return {"type": "text", "text": p}
    kind = p.get("type") if isinstance(p, dict) else None
    if kind in TEXT_PARTS:
        out = {"type": kind, "text": _text(p.get("text")) or ""}
    elif kind == "refusal":
        out = {"type": kind, "refusal": _text(p.get("refusal")) or ""}
    elif kind in IMAGE_PARTS:
        inner = p.get("image_url")
        url = inner.get("url") if isinstance(inner, dict) else inner
        if not isinstance(url, str):
            raise Unknown(f"a picture without data in {where}")
        out = {"type": "image_url", "image_url": {"url": url}}
        detail = inner.get("detail") if isinstance(inner, dict) else p.get("detail")
        if detail in ("auto", "low", "high", "original"):
            out["image_url"]["detail"] = detail
    elif isinstance(kind, str) and kind in ATTACHMENTS:
        return p
    else:
        raise Unknown(f"a part of an unknown kind in {where}")
    if isinstance(p.get("cache_control"), dict):
        ttl = p["cache_control"].get("ttl")
        out["cache_control"] = dict({"type": "ephemeral"}, **({"ttl": ttl} if ttl in ("5m", "1h") else {}))
    return out


def _tool(t):
    fn = t.get("function") if isinstance(t, dict) and t.get("type", "function") == "function" else None
    if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
        return None                                        # a provider's own tool (web search ...): not for this proxy
    out = {"name": fn["name"]}
    if isinstance(fn.get("description"), str):
        out["description"] = fn["description"]
    if isinstance(fn.get("parameters"), dict):
        out["parameters"] = fn["parameters"]
    if isinstance(fn.get("strict"), bool):
        out["strict"] = fn["strict"]
    return {"type": "function", "function": out}


def _top(body):
    """The known fields next to the messages."""
    out = _pick(body, _NUMBERS, _SWITCHES, _WORDS)
    if isinstance(body.get("model"), str):
        out["model"] = body["model"]
    stop = body.get("stop")
    if isinstance(stop, str) or isinstance(stop, list) and all(isinstance(x, str) for x in stop):
        out["stop"] = stop
    bias = body.get("logit_bias")
    if isinstance(bias, dict):
        out["logit_bias"] = {k: v for k, v in bias.items() if str(k).isdigit() and len(str(k)) <= 7 and _number(v)}
    fmt = body.get("response_format")
    if isinstance(fmt, dict) and fmt.get("type") in ("text", "json_object"):
        out["response_format"] = {"type": fmt["type"]}
    elif isinstance(fmt, dict) and fmt.get("type") == "json_schema" and isinstance(fmt.get("json_schema"), dict):
        js = fmt["json_schema"]
        out["response_format"] = {"type": "json_schema", "json_schema": dict(
            {k: js[k] for k in ("name", "description") if isinstance(js.get(k), str)}, **_pick(js, switches=("strict",)),
            **({"schema": js["schema"]} if isinstance(js.get("schema"), dict) else {}))}
    if isinstance(body.get("tools"), list):
        tools = [t for t in map(_tool, body["tools"]) if t]
        if tools:
            out["tools"] = tools
    choice = body.get("tool_choice")
    if "tools" in out and choice in ("auto", "none", "required"):
        out["tool_choice"] = choice
    elif "tools" in out and isinstance(choice, dict):
        name = choice["function"].get("name") if isinstance(choice.get("function"), dict) else choice.get("name")
        if name in [t["function"]["name"] for t in out["tools"]]:
            out["tool_choice"] = {"type": "function", "function": {"name": name}}
    think = body.get("reasoning")
    if isinstance(think, str) and think.lower() in _LEVELS:
        out["reasoning"] = {"effort": think}
    elif isinstance(think, dict):
        out["reasoning"] = _pick(think, ("max_tokens",), ("enabled", "exclude"), {"effort": _LEVELS})
    ctk = body.get("chat_template_kwargs")
    if isinstance(ctk, dict):
        out["chat_template_kwargs"] = _pick(ctk, (), ("enable_thinking",), {"reasoning_effort": _LEVELS})
    if isinstance(body.get("thinking"), dict):
        out["thinking"] = _pick(body["thinking"], ("budget_tokens",), (), {"type": {"enabled", "disabled", "adaptive"}})
    if isinstance(body.get("stream_options"), dict):
        out["stream_options"] = _pick(body["stream_options"], (), ("include_usage",))
    if isinstance(body.get("web_search_options"), dict):   # without user_location
        out["web_search_options"] = _pick(body["web_search_options"], words={"search_context_size": _WORDS["verbosity"]})
    if isinstance(body.get("provider"), dict):             # OpenRouter: which of its providers may answer
        out["provider"] = _pick(body["provider"], (), ("allow_fallbacks", "require_parameters", "zdr"),
                                {"data_collection": {"allow", "deny"}, "sort": {"price", "throughput", "latency"}})
        for k in ("order", "only", "ignore"):
            v = body["provider"].get(k)
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                out["provider"][k] = v                     # texts: checked like any other
    return out


def build(body, known_block=None):
    """(the request with known fields only, {message number: {field: blocks}} to put back after the checks).

    known_block(block) -> bool says whether this proxy received the thinking block itself."""
    if not isinstance(body, dict):
        raise Unknown("the request is not an object")
    out, ids, held = _top(body), {}, {}

    def call_id(v):
        return ids.setdefault(json.dumps(v, sort_keys=True, default=str), f"call_{len(ids) + 1}")

    messages = body.get("messages")
    if not isinstance(messages, list):
        return out, held                                   # nothing to send: the provider's own error says it best
    out["messages"] = []
    for i, m in enumerate(messages):
        where = f"messages[{i}]"
        if not isinstance(m, dict) or not isinstance(m.get("role"), str) or m["role"] not in ROLES:
            raise Unknown(f"{where} has an unknown role")
        new = {"role": m["role"]}
        content = m.get("content")
        if isinstance(content, list):
            new["content"] = [_part(p, where) for p in content]
        elif "content" in m:
            new["content"] = _text(content)
        for k in ("refusal", "reasoning_content"):
            if isinstance(m.get(k), str) and m["role"] == "assistant":
                new[k] = m[k]
        if isinstance(m.get("tool_calls"), list) and m["role"] == "assistant":
            calls = []
            for n, tc in enumerate(m["tool_calls"]):
                fn = tc.get("function") if isinstance(tc, dict) else None
                if not isinstance(fn, dict):
                    raise Unknown(f"a tool call of an unknown kind in {where}")
                args = fn.get("arguments")
                args = args if isinstance(args, str) else json.dumps({} if args is None else args, ensure_ascii=False)
                calls.append({"id": call_id(tc.get("id") or [i, n]), "type": "function",
                              "function": {"name": _text(fn.get("name")) or "", "arguments": args}})
            if calls:
                new["tool_calls"] = calls
        if m["role"] == "tool":
            new["tool_call_id"] = call_id(m.get("tool_call_id"))
        elif m["role"] == "function":
            new["name"] = _text(m.get("name")) or ""
        if isinstance(m.get("is_error"), bool):
            new["is_error"] = m["is_error"]
        for field in BLOCK_FIELDS if m["role"] == "assistant" else ():
            blocks = m.get(field) if isinstance(m.get(field), list) else []
            blocks = [{k: v for k, v in b.items() if k != "position" or type(v) is int and field == "thinking_blocks"}
                      for b in blocks if isinstance(b, dict) and known_block is not None and known_block(b)]
            if blocks:
                held.setdefault(i, {})[field] = blocks
        out["messages"].append(new)
    return out, held


def put_back(body, held):
    """The checked request with the thinking blocks that build() held back."""
    if not held:
        return body
    return dict(body, messages=[dict(m, **held[i]) if i in held else m for i, m in enumerate(body.get("messages") or [])])


def fingerprint(block):
    """What identifies a thinking block. The position isn't part of it: programs may leave it out, and it says nothing."""
    plain = {k: v for k, v in block.items() if k != "position"}
    return hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()


def blocks_in(reply):
    """The thinking blocks in a provider's reply or stream event (OpenAI shape)."""
    found = []
    for ch in reply.get("choices") or [] if isinstance(reply, dict) else []:
        for name in ("message", "delta"):
            part = ch.get(name) if isinstance(ch, dict) else None
            for field in BLOCK_FIELDS if isinstance(part, dict) else ():
                found += [b for b in part.get(field) or [] if isinstance(b, dict)]
    return found
