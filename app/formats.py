"""Cloud models for programs that speak Anthropic's Messages API (/v1/messages) or OpenAI's Responses API (/v1/responses).

Everything behind this module knows one format, the OpenAI chat format. A request in another one is translated into it
BEFORE anything is checked (to_chat), and the answer is translated back after the real values were put in (reply_for). So
there is one list of fields that may leave (outgoing.py), one privacy check and one budget for all formats, and no second
way to a provider that would need every check again.

to_chat copies only what it knows. What it leaves out can't leave the house. What would change the meaning if it were left
out (an unknown kind of block or item) becomes a part of the kind "unsupported", which outgoing.py doesn't know either: the
request stays local. What this proxy can't do at all, like going on from a reply that only a provider has stored, raises
Refused: a 400 with the reason.

Thinking. Claude's signed thinking blocks have to go back to it exactly as they came, with the placeholders it saw, but the
person reads them with the real values. So the block as it came travels in the field that programs return unread:
`signature` (Messages) or `encrypted_content` (Responses), see _pack. On the way back outgoing.py lets it through only if
this proxy received that very block in this conversation; anything else in the field is dropped.

Standard library only. Nothing here changes the caller's request.
"""
import base64
import json
import time
import uuid

CHAT, MESSAGES, RESPONSES = "/v1/chat/completions", "/v1/messages", "/v1/responses"
_UNSUPPORTED = {"type": "unsupported"}
_MARK = "llmproxy1."
# Claude Code begins its system prompt with a line for Anthropic's accounting. It names the installation and differs with each
# request, so it would also make every turn look like a new conversation.
_ACCOUNTING = "x-anthropic-billing-header"
_FINISH = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "function_call": "tool_use", "content_filter": "refusal"}
_ANTHROPIC_ERRORS = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error",
                     413: "request_too_large", 429: "rate_limit_error", 503: "overloaded_error"}


class Refused(ValueError):
    """The request can't be served in this format. The text never repeats what the client wrote."""


def format_of(path):
    """The address of the format, or None when cloud models don't speak it."""
    path = (path or "").rstrip("/")
    return path if path in (CHAT, MESSAGES, RESPONSES) else None


# ---------------------------------------------------------------- thinking blocks on their way through a client

def _pack(field, blocks):
    return _MARK + base64.b64encode(json.dumps([field, blocks], ensure_ascii=False).encode("utf-8", "surrogatepass")).decode()


def _unpack(text):
    """(field, blocks) of a _pack, or None. It comes from a client: outgoing.py decides if a block is really ours."""
    if not isinstance(text, str) or not text.startswith(_MARK):
        return None
    try:
        field, blocks = json.loads(base64.b64decode(text[len(_MARK):], validate=True).decode("utf-8", "surrogatepass"))
    except (ValueError, TypeError, RecursionError):
        return None
    if field in ("thinking_blocks", "reasoning_details") and isinstance(blocks, list) and all(isinstance(b, dict) for b in blocks):
        return field, blocks
    return None


def _return_thinking(message, sealed, text):
    """Put what a client sent back of a model's thinking into its chat message."""
    known = _unpack(sealed)
    if known:
        message.setdefault(known[0], []).extend(known[1])
    elif not sealed and isinstance(text, str) and text:       # of a model that doesn't sign (DeepSeek wants it back)
        message["reasoning_content"] = message.get("reasoning_content", "") + text


# ---------------------------------------------------------------- requests

def _copy(body, names):
    return {new: body[old] for old, new in names.items() if body.get(old) is not None}


def _function(name, description, parameters, strict=None):
    fn = {"name": name, "parameters": parameters if isinstance(parameters, dict) else {"type": "object", "properties": {}}}
    if isinstance(description, str):
        fn["description"] = description
    if isinstance(strict, bool):
        fn["strict"] = strict
    return {"type": "function", "function": fn}


def _call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _file(data, name):
    return {"type": "file", "file": {"file_data": data, "filename": name if isinstance(name, str) and name else "document.pdf"}}


def to_chat(path, body):
    """The request in the chat format; the same object if it is in it already, or in a format nobody here translates."""
    translate = {MESSAGES: _from_messages, RESPONSES: _from_responses}.get(format_of(path))
    try:
        return translate(body) if translate else body
    except (TypeError, AttributeError, KeyError):
        raise Refused("A part of the request has the wrong type, like a number where a text belongs.") from None


def _source(block):
    """An Anthropic picture or document -> a chat part."""
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    kind, media, data = src.get("type"), src.get("media_type"), src.get("data")
    if block["type"] == "image":
        if kind == "base64" and isinstance(media, str) and isinstance(data, str):
            return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{data}"}}
        if kind == "url" and isinstance(src.get("url"), str):
            return {"type": "image_url", "image_url": {"url": src["url"]}}
        return dict(_UNSUPPORTED)
    if kind == "base64" and media == "application/pdf" and isinstance(data, str):
        return _file("data:application/pdf;base64," + data, block.get("title"))
    if kind == "text" and isinstance(data, str):
        about = [block[k] for k in ("title", "context") if isinstance(block.get(k), str) and block[k]]
        return {"type": "text", "text": "\n".join(about + [data])}
    return dict(_UNSUPPORTED)


def _blocks(content):
    """Anthropic content as a list of blocks."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if content is None:
        return []
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise Refused("'content' must be a text or a list of blocks.")
    return content


def _parts(content):
    """What a person or a tool said, as chat content: a text if it is only one, else parts."""
    if isinstance(content, str):
        return content
    out = []
    for b in _blocks(content):
        kind = b.get("type")
        if kind == "text":
            out.append({"type": "text", "text": b.get("text") or ""})
        elif kind in ("image", "document"):
            out.append(_source(b))
        else:
            out.append(dict(_UNSUPPORTED))
    return out[0]["text"] if len(out) == 1 and out[0]["type"] == "text" else out


def _from_messages(body):
    out = _copy(body, {k: k for k in ("model", "stream", "max_tokens", "temperature", "top_p", "top_k")})
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"]
    messages = []
    system = [b.get("text") for b in _blocks(body.get("system")) if isinstance(b.get("text"), str) and not b["text"].startswith(_ACCOUNTING)]
    if system:
        messages.append({"role": "system", "content": "\n\n".join(system)})
    given = body.get("messages")
    if not isinstance(given, list):
        raise Refused("'messages' is missing: a list of {role, content}.")
    for m in given:
        if not isinstance(m, dict):
            raise Refused("'messages' must be a list of objects.")
        if m.get("role") == "assistant":
            messages.append(_said(m))
            continue
        rest = []
        for b in _blocks(m.get("content")):
            if b.get("type") != "tool_result":
                rest.append(b)
                continue
            result = {"role": "tool", "tool_call_id": b.get("tool_use_id"), "content": _parts(b.get("content")) or ""}
            if b.get("is_error") is True:
                result["is_error"] = True
            messages.append(result)
        if rest or not m.get("content"):
            messages.append({"role": m.get("role"), "content": _parts(rest)})
    out["messages"] = messages
    tools = [_function(t.get("name"), t.get("description"), t.get("input_schema"), t.get("strict"))
             for t in body.get("tools") or [] if isinstance(t, dict) and t.get("type", "custom") == "custom"]
    if tools:
        out["tools"] = tools
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind == "tool":
            out["tool_choice"] = {"type": "function", "function": {"name": choice.get("name")}}
        elif kind in ("auto", "any", "none"):
            out["tool_choice"] = "required" if kind == "any" else kind
        if choice.get("disable_parallel_tool_use") is True:
            out["parallel_tool_calls"] = False
    think, config = body.get("thinking"), body.get("output_config")
    think, config = think if isinstance(think, dict) else {}, config if isinstance(config, dict) else {}
    if think.get("type") == "disabled":
        out["reasoning"] = {"enabled": False}
    elif isinstance(config.get("effort"), str):
        out["reasoning_effort"] = config["effort"]
    elif think.get("type") == "enabled" and isinstance(think.get("budget_tokens"), int):
        out["reasoning"] = {"max_tokens": think["budget_tokens"]}
    elif think.get("type") in ("enabled", "adaptive"):
        out["reasoning"] = {"enabled": True}
    fmt = config.get("format") or body.get("output_format")
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        out["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": fmt.get("schema")}}
    return out


def _said(m):
    """An assistant's message in Anthropic's format -> a chat message."""
    out, texts, calls = {"role": "assistant"}, [], []
    for b in _blocks(m.get("content")):
        kind = b.get("type")
        if kind == "text":
            texts.append(b.get("text") or "")
        elif kind == "tool_use":
            calls.append(_call(b.get("id"), b.get("name"), json.dumps(b.get("input") or {}, ensure_ascii=False)))
        elif kind == "thinking":
            _return_thinking(out, b.get("signature"), b.get("thinking"))
        elif kind == "redacted_thinking":
            _return_thinking(out, b.get("data") or "-", None)
        else:
            out["content"] = [dict(_UNSUPPORTED)]
            return out
    out["content"] = "".join(texts) if texts or not calls else None
    if calls:
        out["tool_calls"] = calls
    return out


def _input_parts(content):
    """The content of an item of the Responses format as chat content."""
    if content is None or isinstance(content, str):
        return content or ""
    if not isinstance(content, list) or not all(isinstance(p, dict) for p in content):
        raise Refused("The content of an item in 'input' must be a text or a list of parts.")
    out = []
    for p in content:
        kind = p.get("type")
        if kind in ("input_text", "output_text", "text", "summary_text"):
            out.append({"type": "text", "text": p.get("text") or ""})
        elif kind == "refusal":
            out.append({"type": "text", "text": p.get("refusal") or ""})
        elif kind == "input_image" and isinstance(p.get("image_url"), str):
            out.append({"type": "image_url", "image_url": dict({"url": p["image_url"]}, **_copy(p, {"detail": "detail"}))})
        elif kind == "input_file" and isinstance(p.get("file_data"), str):
            out.append(_file(p["file_data"], p.get("filename")))
        else:
            out.append(dict(_UNSUPPORTED))
    return out[0]["text"] if len(out) == 1 and out[0]["type"] == "text" else out


def _from_responses(body):
    for k, why in (("previous_response_id", "This proxy keeps no replies. Send the whole conversation in 'input' instead of 'previous_response_id'."),
                   ("conversation", "This proxy keeps no conversations. Send the whole conversation in 'input' instead of 'conversation'."),
                   ("prompt", "Stored prompts are not supported for cloud models here. Send the text in 'instructions' and 'input'."),
                   ("background", "'background' is not supported for cloud models here: this proxy keeps no replies.")):
        if body.get(k):
            raise Refused(why)
    out = _copy(body, {"model": "model", "stream": "stream", "max_output_tokens": "max_tokens", "temperature": "temperature",
                       "top_p": "top_p", "parallel_tool_calls": "parallel_tool_calls", "service_tier": "service_tier"})
    messages = []
    if isinstance(body.get("instructions"), str) and body["instructions"]:
        messages.append({"role": "system", "content": body["instructions"]})
    given = body.get("input")
    if isinstance(given, str):
        given = [{"role": "user", "content": given}]
    if not isinstance(given, list) or not all(isinstance(x, dict) for x in given):
        raise Refused("'input' must be a text or a list of items.")
    mine = None                              # the assistant's message that is being put together from several items

    def assistant():
        nonlocal mine
        if mine is None:
            mine = {"role": "assistant", "content": None}
            messages.append(mine)
        return mine

    for x in given:
        kind = x.get("type") or "message"
        if kind == "message" and x.get("role") == "assistant":
            said = _input_parts(x.get("content"))
            if not isinstance(said, str):
                said = said if any(p["type"] != "text" for p in said) else "".join(p["text"] for p in said)
            m = assistant()
            m["content"] = said if not m["content"] else m["content"] + said if isinstance(said, str) and isinstance(m["content"], str) else [dict(_UNSUPPORTED)]
        elif kind in ("function_call", "custom_tool_call"):
            args = x.get("arguments") if kind == "function_call" else json.dumps({"input": x.get("input") or ""}, ensure_ascii=False)
            assistant().setdefault("tool_calls", []).append(_call(x.get("call_id"), x.get("name"), args or "{}"))
        elif kind == "reasoning":
            text = _input_parts(x.get("summary") or x.get("content"))
            _return_thinking(assistant(), x.get("encrypted_content"), text if isinstance(text, str) else "\n\n".join(p.get("text") or "" for p in text))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            mine = None
            messages.append({"role": "tool", "tool_call_id": x.get("call_id"), "content": _input_parts(x.get("output"))})
        elif kind == "message":
            mine = None
            messages.append({"role": x.get("role"), "content": _input_parts(x.get("content"))})
        elif kind == "item_reference":
            raise Refused("This proxy keeps no replies. Send the items themselves in 'input' instead of 'item_reference'.")
        else:
            mine = None
            messages.append({"role": "user", "content": [dict(_UNSUPPORTED)]})
    # Thinking that nothing follows says nothing to a provider.
    out["messages"] = [m for m in messages if m["role"] != "assistant" or m["content"] is not None or m.get("tool_calls")]
    tools = []
    for t in body.get("tools") or []:
        if isinstance(t, dict) and t.get("type") == "function":
            tools.append(_function(t.get("name"), t.get("description"), t.get("parameters"), t.get("strict")))
        elif isinstance(t, dict) and t.get("type") == "custom":        # a tool that takes a plain text (Codex: apply_patch)
            rule = t["format"].get("definition") if isinstance(t.get("format"), dict) else None
            about = [s for s in (t.get("description"), "The input must follow this grammar:\n" + rule if isinstance(rule, str) else None) if isinstance(s, str)]
            tools.append(_function(t.get("name"), "\n\n".join(about), {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}))
    if tools:
        out["tools"] = tools
    choice = body.get("tool_choice")
    if isinstance(choice, str):
        out["tool_choice"] = choice
    elif isinstance(choice, dict) and choice.get("type") in ("function", "custom"):
        out["tool_choice"] = {"type": "function", "function": {"name": choice.get("name")}}
    if isinstance(body.get("reasoning"), dict) and isinstance(body["reasoning"].get("effort"), str):
        out["reasoning_effort"] = body["reasoning"]["effort"]
    text = body.get("text") if isinstance(body.get("text"), dict) else {}
    if isinstance(text.get("verbosity"), str):
        out["verbosity"] = text["verbosity"]
    fmt = text.get("format") if isinstance(text.get("format"), dict) else {}
    if fmt.get("type") == "json_schema":
        out["response_format"] = {"type": "json_schema", "json_schema": _copy(fmt, {k: k for k in ("name", "description", "schema", "strict")})}
    elif fmt.get("type") == "json_object":
        out["response_format"] = {"type": "json_object"}
    return out


# ---------------------------------------------------------------- answers

def _new(prefix):
    return prefix + uuid.uuid4().hex[:24]


def _line(event):
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()


def _anthropic_error(message, etype):
    return {"type": "error", "error": {"type": etype, "message": message}}


def error_in_stream(path, status, message, etype, code):
    """How a stream that has already begun says that it failed, as bytes."""
    kind = format_of(path)
    if kind == MESSAGES:
        return _line(_anthropic_error(message, _ANTHROPIC_ERRORS.get(status, "api_error")))
    if kind == RESPONSES:
        return _line({"type": "error", "code": code, "message": message, "param": None, "sequence_number": 0})
    return f"data: {json.dumps({'error': {'message': message, 'type': etype, 'code': code}})}\n\ndata: [DONE]\n\n".encode()


def reply_for(path, body, model):
    """What turns an answer in the chat format into the one this client expects. body: the client's own request."""
    kind = format_of(path)
    return _Messages(model) if kind == MESSAGES else _Responses(model, body) if kind == RESPONSES else _Chat()


class _Chat:
    """The chat format itself: everything stays as it is."""

    def whole(self, obj, usage=None):
        return obj

    def chunk(self, ev):
        return b"data: " + json.dumps(ev).encode() + b"\n\n"

    def end(self, usage=None):
        return b"data: [DONE]\n\n"

    def failed(self, message):
        err = {"error": {"message": message, "type": "upstream_interrupted"}}
        return b"data: " + json.dumps(err).encode() + b"\n\n" + self.end()


class _Pieces:
    """An answer as a row of pieces, one after the other: thinking, text, calls of tools. The two formats differ from chat in
    that a piece has a beginning and an end, and nothing can be added to one that has ended.

    restore.py may hold back the last letters of a piece until the next one begins, and then sends both in one chunk. So
    the piece that is open gets its text first, and the next one begins only when it has text of its own."""

    def __init__(self, model):
        self.model, self.id = model, uuid.uuid4().hex[:24]
        self.open = None                    # ("thinking" | "text" | "tool", number of the tool)
        self.calls, self.begun = {}, set()  # number -> [id, name]; those that have begun
        self.sealed, self.details = [], []  # signed blocks that came since the last piece ended
        self.finish = self.note = None
        self.started = False

    # ---- what a format has to say
    def start(self):
        return b""

    def begin(self, kind, call=None):
        return b""

    def add(self, kind, text):
        return b""

    def stop(self, kind, seal=None):
        return b""

    def hidden(self, block):                # thinking the provider keeps to itself
        return b""

    # ---- the row
    def _seals(self):
        """The blocks that came with the open piece: (the seal for it, what stands for itself)."""
        seal, alone = None, []
        for b in self.sealed:
            if b.get("type") == "thinking" and seal is None and self.open and self.open[0] == "thinking":
                seal = _pack("thinking_blocks", [b])
            else:
                alone.append(b)
        if self.details and seal is None and self.open and self.open[0] == "thinking":
            seal, self.details = _pack("reasoning_details", self.details), []
        self.sealed = []
        return seal, alone

    def _close(self):
        seal, alone = self._seals()
        out = self.stop(self.open[0], seal) if self.open else b""
        self.open = None
        for b in alone:
            out += self.hidden(b)
        return out

    def _to(self, key):
        if self.open == key:
            return b""
        out = self._close()
        self.open = key
        if key[0] == "tool":
            self.begun.add(key[1])
        return out + self.begin(key[0], self.calls.get(key[1]) if key[0] == "tool" else None)

    def chunk(self, ev):
        """What to send for one chunk of the answer, as bytes (often nothing)."""
        out = b""
        if not self.started:
            self.started, out = True, self.start()
        self.note = ev.get("localllm_note") or self.note
        for ch in ev.get("choices") or []:
            if not isinstance(ch, dict) or ch.get("index", 0) != 0:
                continue
            delta, texts = ch.get("delta") or {}, []
            thought = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(thought, str) and thought:
                texts.append((("thinking", None), thought))
            for k in ("content", "refusal"):
                if isinstance(delta.get(k), str) and delta[k]:
                    texts.append((("text", None), delta[k]))
            for tc in delta.get("tool_calls") or []:
                n, fn = tc.get("index", 0), tc.get("function") or {}
                known = self.calls.setdefault(n, [None, None])
                known[0], known[1] = known[0] or tc.get("id"), known[1] or fn.get("name")
                if fn.get("arguments"):
                    texts.append((("tool", n), fn["arguments"]))
            if self.sealed and [k for k, _ in texts] == [("thinking", None)]:       # the next block of thinking
                out += self._close()
            for key, text in sorted(texts, key=lambda t: t[0] != self.open):
                out += self._to(key) + self.add(key[0], text)
            self.sealed += [b for b in delta.get("thinking_blocks") or [] if isinstance(b, dict)]
            self.details += [b for b in delta.get("reasoning_details") or [] if isinstance(b, dict)]
            self.finish = ch.get("finish_reason") or self.finish
        return out

    def rest(self):
        """The end of the last piece, and calls that came without arguments."""
        out = b"" if self.started else self.start()
        self.started = True
        for n in sorted(set(self.calls) - self.begun):
            out += self._to(("tool", n))
        return out + self._close()

    @staticmethod
    def pieces_of(message):
        """The pieces of a whole answer, in the order the model wrote them: (kind, value, seal)."""
        out = []
        blocks = [b for b in message.get("thinking_blocks") or [] if isinstance(b, dict)]
        thought = message.get("reasoning_content") or message.get("reasoning")
        thoughts = [b for b in blocks if b.get("type") == "thinking"]
        if thought and not thoughts:
            details = [b for b in message.get("reasoning_details") or [] if isinstance(b, dict)]
            out.append(("thinking", thought, _pack("reasoning_details", details) if details else None))
        text = message.get("content")
        text = text if isinstance(text, str) else "".join(p.get("text") or "" for p in text or [] if isinstance(p, dict))
        text = text or message.get("refusal")
        if text:
            out.append(("text", text, None))
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function") or {}
            out.append(("tool", [tc.get("id"), fn.get("name"), fn.get("arguments") or ""], None))
        # The readable text of several blocks is one text with the real values in it; it can be split again only if there is one.
        for b in blocks:
            at = b["position"] if isinstance(b.get("position"), int) else 0
            piece = ("hidden", None) if b.get("type") != "thinking" else ("thinking", thought or "" if b is thoughts[0] else "")
            out.insert(min(max(at, 0), len(out)), piece + (_pack("thinking_blocks", [b]),))
        return out


def _arguments(text):
    """The arguments of a call as an object."""
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        value = {"arguments": text}
    return value if isinstance(value, dict) else {"arguments": value}


class _Messages(_Pieces):
    """Anthropic's Messages API."""

    def __init__(self, model):
        super().__init__(model)
        self.number = -1

    @staticmethod
    def _usage(u):
        u = u or {}
        cached, written = u.get("cached_tokens") or 0, u.get("cache_write_tokens") or 0
        return {"input_tokens": max(0, (u.get("prompt_tokens") or 0) - cached - written), "cache_creation_input_tokens": written,
                "cache_read_input_tokens": cached, "output_tokens": u.get("completion_tokens") or 0}

    def _message(self, content, stop, usage):
        return {"id": "msg_" + self.id, "type": "message", "role": "assistant", "model": self.model, "content": content,
                "stop_reason": stop, "stop_sequence": None, "usage": usage}

    def whole(self, obj, usage=None):
        choice = ((obj.get("choices") or [{}])[0]) or {}
        content = []
        for kind, value, seal in self.pieces_of(choice.get("message") or {}):
            if kind == "thinking":
                content.append({"type": "thinking", "thinking": value, "signature": seal or ""})
            elif kind == "hidden":
                content.append({"type": "redacted_thinking", "data": seal})
            elif kind == "text":
                content.append({"type": "text", "text": value})
            else:
                content.append({"type": "tool_use", "id": value[0] or _new("toolu_"), "name": value[1], "input": _arguments(value[2])})
        out = self._message(content, _FINISH.get(choice.get("finish_reason"), "end_turn"), self._usage(usage))
        return dict(out, localllm_note=obj["localllm_note"]) if obj.get("localllm_note") else out

    def start(self):
        return _line({"type": "message_start", "message": self._message([], None, self._usage(None))})

    def begin(self, kind, call=None):
        self.number += 1
        block = {"thinking": {"type": "thinking", "thinking": "", "signature": ""}, "text": {"type": "text", "text": ""}}.get(kind) or \
            {"type": "tool_use", "id": call[0] or _new("toolu_"), "name": call[1], "input": {}}
        return _line({"type": "content_block_start", "index": self.number, "content_block": block})

    def _delta(self, kind, **what):
        return _line({"type": "content_block_delta", "index": self.number, "delta": dict({"type": kind}, **what)})

    def add(self, kind, text):
        return self._delta("thinking_delta", thinking=text) if kind == "thinking" else self._delta("text_delta", text=text) if kind == "text" \
            else self._delta("input_json_delta", partial_json=text)

    def stop(self, kind, seal=None):
        return (self._delta("signature_delta", signature=seal) if seal else b"") + _line({"type": "content_block_stop", "index": self.number})

    def hidden(self, block):
        self.number += 1
        seal = _pack("thinking_blocks", [block])
        if block.get("type") == "thinking":              # signed, and nothing of it was shown
            begin = {"type": "thinking", "thinking": "", "signature": ""}
            return _line({"type": "content_block_start", "index": self.number, "content_block": begin}) + self.stop("thinking", seal)
        begin = {"type": "redacted_thinking", "data": seal}
        return _line({"type": "content_block_start", "index": self.number, "content_block": begin}) + self.stop("hidden")

    def end(self, usage=None):
        out, stop = self.rest(), _FINISH.get(self.finish, "end_turn")
        last = {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": self._usage(usage)}
        if self.note:
            last["localllm_note"] = self.note
        return out + _line(last) + _line({"type": "message_stop"})

    def failed(self, message):
        return _line(_anthropic_error(message, "api_error"))


class _Responses(_Pieces):
    """OpenAI's Responses API."""

    def __init__(self, model, body):
        super().__init__(model)
        self.body = body if isinstance(body, dict) else {}
        self.plain = {t.get("name") for t in self.body.get("tools") or [] if isinstance(t, dict) and t.get("type") == "custom"}
        self.created, self.seq = int(time.time()), -1
        self.output, self.item, self.text = [], None, ""

    @staticmethod
    def _usage(u):
        if not u:
            return None
        read, written = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
        return {"input_tokens": read, "input_tokens_details": {"cached_tokens": u.get("cached_tokens") or 0}, "output_tokens": written,
                "output_tokens_details": {"reasoning_tokens": u.get("reasoning_tokens") or 0}, "total_tokens": read + written}

    def _response(self, status, usage=None, error=None):
        b = self.body
        think = b.get("reasoning") if isinstance(b.get("reasoning"), dict) else {}
        why = {"length": "max_output_tokens", "content_filter": "content_filter"}.get(self.finish) if status == "incomplete" else None
        out = {"id": "resp_" + self.id, "object": "response", "created_at": self.created, "status": status, "background": False, "error": error,
               "incomplete_details": {"reason": why} if why else None, "instructions": b.get("instructions"), "max_output_tokens": b.get("max_output_tokens"),
               "metadata": b.get("metadata") or {}, "model": self.model, "output": list(self.output), "parallel_tool_calls": b.get("parallel_tool_calls") is not False,
               "previous_response_id": None, "reasoning": {"effort": think.get("effort"), "summary": think.get("summary")}, "store": False,
               "temperature": b.get("temperature"), "text": b.get("text") or {"format": {"type": "text"}}, "tool_choice": b.get("tool_choice") or "auto",
               "tools": b.get("tools") or [], "top_p": b.get("top_p"), "truncation": "disabled", "usage": self._usage(usage)}
        if self.note:
            out["localllm_note"] = self.note
        return out

    def _status(self):
        return "incomplete" if self.finish in ("length", "content_filter") else "completed"

    @staticmethod
    def _plain_input(arguments):
        value = _arguments(arguments)
        return value["input"] if isinstance(value.get("input"), str) else arguments

    def _new_item(self, kind, call=None):
        if kind == "thinking":
            return {"id": _new("rs_"), "type": "reasoning", "summary": [], "encrypted_content": None}
        if kind == "text":
            return {"id": _new("msg_"), "type": "message", "status": "in_progress", "role": "assistant", "content": []}
        out = {"id": _new("ctc_" if call[1] in self.plain else "fc_"), "type": "custom_tool_call" if call[1] in self.plain else "function_call",
               "status": "in_progress", "call_id": call[0] or _new("call_"), "name": call[1]}
        return dict(out, **({"input": ""} if call[1] in self.plain else {"arguments": ""}))

    @staticmethod
    def _part(kind, text):
        return {"type": "summary_text", "text": text} if kind == "thinking" else {"type": "output_text", "text": text, "annotations": [], "logprobs": []}

    def _filled(self, item, kind, text, seal=None):
        """The item with all of its text."""
        if kind == "thinking":
            return dict(item, summary=[self._part(kind, text)] if text else [], encrypted_content=seal)
        if kind == "text":
            return dict(item, status="completed", content=[self._part(kind, text)])
        return dict(item, status="completed", **({"input": self._plain_input(text)} if item["type"] == "custom_tool_call" else {"arguments": text or "{}"}))

    def whole(self, obj, usage=None):
        choice = ((obj.get("choices") or [{}])[0]) or {}
        self.finish, self.note = choice.get("finish_reason"), obj.get("localllm_note")
        for kind, value, seal in self.pieces_of(choice.get("message") or {}):
            shown = value if isinstance(value, str) else value[2] if kind == "tool" else ""
            kind = "thinking" if kind == "hidden" else kind
            self.output.append(self._filled(self._new_item(kind, value if kind == "tool" else None), kind, shown, seal))
        return self._response(self._status(), usage)

    # ---- streamed
    def _event(self, kind, **what):
        self.seq += 1
        return _line(dict({"type": "response." + kind, "sequence_number": self.seq}, **what))

    def _at(self, inner=None):
        return dict({"item_id": self.item["id"], "output_index": len(self.output)}, **({inner: 0} if inner else {}))

    def start(self):
        now = self._response("in_progress")
        return self._event("created", response=now) + self._event("in_progress", response=now)

    def begin(self, kind, call=None):
        self.item, self.text = self._new_item(kind, call), ""
        out = self._event("output_item.added", output_index=len(self.output), item=self.item)
        if kind == "thinking":
            out += self._event("reasoning_summary_part.added", part=self._part(kind, ""), **self._at("summary_index"))
        elif kind == "text":
            out += self._event("content_part.added", part=self._part(kind, ""), **self._at("content_index"))
        return out

    def add(self, kind, text):
        self.text += text
        if kind == "thinking":
            return self._event("reasoning_summary_text.delta", delta=text, **self._at("summary_index"))
        if kind == "text":
            return self._event("output_text.delta", delta=text, logprobs=[], **self._at("content_index"))
        if self.item["type"] == "custom_tool_call":       # it comes wrapped in JSON: sent as a whole at its end
            return b""
        return self._event("function_call_arguments.delta", delta=text, **self._at())

    def stop(self, kind, seal=None):
        done, out = self._filled(self.item, kind, self.text, seal), b""
        if kind == "thinking":
            at = self._at("summary_index")
            out = self._event("reasoning_summary_text.done", text=self.text, **at) + self._event("reasoning_summary_part.done", part=self._part(kind, self.text), **at)
        elif kind == "text":
            at = self._at("content_index")
            out = self._event("output_text.done", text=self.text, logprobs=[], **at) + self._event("content_part.done", part=self._part(kind, self.text), **at)
        elif self.item["type"] == "custom_tool_call":
            out = self._event("custom_tool_call_input.delta", delta=done["input"], **self._at()) + self._event("custom_tool_call_input.done", input=done["input"], **self._at())
        else:
            out = self._event("function_call_arguments.done", name=done["name"], arguments=done["arguments"], **self._at())
        return out + self._finished(done)

    def _finished(self, item):
        out = self._event("output_item.done", output_index=len(self.output), item=item)
        self.output.append(item)
        return out

    def hidden(self, block):
        item = self._new_item("thinking")
        return self._event("output_item.added", output_index=len(self.output), item=item) + \
            self._finished(self._filled(item, "thinking", "", _pack("thinking_blocks", [block])))

    def end(self, usage=None):
        out, status = self.rest(), self._status()
        return out + self._event(status, response=self._response(status, usage))

    def failed(self, message):
        out = b"" if self.started else self.start()
        self.started = True
        return out + self._event("failed", response=self._response("failed", error={"code": "server_error", "message": message}))
