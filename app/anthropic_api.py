"""Translating between the OpenAI chat format (what the proxy and its clients speak) and Anthropic's Messages API.

Anthropic's own OpenAI-compatible endpoint drops prompt caching and thinking signatures, so the proxy translates
itself. Shapes follow the Messages API (anthropic-version 2026-10-21) as documented in the
Claude docs (Messages API, streaming, thinking).

Request (to_messages_request):
- Leading "system"/"developer" messages become the top-level `system` (a list of text blocks). A system message
  later in the conversation is appended as a text block ("System note: ...") to the neighbouring user turn instead,
  so the history stays append-only (moving it into `system` would change the prompt prefix every turn, which breaks
  the prompt cache and invalidates earlier thinking blocks).
- user content: text parts -> text blocks; image_url parts -> image blocks (data: URL -> base64 source, http(s) URL
  -> url source); file parts with a PDF data URL -> document blocks. Audio and other parts are refused (ValueError).
- assistant: thinking blocks carried in the vendor field `thinking_blocks` (see below), then the text, then
  tool_calls -> tool_use blocks (arguments JSON string -> input object; invalid JSON is kept as {"arguments": raw}).
- tool messages -> tool_result blocks; consecutive ones are merged into ONE user message (parallel tool results must
  share a message), and user text that follows goes after them in the same message.
- tools -> {name, description, input_schema[, strict]}; tool_choice auto/none/required/{function} ->
  auto/none/any/tool, parallel_tool_calls=false -> disable_parallel_tool_use. Models that reject forced tool use
  (Opus 5.5+, Sonnet 5.5+, Fable/Mythos 5.1+) get "auto" instead of any/tool (documented 400 otherwise).
- stop (string or list) -> stop_sequences (whitespace-only entries dropped).
- max_tokens / max_completion_tokens -> max_tokens; when absent DEFAULT_MAX_TOKENS (16000) for non-streaming and
  DEFAULT_MAX_TOKENS_STREAM (32000) for streaming requests, clamped to the model's output ceiling. Anthropic
  recommends ~16000 / ~64000; 32000 is a compromise so a budget reservation stays sane. budget.py: its
  default reservation cap (8192) is lower than these; reserve with default_max_tokens(stream) for Anthropic.
- temperature, top_p, top_k are dropped: on API version 2026-10-21 any of them is a 400 on every model.
- "user", "metadata" and other client fields are never copied.
- A trailing assistant message (prefill) is kept for models that accept it (before Claude 4.6); newer models reject
  prefill with a 400, so the request is refused here with a clear ValueError (-> CloudError bad_request).
- response_format json_schema -> output_config.format (structured outputs).
- Prompt caching: an explicit cache_control breakpoint on the last system block, one on the last block of the message
  before the newest user turn, and top-level automatic caching (`cache_control` on the request) for the growing
  tail. That is at most 3 of the 4 allowed breakpoints. Client cache_control markers are dropped (we place our own).
  Moving markers is not an edit for the thinking history check.
- Thinking (THINKING below): the level comes from reasoning.requested() (reasoning_effort, reasoning.effort,
  chat_template_kwargs.reasoning_effort), on/off from enable_thinking / chat_template_kwargs.enable_thinking /
  reasoning.enabled, an explicit budget from reasoning.max_tokens. Current models (Claude 4.6 and later, the 5
  family) use adaptive thinking plus output_config.effort; budget_tokens is a 400 there and is used only for older
  models (4.5 and earlier, incl. Haiku 4.5). Thinking text is requested with display "summarized" (otherwise the
  default "omitted" returns empty thinking text and reasoning_content would always be empty).

Response (from_messages_response, StreamTranslator):
- text -> content; thinking text -> reasoning_content (and delta.reasoning_content while streaming);
  tool_use -> tool_calls (streaming: OpenAI tool index counts tool_use blocks only; the first delta carries id and
  name, later ones the input_json_delta pieces as function.arguments).
- stop_reason: end_turn/stop_sequence/pause_turn -> stop, max_tokens/model_context_window_exceeded -> length,
  tool_use -> tool_calls, refusal -> content_filter.
- usage (normalize_usage): prompt_tokens = input + cache read + cache write (OpenAI convention), cached_tokens,
  cache_write_tokens; message_delta usage is cumulative, so the last value wins. The final usage chunk has
  choices == [].

THINKING BLOCKS THROUGH THE OPENAI FORMAT (vendor field `thinking_blocks`):
Anthropic requires thinking blocks (with their `signature`, or `redacted_thinking` with `data`) to be passed back
unchanged in later requests, and within a tool-use turn it is mandatory. OpenAI has no place for them, so replies
carry them in a vendor field on the assistant message: message.thinking_blocks = [{"type": "thinking", "thinking":
..., "signature": ..., "position": i} | {"type": "redacted_thinking", "data": ..., "position": i}], and while
streaming in delta.thinking_blocks (one entry per finished block, sent at its content_block_stop). `position` is the
block's index in Anthropic's content array, used to put it back in the same place. A client that keeps unknown fields
on assistant messages (LiteLLM-style clients do) sends them back and the request rebuilds the blocks from that field
ONLY (never from reasoning_content, which the restorer has changed back to real values). If the client drops the
field, adaptive models continue without the earlier reasoning; budget-thinking models get no thinking config on a
tool-result turn whose assistant message lost its thinking (the API needs that turn to start with a thinking block).
The privacy layer must pass thinking_blocks through untouched (no restore in replies, no anonymising in requests):
the signature covers the exact text, which already holds the placeholders the model saw.
"""
import base64
import json
import re
import time
import uuid

import reasoning

API_VERSION = "2026-10-21"
DEFAULT_MAX_TOKENS = 16000
DEFAULT_MAX_TOKENS_STREAM = 32000
# Thinking budgets for models that still take budget_tokens (Claude 4.5 and earlier).
BUDGETS = {"minimal": 1024, "low": 2048, "medium": 8192, "high": 16384, "xhigh": 32000, "max": 48000}
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_MODEL_RE = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d{1,2})(?:[-.](\d{1,2}))?(?![\d])")
_TOOL_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


class UpstreamError(Exception):
    """An `error` event inside an Anthropic stream (e.g. overloaded_error)."""

    def __init__(self, error_type, message):
        super().__init__(f"{error_type}: {message}")
        self.error_type = error_type
        self.message = message


def model_caps(model_id):
    """What a Claude model accepts, from its id. Keys:
    thinking: "adaptive" | "budget" | None    how thinking is turned on
    default_on: bool                         thinking runs when the request has no `thinking` field
    off: "omit" | "disabled" | "disabled_le_high" | "between_tools" | "low_effort"   how to turn it off
    efforts: list of output_config.effort levels, or None (no effort parameter)
    prefill: bool                            a trailing assistant message is accepted
    forced_tool: bool                        tool_choice any/tool is accepted
    max_output: int                          the max_tokens ceiling
    Based on the per-model table of the Claude docs' thinking page (2026)."""
    mid = (model_id or "").lower()
    m = _MODEL_RE.search(mid)
    all5 = ["low", "medium", "high", "xhigh", "max"]
    legacy = {"thinking": "budget", "default_on": False, "off": "omit", "efforts": None, "prefill": True,
              "forced_tool": True, "max_output": 64000}
    if "mythos-preview" in mid:
        return {"thinking": "adaptive", "default_on": True, "off": "low_effort", "efforts": all5, "prefill": False,
                "forced_tool": True, "max_output": 128000}
    if not m:
        return legacy
    fam, major, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
    v = (major, minor)
    caps = dict(legacy)
    if fam in ("fable", "mythos") or (fam == "opus" and v >= (5, 5)):
        # Opus 5.5 and Fable/Mythos 5.1+ reject forced tool use; Fable/Mythos 5 accept it.
        caps.update(thinking="adaptive", default_on=True, off="low_effort", efforts=all5, prefill=False,
                    forced_tool=(fam != "opus" and v < (5, 1)), max_output=128000)
    elif fam == "opus" and v >= (5, 0):
        caps.update(thinking="adaptive", default_on=True, off="disabled_le_high", efforts=all5, prefill=False,
                    forced_tool=True, max_output=128000)
    elif fam == "sonnet" and v >= (5, 6):              # always thinks: neither "disabled" nor "between_tools"
        caps.update(thinking="adaptive", default_on=True, off="low_effort", efforts=all5, prefill=False,
                    forced_tool=False, max_output=128000)
    elif fam == "sonnet" and v >= (5, 5):
        caps.update(thinking="adaptive", default_on=True, off="between_tools", efforts=all5, prefill=False,
                    forced_tool=False, max_output=128000)
    elif fam == "sonnet" and v >= (5, 0):
        caps.update(thinking="adaptive", default_on=True, off="disabled", efforts=all5, prefill=False,
                    forced_tool=True, max_output=128000)
    elif fam == "haiku" and v >= (5, 0):
        caps.update(thinking="adaptive", default_on=True, off="disabled_le_high", efforts=all5, prefill=False,
                    forced_tool=True, max_output=128000)
    elif fam in ("opus", "sonnet") and v >= (4, 6):
        caps.update(thinking="adaptive", default_on=False, off="omit", prefill=False, forced_tool=True,
                    efforts=all5 if v >= (4, 7) else ["low", "medium", "high", "max"], max_output=128000)
    elif fam == "opus" and v == (4, 5):
        caps.update(efforts=["low", "medium", "high"])
    elif fam == "opus" and v < (4, 5):
        caps.update(max_output=32000)
    return caps


def default_max_tokens(stream):
    """The max_tokens sent when the client gives none (see module docstring)."""
    return DEFAULT_MAX_TOKENS_STREAM if stream else DEFAULT_MAX_TOKENS


# ---------------------------------------------------------------- request translation

def _text_of(content):
    """Plain text of an OpenAI content value (string or list of parts)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") in
                       ("text", "input_text", "output_text"))
    return str(content)


def _data_url(url):
    """(media_type, base64 data) from a data: URL, or raise ValueError."""
    head, sep, data = url.partition(",")
    if not sep or not head.startswith("data:") or ";base64" not in head:
        raise ValueError("only base64 data: URLs are supported for inline images and files")
    media = head[5:].split(";")[0].strip().lower() or "application/octet-stream"
    data = "".join(data.split())
    try:
        base64.b64decode(data[:64] + "=" * (-len(data[:64]) % 4), validate=False)
    except (ValueError, TypeError):
        raise ValueError("invalid base64 in data: URL")
    return media, data


def _image_block(part):
    iu = part.get("image_url")
    url = iu.get("url") if isinstance(iu, dict) else iu
    if not isinstance(url, str) or not url:
        raise ValueError("image_url part without a url")
    if url.startswith("data:"):
        media, data = _data_url(url)
        if media == "image/jpg":
            media = "image/jpeg"
        if media not in _IMAGE_TYPES:
            raise ValueError(f"image type {media} is not supported by Claude (jpeg, png, gif, webp)")
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    if url.startswith(("https://", "http://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    raise ValueError("image_url must be a data: URL or an http(s) URL")


def _content_blocks(content, allow_files=True):
    """Anthropic content blocks for OpenAI user/tool content (string or parts). Empty text is skipped."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    if not isinstance(content, list):
        return [{"type": "text", "text": str(content)}]
    out = []
    for part in content:
        if isinstance(part, str):
            if part.strip():
                out.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        t = part.get("type")
        if t in ("text", "input_text", "output_text"):
            if (part.get("text") or "").strip():
                out.append({"type": "text", "text": part["text"]})
        elif t == "image_url":
            out.append(_image_block(part))
        elif t == "file" and allow_files:
            f = part.get("file") or {}
            fd = f.get("file_data")
            if not isinstance(fd, str) or not fd.startswith("data:"):
                raise ValueError("file parts need inline file_data (data: URL)")
            media, data = _data_url(fd)
            if media != "application/pdf":
                raise ValueError(f"file type {media} is not supported (PDF only)")
            out.append({"type": "document", "source": {"type": "base64", "media_type": media, "data": data}})
        else:
            raise ValueError(f"content part type {t!r} is not supported for Claude")
    return out


def _tool_id(tid):
    """Anthropic tool ids must match ^[a-zA-Z0-9_-]+$; map anything else deterministically."""
    tid = str(tid or "")
    clean = _TOOL_ID_RE.sub("_", tid)[:64]
    return clean or "call_0"


def _tool_use_blocks(tool_calls):
    out = []
    for i, tc in enumerate(tool_calls or []):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, dict):
            inp = args
        else:
            try:
                inp = json.loads(args) if isinstance(args, str) and args.strip() else {}
            except ValueError:
                inp = {"arguments": args}
            if not isinstance(inp, dict):
                inp = {"arguments": inp}
        out.append({"type": "tool_use", "id": _tool_id(tc.get("id") or f"call_{i}"), "name": fn.get("name") or "",
                    "input": inp})
    return out


def _thinking_from_field(blocks):
    """(position, block) pairs from a message's thinking_blocks vendor field, cleaned for the API."""
    out = []
    for i, b in enumerate(blocks or []):
        if not isinstance(b, dict):
            continue
        pos = b.get("position") if isinstance(b.get("position"), int) else i
        if b.get("type") == "thinking" and isinstance(b.get("signature"), str):
            out.append((pos, {"type": "thinking", "thinking": b.get("thinking") or "",
                              "signature": b["signature"]}))
        elif b.get("type") == "redacted_thinking" and isinstance(b.get("data"), str):
            out.append((pos, {"type": "redacted_thinking", "data": b["data"]}))
    return out


def _assistant_blocks(m):
    rest = []
    text = _text_of(m.get("content"))
    if text.strip():
        rest.append({"type": "text", "text": text})
    rest.extend(_tool_use_blocks(m.get("tool_calls")))
    blocks = list(rest)
    for pos, tb in sorted(_thinking_from_field(m.get("thinking_blocks")), key=lambda x: x[0]):
        blocks.insert(min(max(pos, 0), len(blocks)), tb)
    return blocks


def _tool_result_block(m):
    block = {"type": "tool_result", "tool_use_id": _tool_id(m.get("tool_call_id"))}
    c = m.get("content")
    if isinstance(c, list):
        parts = _content_blocks(c, allow_files=False)
        if parts:
            block["content"] = parts
    elif c is not None and str(c) != "":
        block["content"] = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
    if m.get("is_error"):
        block["is_error"] = True
    return block


def _convert_messages(messages):
    """(system_blocks, anthropic_messages) from OpenAI messages."""
    system, out = [], []
    seen_other = False

    def push(role, blocks):
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            prev = out[-1]["content"]
            if role == "user" and any(b["type"] == "tool_result" for b in blocks) \
                    and any(b["type"] != "tool_result" for b in prev):
                # tool_result blocks must come first in a user message: put new results before earlier text
                n = next(i for i, b in enumerate(prev) if b["type"] != "tool_result")
                results = [b for b in blocks if b["type"] == "tool_result"]
                others = [b for b in blocks if b["type"] != "tool_result"]
                out[-1]["content"] = prev[:n] + results + prev[n:] + others
            else:
                prev.extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            text = _text_of(m.get("content"))
            if not text.strip():
                continue
            if not seen_other:
                system.append({"type": "text", "text": text})
            else:
                push("user", [{"type": "text", "text": "System note: " + text}])
            continue
        seen_other = True
        if role == "user":
            push("user", _content_blocks(m.get("content")))
        elif role == "assistant":
            push("assistant", _assistant_blocks(m))
        elif role in ("tool", "function"):
            if role == "function":
                m = {"tool_call_id": m.get("name"), "content": m.get("content")}
            push("user", [_tool_result_block(m)])
        else:
            raise ValueError(f"message role {role!r} is not supported")
    return system, out


def _tool_choice(body, caps, has_tools):
    tc = body.get("tool_choice")
    parallel_off = body.get("parallel_tool_calls") is False
    if not has_tools:
        return None, False
    choice = None
    forced = False
    if tc in (None, "auto"):
        choice = {"type": "auto"}
    elif tc == "none":
        choice = {"type": "none"}
    elif tc == "required":
        choice, forced = {"type": "any"}, True
    elif isinstance(tc, dict) and tc.get("type") == "function":
        name = (tc.get("function") or {}).get("name") or tc.get("name")
        choice, forced = ({"type": "tool", "name": name}, True) if name else ({"type": "auto"}, False)
    else:
        choice = {"type": "auto"}
    if forced and not caps["forced_tool"]:
        choice, forced = {"type": "auto"}, False   # 400 on this model; the prompt has to steer instead
    if parallel_off and choice["type"] != "none":
        choice["disable_parallel_tool_use"] = True
    if choice == {"type": "auto"} and tc is None:
        return None, False
    return choice, forced


def _thinking_requested(body):
    """(state, level, budget): state is "on", "off" or None (not asked)."""
    level = reasoning.requested(body)
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    r = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
    budget = r.get("max_tokens") if isinstance(r.get("max_tokens"), int) else None
    flags = [body.get("enable_thinking"), ctk.get("enable_thinking"), r.get("enabled")]
    if level and level.lower() in reasoning.OFF or False in flags:
        return "off", None, None
    if level or True in flags or budget:
        return "on", (level.lower() if level else None), budget
    return None, None, None


def _apply_thinking(req, body, caps, forced_tool, tool_turn_lost_thinking):
    state, level, budget = _thinking_requested(body)
    if caps["thinking"] == "adaptive":
        if state == "off":
            if caps["off"] == "disabled" or caps["off"] == "disabled_le_high":
                req["thinking"] = {"type": "disabled"}
            elif caps["off"] == "between_tools":
                req["thinking"] = {"type": "between_tools"}
            elif caps["off"] == "low_effort":
                req["output_config"] = dict(req.get("output_config") or {}, effort="low")
            return
        if state == "on" or caps["default_on"]:
            req["thinking"] = {"type": "adaptive", "display": "summarized"}
            if level and caps["efforts"]:
                req["output_config"] = dict(req.get("output_config") or {},
                                            effort=reasoning.nearest(level, caps["efforts"]))
        return
    # budget thinking (Claude 4.5 and earlier)
    if state != "on" or forced_tool or tool_turn_lost_thinking:
        return
    b = budget or BUDGETS.get(reasoning.nearest(level, list(BUDGETS)) if level else "medium", BUDGETS["medium"])
    b = min(b, req["max_tokens"] - 1024)
    if b < 1024:
        return
    req["thinking"] = {"type": "enabled", "budget_tokens": b}
    if level and caps["efforts"]:
        req["output_config"] = dict(req.get("output_config") or {}, effort=reasoning.nearest(level, caps["efforts"]))


def _last_cacheable(blocks):
    for b in reversed(blocks):
        if b.get("type") not in ("thinking", "redacted_thinking") and not (b.get("type") == "text"
                                                                           and not b.get("text", "").strip()):
            return b
    return None


def _strip_cache_control(obj):
    if isinstance(obj, dict):
        obj.pop("cache_control", None)
        for v in obj.values():
            _strip_cache_control(v)
    elif isinstance(obj, list):
        for v in obj:
            _strip_cache_control(v)


def to_messages_request(openai_body, model_id, stream=False):
    """A Messages API request body from an OpenAI chat request (see the module docstring). Never mutates the input.
    Raises ValueError for requests that can't be translated (caller: CloudError bad_request)."""
    body = json.loads(json.dumps(openai_body or {}))
    caps = model_caps(model_id)
    system, msgs = _convert_messages(body.get("messages"))
    _strip_cache_control(msgs)
    if not msgs:
        raise ValueError("the request has no user or assistant messages")
    if msgs[0]["role"] != "user":
        raise ValueError("the first non-system message must be from the user")
    last = msgs[-1]
    if last["role"] == "assistant":
        if any(b["type"] == "tool_use" for b in last["content"]):
            raise ValueError("the last assistant message has tool calls without tool results")
        if not caps["prefill"]:
            raise ValueError(f"{model_id} does not accept a prefilled assistant message at the end of the request")
        # Anthropic rejects a final assistant text that ends in whitespace.
        for b in reversed(last["content"]):
            if b["type"] == "text":
                b["text"] = b["text"].rstrip()
                break
    mt = body.get("max_completion_tokens") or body.get("max_tokens")
    try:
        mt = int(mt) if mt else default_max_tokens(stream)
    except (TypeError, ValueError):
        mt = default_max_tokens(stream)
    req = {"model": model_id, "max_tokens": max(1, min(mt, caps["max_output"])), "messages": msgs}
    if system:
        req["system"] = system
    tools = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else None
        if not fn:
            continue
        tool = {"name": fn.get("name") or "", "input_schema": fn.get("parameters") or {"type": "object",
                                                                                     "properties": {}}}
        if fn.get("description"):
            tool["description"] = fn["description"]
        if fn.get("strict") is True:
            tool["strict"] = True
        tools.append(tool)
    _strip_cache_control(tools)
    if tools:
        req["tools"] = tools
    choice, forced = _tool_choice(body, caps, bool(tools))
    if choice:
        req["tool_choice"] = choice
    stop = body.get("stop")
    stops = [stop] if isinstance(stop, str) else (stop if isinstance(stop, list) else [])
    stops = [s for s in stops if isinstance(s, str) and s.strip()]
    if stops:
        req["stop_sequences"] = stops
    rf = body.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_schema":
        schema = (rf.get("json_schema") or {}).get("schema")
        if isinstance(schema, dict):
            req["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
    if stream:
        req["stream"] = True
    # Did the current tool-use turn lose its thinking blocks (client dropped the vendor field)?
    lost = False
    if last["role"] == "user" and any(b["type"] == "tool_result" for b in last["content"]) and len(msgs) >= 2:
        prev = msgs[-2]
        lost = prev["role"] == "assistant" and not any(b["type"] in ("thinking", "redacted_thinking")
                                                       for b in prev["content"])
    _apply_thinking(req, body, caps, forced, lost)
    # Prompt caching: system breakpoint, the message before the newest user turn, automatic caching for the tail.
    if system:
        system[-1]["cache_control"] = {"type": "ephemeral"}
    user_idx = [i for i, m in enumerate(msgs) if m["role"] == "user"]
    if user_idx and user_idx[-1] > 0:
        target = _last_cacheable(msgs[user_idx[-1] - 1]["content"])
        if target is not None:
            target["cache_control"] = {"type": "ephemeral"}
    req["cache_control"] = {"type": "ephemeral"}
    return req


# ---------------------------------------------------------------- response translation

_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop", "max_tokens": "length",
           "model_context_window_exceeded": "length", "tool_use": "tool_calls", "refusal": "content_filter"}


def finish_reason(stop_reason):
    return _FINISH.get(stop_reason, "stop") if stop_reason else None


def normalize_usage(u):
    """The proxy's usage shape (see cloud.py) from an Anthropic usage object."""
    u = u if isinstance(u, dict) else {}
    inp = int(u.get("input_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    cw = int(u.get("cache_creation_input_tokens") or 0)
    return {"prompt_tokens": inp + cr + cw, "completion_tokens": int(u.get("output_tokens") or 0),
            "cached_tokens": cr, "cache_write_tokens": cw, "reasoning_tokens": None, "cost_usd": None}


def openai_usage(norm):
    """An OpenAI-format usage object from the normalised shape."""
    return {"prompt_tokens": norm["prompt_tokens"], "completion_tokens": norm["completion_tokens"],
            "total_tokens": norm["prompt_tokens"] + norm["completion_tokens"],
            "prompt_tokens_details": {"cached_tokens": norm["cached_tokens"],
                                      "cache_write_tokens": norm["cache_write_tokens"]}}


def from_messages_response(resp_json, model_name):
    """An OpenAI chat.completion dict from a Messages API response."""
    r = resp_json or {}
    texts, thinking, blocks, calls = [], [], [], []
    for i, b in enumerate(r.get("content") or []):
        t = b.get("type")
        if t == "text":
            texts.append(b.get("text") or "")
        elif t == "thinking":
            if b.get("thinking"):
                thinking.append(b["thinking"])
            blocks.append({"type": "thinking", "thinking": b.get("thinking") or "",
                           "signature": b.get("signature") or "", "position": i})
        elif t == "redacted_thinking":
            blocks.append({"type": "redacted_thinking", "data": b.get("data") or "", "position": i})
        elif t == "tool_use":
            calls.append({"id": b.get("id"), "type": "function",
                          "function": {"name": b.get("name"),
                                       "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}})
    msg = {"role": "assistant", "content": "".join(texts) if (texts or not calls) else None}
    if thinking:
        msg["reasoning_content"] = "\n\n".join(thinking)
    if blocks:
        msg["thinking_blocks"] = blocks
    if calls:
        msg["tool_calls"] = calls
    norm = normalize_usage(r.get("usage"))
    return {"id": "chatcmpl-" + str(r.get("id") or uuid.uuid4().hex), "object": "chat.completion",
            "created": int(time.time()), "model": model_name,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason(r.get("stop_reason")),
                         "logprobs": None}],
            "usage": openai_usage(norm)}


class StreamTranslator:
    """Turns Anthropic SSE events into OpenAI chat.completion.chunk dicts, one call per event.

    event(event_type, data) returns a (possibly empty) list of chunks. `usage` is the normalised usage so far.
    A final usage chunk (choices == []) is produced at message_stop unless emit_usage=False. Raises UpstreamError
    on an `error` event. Unknown events and `ping` are ignored. Not thread-safe (one per stream)."""

    def __init__(self, model_name, emit_usage=True):
        self.model = model_name
        self.emit_usage = emit_usage
        self.id = "chatcmpl-" + uuid.uuid4().hex
        self.created = int(time.time())
        self.usage = normalize_usage({})
        self.finish_reason = None
        self.thinking_blocks = []      # finished thinking/redacted blocks, with position
        self._raw_usage = {}
        self._blocks = {}              # anthropic index -> {"type", "tool_index", "thinking", "signature"}
        self._tools = 0
        self._started = False

    def _chunk(self, delta, finish=None):
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}]}

    def _update_usage(self, u):
        if isinstance(u, dict):
            for k, v in u.items():
                if v is not None:
                    self._raw_usage[k] = v   # cumulative values: the last one wins
            self.usage = normalize_usage(self._raw_usage)

    def event(self, event_type, data):
        data = data if isinstance(data, dict) else {}
        et = event_type or data.get("type")
        if et == "error":
            err = data.get("error") or {}
            raise UpstreamError(str(err.get("type") or "error"), str(err.get("message") or ""))
        if et == "message_start":
            msg = data.get("message") or {}
            if msg.get("id"):
                self.id = "chatcmpl-" + str(msg["id"])
            self._update_usage(msg.get("usage"))
            if self._started:
                return []
            self._started = True
            return [self._chunk({"role": "assistant", "content": ""})]
        if et == "content_block_start":
            idx = data.get("index")
            cb = data.get("content_block") or {}
            t = cb.get("type")
            info = {"type": t, "thinking": [], "signature": cb.get("signature") or ""}
            self._blocks[idx] = info
            if t == "tool_use":
                info["tool_index"] = self._tools
                self._tools += 1
                return [self._chunk({"tool_calls": [{"index": info["tool_index"], "id": cb.get("id"),
                                                     "type": "function",
                                                     "function": {"name": cb.get("name"), "arguments": ""}}]})]
            if t == "text" and cb.get("text"):
                return [self._chunk({"content": cb["text"]})]
            if t == "thinking" and cb.get("thinking"):
                info["thinking"].append(cb["thinking"])
                return [self._chunk({"reasoning_content": cb["thinking"]})]
            if t == "redacted_thinking":
                info["data"] = cb.get("data") or ""
            return []
        if et == "content_block_delta":
            info = self._blocks.get(data.get("index")) or {}
            d = data.get("delta") or {}
            dt = d.get("type")
            if dt == "text_delta" and d.get("text"):
                return [self._chunk({"content": d["text"]})]
            if dt == "thinking_delta" and d.get("thinking"):
                info.setdefault("thinking", []).append(d["thinking"])
                return [self._chunk({"reasoning_content": d["thinking"]})]
            if dt == "signature_delta":
                info["signature"] = info.get("signature", "") + (d.get("signature") or "")
                return []
            if dt == "input_json_delta" and d.get("partial_json") and "tool_index" in info:
                return [self._chunk({"tool_calls": [{"index": info["tool_index"],
                                                     "function": {"arguments": d["partial_json"]}}]})]
            return []
        if et == "content_block_stop":
            idx = data.get("index")
            info = self._blocks.get(idx) or {}
            block = None
            if info.get("type") == "thinking":
                block = {"type": "thinking", "thinking": "".join(info.get("thinking") or []),
                         "signature": info.get("signature") or "", "position": idx}
            elif info.get("type") == "redacted_thinking":
                block = {"type": "redacted_thinking", "data": info.get("data") or "", "position": idx}
            if block is not None:
                self.thinking_blocks.append(block)
                return [self._chunk({"thinking_blocks": [block]})]
            return []
        if et == "message_delta":
            self._update_usage(data.get("usage"))
            sr = (data.get("delta") or {}).get("stop_reason")
            if sr:
                self.finish_reason = finish_reason(sr)
                return [self._chunk({}, self.finish_reason)]
            return []
        if et == "message_stop":
            if not self.emit_usage:
                return []
            return [self.usage_chunk()]
        return []   # ping and unknown event types

    def usage_chunk(self):
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model,
                "choices": [], "usage": openai_usage(self.usage)}
