"""Calling cloud model providers (OpenAI, DeepSeek, OpenRouter, Anthropic) with an API key.

The proxy speaks the OpenAI chat format. OpenAI, DeepSeek and OpenRouter speak it too, so for them this module only
builds a clean request (fresh headers, a body without anything that identifies the client), reads the reply and
normalises usage. Anthropic's Messages API is different; anthropic_api.py translates both ways and this module sends
the translated request and runs the reply back through it, so callers always see OpenAI-format chunks.

Privacy rules:
- Headers are built from scratch: Content-Type, Accept, the provider key, and for Anthropic its version header.
  Nothing the client sent (Authorization, X-Client, X-Forwarded-For, cookies, user agents) is ever copied.
- The body is rebuilt from a list of fields each provider understands. "user", "metadata", "safety_identifier",
  "x_*" keys and anything unknown are dropped. No OpenRouter "HTTP-Referer"/"X-Title" either (they identify you).
- HTTPS with the default certificate checks. Plain http only for 127.0.0.1/localhost (the test fakes).

Errors are classified before anything reaches the client:
  rate_limit (429)        -> cool down this account, try the next
  quota (402, 429 insufficient_quota, "credit balance is too low") -> mark the account empty, try the next
  auth (401/403)          -> disable the account, try the next
  server (5xx, 529, 408, 409, an error event before the first token) -> circuit breaker, try the next
  network (connect/read failures)                                   -> like server
  bad_request (400, 404, 413, 422 and other 4xx; a request we can't translate) -> return as is
For streams, call() reads the first upstream event before returning, so an immediate error event (Anthropic
"overloaded_error" on a 200 stream, OpenRouter's in-stream errors) still raises CloudError before the caller has sent
anything. An error later in the stream raises CloudError from events() with mid_stream=True; the caller can't switch
accounts at that point.

Usage is normalised to one shape for every provider (CloudResponse.usage):
  prompt_tokens       ALL input tokens, including cached reads and cache writes (OpenAI convention; for Anthropic
                      input_tokens + cache_read_input_tokens + cache_creation_input_tokens)
  completion_tokens   all output tokens, including reasoning/thinking tokens
  cached_tokens       input tokens served from the provider's cache (subset of prompt_tokens)
  cache_write_tokens  input tokens written to the cache (subset of prompt_tokens; Anthropic, OpenRouter), else 0
  reasoning_tokens    hidden reasoning tokens (subset of completion_tokens) when the provider reports them, else None
  cost_usd            the provider-reported cost (OpenRouter), else None
Standard library only. Thread-safe: no shared mutable state; each call has its own connection.
"""
import email.utils
import http.client
import json
import socket
import ssl
import time
import urllib.parse

import anthropic_api
import watch

PROVIDERS = {
    "openai": {"base_url": "https://api.openai.com/v1", "chat_path": "/chat/completions", "auth": "bearer",
               "style": "openai"},
    "deepseek": {"base_url": "https://api.deepseek.com", "chat_path": "/chat/completions", "auth": "bearer",
                 "style": "openai", "balance_path": "/user/balance"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "chat_path": "/chat/completions", "auth": "bearer",
                   "style": "openai", "balance_path": "/credits"},
    "anthropic": {"base_url": "https://api.anthropic.com/v1", "chat_path": "/messages", "auth": "x-api-key",
                  "style": "anthropic", "version": anthropic_api.API_VERSION},
}

KINDS = ("rate_limit", "quota", "auth", "server", "bad_request", "network")

# Request fields each OpenAI-style provider understands. Everything else is dropped (privacy: unknown fields may
# carry client identifiers; correctness: OpenAI rejects unknown top-level fields).
_OPENAI_FIELDS = {
    "model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens", "temperature", "top_p",
    "n", "stop", "presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs",
    "response_format", "seed", "tools", "tool_choice", "parallel_tool_calls", "reasoning_effort", "modalities",
    "audio", "verbosity", "web_search_options", "service_tier",
}
_DEEPSEEK_FIELDS = {
    "model", "messages", "stream", "stream_options", "max_tokens", "temperature", "top_p", "stop",
    "presence_penalty", "frequency_penalty", "logprobs", "top_logprobs", "response_format", "tools", "tool_choice",
    "thinking",
}
_OPENROUTER_FIELDS = _OPENAI_FIELDS | {   # not models, route, plugins: they could choose a dearer model than the budget knows
    "reasoning", "provider", "usage", "top_k", "min_p", "top_a", "repetition_penalty",
}
_FIELDS = {"openai": _OPENAI_FIELDS, "deepseek": _DEEPSEEK_FIELDS, "openrouter": _OPENROUTER_FIELDS}
# Per-message fields kept for OpenAI-style providers. Vendor fields such as thinking_blocks are dropped, and so is
# "name" (participant names identify people and aren't needed).
_MSG_FIELDS = {"role", "content", "tool_calls", "tool_call_id", "refusal"}


class CloudError(Exception):
    """A provider call that failed. kind is one of KINDS; status the HTTP status (None for network errors);
    retry_after seconds to wait (None if the provider didn't say); mid_stream True when it happened after the
    first chunk was already handed to the caller (no failover possible then)."""

    sent = False                     # True: the provider had the whole request, so it may charge for it although no answer came

    def __init__(self, kind, message, status=None, retry_after=None, mid_stream=False, provider=None):
        super().__init__(f"{provider or 'cloud'} {kind}" + (f" (HTTP {status})" if status else "") + f": {message}")
        self.kind = kind
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.mid_stream = mid_stream
        self.provider = provider


def parse_retry_after(value, now=None):
    """Seconds from a Retry-After header: either a number of seconds or an HTTP date. None if absent/unparseable."""
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


def _retry_after_from(headers):
    h = {k.lower(): v for k, v in (headers or {}).items()}
    ra = parse_retry_after(h.get("retry-after"))
    if ra is None and h.get("retry-after-ms"):
        try:
            ra = max(0.0, float(h["retry-after-ms"]) / 1000.0)
        except ValueError:
            ra = None
    return ra


def _error_details(body_bytes):
    """(type, code, message) from an error body of any provider; strings, possibly empty."""
    try:
        data = json.loads(body_bytes.decode("utf-8", "replace") or "{}")
    except ValueError:
        return "", "", (body_bytes or b"").decode("utf-8", "replace")[:500]
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("type") or ""), str(err.get("code") or ""), str(err.get("message") or "")[:500]
    if isinstance(err, str):
        return "", "", err[:500]
    if isinstance(data, dict) and data.get("message"):
        return str(data.get("type") or ""), str(data.get("code") or ""), str(data["message"])[:500]
    return "", "", json.dumps(data)[:500]


def classify(status, err_type="", code="", message=""):
    """The CloudError kind for an upstream HTTP status plus the error's type/code/message."""
    low = " ".join((err_type, code, message)).lower()
    if "insufficient_quota" in low or "credit balance" in low or "billing_error" in low \
            or "insufficient balance" in low or "insufficient credits" in low:
        return "quota"
    if status == 402:
        return "quota"
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    if status in (408, 409) or (status is not None and status >= 500):
        return "server"
    if "overloaded" in low or err_type == "api_error":
        return "server"
    if "rate_limit" in low:
        return "rate_limit"
    return "bad_request"


def _stream_error_kind(status, err_type, code, message):
    """Kind for an error event inside a 200 stream: by status when given, else by type; unknown -> server."""
    if isinstance(status, int) and status >= 400:
        return classify(status, err_type, code, message)
    kind = classify(None, err_type, code, message)
    return kind if kind != "bad_request" or "invalid_request" in (err_type or "") else "server"


def has_content(chunk):
    """True for a chunk that carries something beyond the opening role delta (text, reasoning, tool call,
    finish reason, vendor fields) or is the usage chunk."""
    if not chunk.get("choices"):
        return True
    ch = chunk["choices"][0]
    return bool(ch.get("finish_reason")) or any(k != "role" and v for k, v in (ch.get("delta") or {}).items())


def _clean_openai_body(provider, body, stream):
    """The request body for an OpenAI-style provider: only known fields, fresh, never the caller's object."""
    allowed = _FIELDS[provider]
    out = {}
    for k, v in body.items():
        if k in allowed:
            out[k] = json.loads(json.dumps(v))  # deep copy; never mutate the caller's body
    msgs = []
    last_user = max((i for i, m in enumerate(out.get("messages") or []) if isinstance(m, dict)
                     and m.get("role") == "user"), default=-1)
    for i, m in enumerate(out.get("messages") or []):
        if not isinstance(m, dict):
            continue
        keep = {k: v for k, v in m.items() if k in _MSG_FIELDS}
        if m.get("role") == "developer" and provider == "deepseek":
            keep["role"] = "system"
        if provider == "deepseek" and m.get("role") == "assistant" and m.get("reasoning_content") and i > last_user:
            # DeepSeek's thinking mode wants reasoning_content passed back inside the current tool-use turn and
            # rejects it on earlier turns.
            keep["reasoning_content"] = m["reasoning_content"]
        if provider == "openrouter" and m.get("role") == "assistant" and m.get("reasoning_details"):
            keep["reasoning_details"] = m["reasoning_details"]
        msgs.append(keep)
    out["messages"] = msgs
    if provider == "openai":
        # Newer OpenAI models reject max_tokens; max_completion_tokens works on every current chat model.
        if "max_tokens" in out:
            mt = out.pop("max_tokens")
            out.setdefault("max_completion_tokens", mt)
    else:
        if "max_completion_tokens" in out and provider == "openrouter":
            out.setdefault("max_tokens", out.pop("max_completion_tokens"))
    if provider == "openrouter":
        if "reasoning_effort" in out and "reasoning" not in out:
            out["reasoning"] = {"effort": out.pop("reasoning_effort")}
        out["usage"] = {"include": True}  # usage accounting, so the reply carries the real cost
    if stream:
        out["stream"] = True
        opts = out.get("stream_options") if isinstance(out.get("stream_options"), dict) else {}
        opts["include_usage"] = True
        out["stream_options"] = opts
    else:
        out.pop("stream", None)
        out.pop("stream_options", None)
    return out


def normalize_openai_usage(u):
    """The proxy's usage shape from an OpenAI/DeepSeek/OpenRouter usage object (or None)."""
    if not isinstance(u, dict):
        return None
    ptd = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    ctd = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
    cached = ptd.get("cached_tokens")
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens")  # DeepSeek
    cost = u.get("cost")
    return {
        "prompt_tokens": int(u.get("prompt_tokens") or 0),
        "completion_tokens": int(u.get("completion_tokens") or 0),
        "cached_tokens": int(cached or 0),
        "cache_write_tokens": int(ptd.get("cache_write_tokens") or 0),
        "reasoning_tokens": (int(ctd["reasoning_tokens"]) if ctd.get("reasoning_tokens") is not None else None),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
    }


def _split_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("https", "http"):
        raise CloudError("bad_request", f"unsupported URL scheme {p.scheme!r}")
    if p.scheme == "http" and p.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise CloudError("bad_request", "plain http is only allowed for 127.0.0.1/localhost")
    return p.scheme, p.hostname, p.port, p.path.rstrip("/")


def _connect(scheme, host, port, timeout):
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _headers(provider, api_key, stream):
    cfg = PROVIDERS[provider]
    h = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
    if cfg["auth"] == "bearer":
        h["Authorization"] = "Bearer " + api_key
    else:
        h["x-api-key"] = api_key
    if cfg.get("version"):
        h["anthropic-version"] = cfg["version"]
    return h


def _sse_events(resp):
    """(event_name, data_string) pairs from an SSE response, one per blank-line-terminated event. Comments
    (": OPENROUTER PROCESSING") are skipped."""
    event, data = None, []
    while True:
        line = resp.readline()
        if not line:
            if data:
                yield event, "\n".join(data)
            return
        line = line.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)


class CloudResponse:
    """A successful provider reply. For streams iterate events(); otherwise call json(). Always close()."""

    def __init__(self, provider, conn, resp, stream, model_name):
        self.provider = provider
        self.status = resp.status
        self.headers = {k: v for k, v in resp.getheaders()}
        self.usage = {}
        self.tier = None             # the service tier that was really used, if the provider says it
        self.complete = False        # the answer came to its end, so `usage` is what is charged
        self._conn, self._resp, self._stream = conn, resp, stream
        self._model = model_name
        self._buffer = []            # chunks read by call() before returning (streams)
        self._ended = False          # call() already reached the end of the stream
        self._iter = None            # the SSE iterator
        self._translator = anthropic_api.StreamTranslator(model_name) if PROVIDERS[provider]["style"] == \
            "anthropic" else None
        self._json = None

    # --- streaming
    def events(self):
        """OpenAI chat.completion.chunk dicts until the end of the reply (no "[DONE]"). The final chunk with
        choices == [] carries usage. Raises CloudError(mid_stream=True) on a later upstream error event."""
        if not self._stream:
            raise ValueError("not a streaming response")
        try:
            while self._buffer:
                yield self._buffer.pop(0)
            while not self._ended:
                try:
                    raw = next(self._iter, None)
                except (OSError, http.client.HTTPException, ValueError) as e:
                    raise CloudError("network", f"{type(e).__name__}: {e}", mid_stream=True, provider=self.provider) from None
                if raw is None:
                    break
                ev = self._parse(raw)
                if ev is _DONE:
                    self.complete = True
                    break
                if ev is None:
                    continue
                for chunk in self._translate(ev, mid_stream=True):
                    yield chunk
        finally:
            self.close()

    def _parse(self, raw):
        name, data = raw
        if data.strip() == "[DONE]":
            return _DONE
        try:
            obj = json.loads(data)
        except ValueError:
            return None
        return (name or (obj.get("type") if isinstance(obj, dict) else None), obj)

    def _translate(self, ev, mid_stream):
        name, obj = ev
        if self._translator is not None:
            try:
                out = self._translator.event(name, obj)
            except anthropic_api.UpstreamError as e:
                raise CloudError(_stream_error_kind(None, e.error_type, "", e.message), e.message,
                                 mid_stream=mid_stream, provider=self.provider)
            self.usage = dict(self._translator.usage)
            self.complete = self.complete or name == "message_stop"
            return out
        if isinstance(obj, dict) and obj.get("error") and not obj.get("choices"):
            t, c, m = _error_details(json.dumps(obj).encode())
            status = obj["error"].get("code") if isinstance(obj["error"], dict) else None
            status = status if isinstance(status, int) else None
            raise CloudError(_stream_error_kind(status, t, str(c), m), m, status=status,
                             mid_stream=mid_stream, provider=self.provider)
        if isinstance(obj, dict) and obj.get("usage"):
            self.usage = normalize_openai_usage(obj["usage"]) or {}
            self.complete = self.complete or not obj.get("choices")      # the last one; some providers count along in every chunk
        if isinstance(obj, dict) and isinstance(obj.get("service_tier"), str):
            self.tier = obj["service_tier"]
        return [obj] if isinstance(obj, dict) else []

    # --- non-streaming
    def json(self):
        """The reply as an OpenAI chat.completion dict."""
        if self._json is not None:
            return self._json
        try:
            raw = self._resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise CloudError("network", f"{type(e).__name__}: {e}", provider=self.provider) from None
        finally:
            self.close()
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise CloudError("server", "provider returned a reply that is not JSON", status=self.status,
                             provider=self.provider)
        if PROVIDERS[self.provider]["style"] == "anthropic":
            self.usage = anthropic_api.normalize_usage(data.get("usage"))
            data = anthropic_api.from_messages_response(data, self._model)
        else:
            if isinstance(data, dict) and data.get("error") and not data.get("choices"):
                t, c, m = _error_details(raw)
                raise CloudError(classify(500, t, c, m), m, status=self.status, provider=self.provider)
            self.usage = normalize_openai_usage(data.get("usage")) or {}
            self.tier = data.get("service_tier") if isinstance(data.get("service_tier"), str) else None
        self.complete = True
        self._json = data
        return data

    def close(self):
        try:
            if self._conn is not None:
                self._conn.close()
        finally:
            self._conn = None


_DONE = object()


def call(provider, api_key, provider_model_id, body, stream, base_url=None, timeout=600, model_name=None, opened=None):
    """Send an OpenAI chat request (already anonymised) to `provider` as `provider_model_id`.

    Returns a CloudResponse, or raises CloudError before anything was handed to the caller. `model_name` is the
    name to report in translated Anthropic replies (default: provider_model_id). The caller's `body` is never
    mutated. opened(how): told how to cut the connection, as soon as there is one."""
    if provider not in PROVIDERS:
        raise CloudError("bad_request", f"unknown provider {provider!r}")
    cfg = PROVIDERS[provider]
    if not api_key:
        raise CloudError("auth", "no API key for this account", provider=provider)
    if cfg["style"] == "anthropic":
        try:
            payload = anthropic_api.to_messages_request(body, provider_model_id, stream=stream)
        except ValueError as e:
            raise CloudError("bad_request", str(e), provider=provider)
    else:
        payload = _clean_openai_body(provider, dict(body, model=provider_model_id), stream)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    scheme, host, port, prefix = _split_url(base_url or cfg["base_url"])
    conn = _connect(scheme, host, port, timeout)
    conn.auto_open, sent = 0, False
    try:
        conn.connect()
        line = conn.sock
        if opened:
            opened(lambda: watch.cut(line))
        conn.request("POST", prefix + cfg["chat_path"], body=data, headers=_headers(provider, api_key, stream))
        sent = True
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException, socket.timeout) as e:
        conn.close()
        problem = CloudError("network", f"{type(e).__name__}: {e}", provider=provider)
        problem.sent = sent
        raise problem from None
    if resp.status >= 300:
        try:
            raw = resp.read()
        except (OSError, http.client.HTTPException):
            raw = b""
        hdrs = {k: v for k, v in resp.getheaders()}
        conn.close()
        t, c, m = _error_details(raw)
        raise CloudError(classify(resp.status, t, c, m), m or resp.reason, status=resp.status,
                         retry_after=_retry_after_from(hdrs), provider=provider)
    out = CloudResponse(provider, conn, resp, stream, model_name or provider_model_id)
    if stream:
        # Read until the first chunk that carries content (text, reasoning, a tool call, a finish reason or usage),
        # so an error event right after the stream opened (e.g. message_start, ping, overloaded_error) still raises
        # here, before the caller has sent anything, and failover stays possible.
        out._iter = _sse_events(resp)
        try:
            while True:
                raw = next(out._iter, None)
                ev = _DONE if raw is None else out._parse(raw)
                if ev is _DONE:
                    out._ended, out.complete = True, raw is not None
                    break
                if ev is None:
                    continue
                chunks = out._translate(ev, mid_stream=False)
                out._buffer.extend(chunks)
                if any(has_content(c) for c in chunks):
                    break
        except CloudError:
            out.close()
            raise
        except (OSError, http.client.HTTPException, socket.timeout) as e:
            out.close()
            problem = CloudError("network", f"{type(e).__name__}: {e}", provider=provider)
            problem.sent = True
            raise problem from None
    return out


def check_balance(provider, api_key, base_url=None, timeout=20):
    """The account's remaining balance where the provider reports it with a normal key (DeepSeek, OpenRouter):
    {"provider", "available": bool, "balance": float, "currency": str, "detail": {...}}. None for providers that
    don't report it (OpenAI, Anthropic). Raises CloudError on failure."""
    cfg = PROVIDERS.get(provider)
    if not cfg or not cfg.get("balance_path"):
        return None
    scheme, host, port, prefix = _split_url(base_url or cfg["base_url"])
    conn = _connect(scheme, host, port, timeout)
    try:
        conn.request("GET", prefix + cfg["balance_path"],
                     headers={"Accept": "application/json", "Authorization": "Bearer " + api_key})
        resp = conn.getresponse()
        raw = resp.read()
    except (OSError, http.client.HTTPException, socket.timeout) as e:
        raise CloudError("network", f"{type(e).__name__}: {e}", provider=provider)
    finally:
        conn.close()
    if resp.status >= 300:
        t, c, m = _error_details(raw)
        raise CloudError(classify(resp.status, t, c, m), m or resp.reason, status=resp.status, provider=provider)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise CloudError("server", "balance reply is not JSON", provider=provider)
    if provider == "deepseek":
        infos = data.get("balance_infos") or []
        info = next((i for i in infos if i.get("currency") == "USD"), infos[0] if infos else {})
        bal = float(info.get("total_balance") or 0)
        return {"provider": provider, "available": bool(data.get("is_available", bal > 0)), "balance": bal,
                "currency": info.get("currency") or "USD",
                "detail": {"granted": float(info.get("granted_balance") or 0),
                           "topped_up": float(info.get("topped_up_balance") or 0)}}
    d = data.get("data") or {}
    total, used = float(d.get("total_credits") or 0), float(d.get("total_usage") or 0)
    bal = round(total - used, 6)
    return {"provider": provider, "available": bal > 0, "balance": bal, "currency": "USD",
            "detail": {"total_credits": total, "total_usage": used}}
