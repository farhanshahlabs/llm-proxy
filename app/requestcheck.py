"""Is this a request that can be worked with? Looked at once, before it gets a place in the queue or goes anywhere: a request whose parts
have the wrong type gets one clear 400 instead of an error from deep inside, or a paid answer from a cloud service to nothing at all.

Only what no server could understand is refused. What a model server may read in its own way goes on to it as before."""
import formats

CHAT = formats.CHAT
CLOUD_FORMAT = ("Cloud models are reached here in three formats: POST /v1/chat/completions (OpenAI chat), /v1/messages (Anthropic) "
                "and /v1/responses (OpenAI Responses).")


def _kind(v):
    return {type(None): "null", bool: "true or false", int: "a number", float: "a number", str: "a text", list: "a list", dict: "an object"}.get(type(v), "something else")


def _items(name, v, may_be_missing=True):
    """What is wrong with a list of objects."""
    if v is None and may_be_missing:
        return None
    if not isinstance(v, list):
        return f"'{name}' must be a list, not {_kind(v)}."
    for i, x in enumerate(v):
        if not isinstance(x, dict):
            return f"'{name}[{i}]' must be an object, not {_kind(x)}."
    return None


def problem(path, body):
    """What is wrong with a request for any model, in words, or None."""
    if not isinstance(body, dict):
        return f"The request must be a JSON object, not {_kind(body)}."
    if body.get("model") is not None and not isinstance(body["model"], str):
        return f"'model' must be a text, not {_kind(body['model'])}."
    wrong = _items("tools", body.get("tools"))
    if wrong:
        return wrong
    chat = path.rstrip("/") == CHAT
    if chat and body.get("messages") is None:
        return "'messages' is missing: a list of {role, content}."
    if chat or "messages" in body:
        return _items("messages", body.get("messages"), may_be_missing=not chat)
    return None


def cloud_problem(path, body):
    """(what is wrong, code) with a request for a cloud model, or None. Stricter: every one of them costs money.
    body: the request in the chat format (formats.to_chat), whatever format it came in."""
    if formats.format_of(path) is None:
        return f"{CLOUD_FORMAT} This request came to {path}. Send it to one of them, or use a local model.", "format_not_supported"
    if not body.get("messages"):
        return "'messages' is empty: there is nothing to answer.", "invalid_request"
    for i, m in enumerate(body["messages"]):
        if not isinstance(m.get("role"), str):
            return f"'messages[{i}].role' must be a text, like \"user\".", "invalid_request"
        if not isinstance(m.get("content"), (str, list, type(None))):
            return f"'messages[{i}].content' must be a text or a list of parts, not {_kind(m['content'])}.", "invalid_request"
        if isinstance(m.get("content"), list) and not all(isinstance(p, (dict, str)) for p in m["content"]):
            return f"'messages[{i}].content' has a part that is not an object.", "invalid_request"
    for k in ("max_tokens", "max_completion_tokens", "n"):
        v = body.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 1):
            return f"'{k}' must be a whole number from 1 on.", "invalid_request"
    return None
