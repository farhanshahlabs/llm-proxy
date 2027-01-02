"""Optional add-on: answering chat requests with the user's Claude Code subscription (`claude -p`).

Off unless the `claude` program is installed AND the admin enables it in settings (available() checks only the
program). Sign-in: `claude setup-token` once on a computer where you're signed in; the printed token is passed here
and handed to the child as CLAUDE_CODE_OAUTH_TOKEN. Personal use only (see docs/CLOUD.md).

Claude Code is an agent that can read files and run commands, which would bypass the anonymising. So every run:
- turns off ALL tools: `--tools ""` (no built-in tools), `--disallowedTools "*"`, `--strict-mcp-config` with an
  empty MCP config (no MCP servers), `--permission-mode dontAsk` (anything that would need approval is denied),
  `--disable-slash-commands`, `--max-turns 1`;
- runs in a fresh empty temporary folder (cwd), with HOME and CLAUDE_CONFIG_DIR pointing into it, so no CLAUDE.md,
  project or user settings, hooks, plugins or apiKeyHelper are picked up; CLAUDE_CODE_DISABLE_CLAUDE_MDS=1 as well;
- saves nothing: `--no-session-persistence`, CLAUDE_CODE_SKIP_PROMPT_HISTORY=1, and the folder is deleted after;
- gets an environment built from scratch (PATH, locale, TMPDIR/TZ only): ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN,
  CLAUDE_CODE_USE_* and other provider variables never reach it (in -p mode an API key would win over the token);
  CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 (no telemetry, update checks);
- never puts conversation text in argv (visible in `ps`): the system prompt goes in a file (--system-prompt-file,
  which also replaces Claude Code's agent prompt with a plain assistant prompt), the conversation on stdin with a
  fixed positional prompt (the documented `cat file | claude -p "query"` pattern);
- `--bare` is NOT used: the docs say bare mode ignores CLAUDE_CODE_OAUTH_TOKEN.
Output: `--output-format stream-json --verbose --include-partial-messages`. The `stream_event` lines carry the raw
Messages API events and go through anthropic_api.StreamTranslator; the repeated `assistant` lines are used only when
no stream_event arrived. The final `result` line gives the real usage (per-step usage in the stream is a
placeholder) and `is_error`.

Limits: chat only. Requests with `tools`, tool messages, images or files are refused (CloudError bad_request).
`claude -p` takes one prompt, so a multi-turn conversation is written out as a transcript on stdin. Thinking and
sampling settings of the request are ignored. Flags were taken from the Claude Code docs (cli-reference, headless,
authentication, env-vars); the exact CLI output lines and exit codes for an expired token or a used-up limit are not
documented verbatim, so error classification is by message text.
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time

import anthropic_api
from cloud import CloudError, has_content as _has_content

PROMPT_ARG = ("Reply as the assistant to the last user message of the conversation given on standard input. "
              "Reply with the answer only.")
DEFAULT_SYSTEM = "You are Claude, a helpful assistant."
MAX_STDIN = 10 * 1024 * 1024        # Claude Code caps piped stdin at 10 MB
_ENV_KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ", "SYSTEMROOT")


def available(binary=None):
    """(True, path) when the `claude` program is installed, else (False, reason)."""
    path = binary or shutil.which("claude")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return True, path
    return False, "the claude program (Claude Code) is not installed"


def _text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
                out.append(p.get("text") or "")
            else:
                raise CloudError("bad_request", "the Claude Code subscription handles text only (no images/files)",
                                 provider="claude_code")
        return "".join(out)
    return str(content)


def build_prompt(openai_body):
    """(system_prompt, stdin_text) for an OpenAI chat request. Raises CloudError(bad_request) for tool use."""
    if openai_body.get("tools") or openai_body.get("functions"):
        raise CloudError("bad_request", "the Claude Code subscription is chat only: requests with tools need an "
                         "API key account", provider="claude_code")
    system, turns = [], []
    for m in openai_body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            t = _text(m.get("content"))
            if t.strip():
                system.append(t)
        elif role in ("user", "assistant"):
            if m.get("tool_calls"):
                raise CloudError("bad_request", "tool calls can't be sent to the Claude Code subscription",
                                 provider="claude_code")
            turns.append((role, _text(m.get("content"))))
        else:
            raise CloudError("bad_request", f"message role {role!r} can't be sent to the Claude Code subscription",
                             provider="claude_code")
    if not turns or turns[-1][0] != "user":
        raise CloudError("bad_request", "the conversation must end with a user message", provider="claude_code")
    if len(turns) == 1:
        stdin = turns[0][1]
    else:
        parts = ["The conversation so far:"]
        for role, text in turns:
            parts.append(("[User]\n" if role == "user" else "[Assistant]\n") + text)
        stdin = "\n\n".join(parts) + "\n"
    return ("\n\n".join(system) or DEFAULT_SYSTEM), stdin


def _classify(text):
    low = (text or "").lower()
    if any(w in low for w in ("session limit", "usage limit", "rate limit", "limit reached", "hit your", "429")):
        return "rate_limit"
    if any(w in low for w in ("credit", "billing", "quota")):
        return "quota"
    if any(w in low for w in ("login", "log in", "401", "403", "authentication", "invalid api key", "oauth",
                              "invalid token", "token expired", "token has expired", "unauthorized", "forbidden")):
        return "auth"
    return "server"


class ClaudeCodeRun:
    """Iterator of OpenAI chat.completion.chunk dicts from one `claude -p` run. `usage` (normalised, see cloud.py)
    and `estimated_cost_usd` (Claude Code's API-price estimate; the subscription isn't billed per token) are filled
    at the end. close() kills the process and deletes the temporary folder."""

    def __init__(self, proc, tmp, token, model_name, timeout):
        self._proc, self._tmp, self._token = proc, tmp, token
        self._tr = anthropic_api.StreamTranslator(model_name, emit_usage=False)
        self._pending = []
        self._done = False
        self._yielded = False
        self._saw_stream = False
        self._finished = False
        self.usage = dict(self._tr.usage)
        self.estimated_cost_usd = None
        self.timed_out = False
        self._stderr = []
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        self._timer = threading.Timer(timeout, self._timeout)
        self._timer.daemon = True
        self._timer.start()

    def _drain_stderr(self):
        try:
            for line in self._proc.stderr:
                if sum(len(x) for x in self._stderr) < 20000:
                    self._stderr.append(line.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    def _timeout(self):
        self.timed_out = True
        self._kill()

    def _kill(self):
        try:
            if self._proc.poll() is None:
                self._proc.kill()
        except OSError:
            pass

    def _scrub(self, text):
        return (text or "").replace(self._token, "[redacted]") if self._token else (text or "")

    def _error(self, text, kind=None):
        self.close()
        text = self._scrub(text)
        return CloudError(kind or _classify(text), text[:500], mid_stream=self._yielded,
                          provider="claude_code")

    def _handle(self, obj):
        """Chunks for one stdout JSON line (may raise CloudError)."""
        t = obj.get("type")
        if t == "stream_event":
            ev = obj.get("event") or {}
            self._saw_stream = True
            try:
                return self._tr.event(ev.get("type"), ev)
            except anthropic_api.UpstreamError as e:
                raise self._error(e.message, "server" if "overloaded" in e.error_type else None)
        if t == "assistant" and not self._saw_stream:
            msg = obj.get("message") or {}
            out = self._tr.event("message_start", {"message": {"id": msg.get("id")}})
            text = "".join(b.get("text") or "" for b in msg.get("content") or [] if b.get("type") == "text")
            if text:
                out.append(self._tr._chunk({"content": text}))
            return out
        if t == "result":
            if obj.get("is_error") or (obj.get("subtype") not in (None, "success")):
                errs = obj.get("errors")
                raise self._error(str(obj.get("result") or (errs if errs else obj.get("subtype")) or "error"))
            self._tr._update_usage(obj.get("usage"))
            self.usage = dict(self._tr.usage)
            if isinstance(obj.get("total_cost_usd"), (int, float)):
                self.estimated_cost_usd = float(obj["total_cost_usd"])
            out = []
            if self._tr.finish_reason is None:
                self._tr.finish_reason = "stop"
                out.append(self._tr._chunk({}, "stop"))
            out.append(self._tr.usage_chunk())
            self._finished = True
            return out
        return []

    def _read(self):
        """Next list of chunks, or None at the end."""
        line = self._proc.stdout.readline()
        if not line:
            self._proc.wait()
            if self._finished:
                return None
            err = "".join(self._stderr).strip()
            if self.timed_out:
                raise self._error("Claude Code timed out", "server")
            raise self._error(err or f"claude exited with code {self._proc.returncode} without a result")
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return []
        return self._handle(obj) if isinstance(obj, dict) else []

    def prime(self):
        """Read until the first chunk with content (or the result), so early errors raise before streaming."""
        while True:
            got = self._read()
            if got is None:
                self._done = True
                return
            self._pending.extend(got)
            if self._finished or any(_has_content(c) for c in got):
                return

    # ---- the same as a cloud.CloudResponse, for whoever passes the answer on
    provider, status, tier = "claude_code", 200, None

    @property
    def complete(self):
        return self._finished

    def events(self):
        return iter(self)

    def json(self):
        """The whole answer as an OpenAI chat.completion dict."""
        text, last, finish = [], {}, "stop"
        for chunk in self:
            for c in chunk.get("choices") or []:
                text.append((c.get("delta") or {}).get("content") or "")
                finish = c.get("finish_reason") or finish
            last = chunk
        u = self.usage or {}
        return {"id": last.get("id"), "object": "chat.completion", "created": last.get("created") or int(time.time()), "model": last.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(text)}, "finish_reason": finish}],
                "usage": {"prompt_tokens": u.get("prompt_tokens") or 0, "completion_tokens": u.get("completion_tokens") or 0,
                          "total_tokens": (u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)}}

    def __iter__(self):
        return self

    def __next__(self):
        try:
            while not self._pending:
                if self._done:
                    raise StopIteration
                got = self._read()
                if got is None:
                    self._done = True
                    raise StopIteration
                self._pending.extend(got)
            self._yielded = True
            return self._pending.pop(0)
        except StopIteration:
            self.close()
            raise

    def close(self):
        self._timer.cancel()
        self._kill()
        for f in (self._proc.stdout, self._proc.stdin):
            try:
                if f:
                    f.close()
            except OSError:
                pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            if self._proc.stderr:
                self._proc.stderr.close()
        except OSError:
            pass
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


def run(openai_body, token, timeout=600, model=None, binary=None, model_name=None, opened=None):
    """Answer an OpenAI chat request with `claude -p`. Returns a ClaudeCodeRun (an iterator of OpenAI chunks).
    Raises CloudError before returning when the request can't be served or the run fails before any content
    (missing program/token, tools in the request, expired login, used-up limit)."""
    ok, path = available(binary)
    if not ok:
        raise CloudError("bad_request", path, provider="claude_code")
    if not token:
        raise CloudError("auth", "no Claude Code token (run `claude setup-token` and paste it in Settings)",
                         provider="claude_code")
    system, stdin_text = build_prompt(openai_body)
    data = stdin_text.encode("utf-8")
    if len(data) > MAX_STDIN:
        raise CloudError("bad_request", "conversation too long for Claude Code (10 MB stdin limit)",
                         provider="claude_code")
    tmp = tempfile.mkdtemp(prefix="llmproxy-claude-")
    try:
        work, home, conf = (os.path.join(tmp, d) for d in ("work", "home", "config"))
        for d in (work, home, conf):
            os.mkdir(d, 0o700)
        sp = os.path.join(tmp, "system.txt")
        mcp = os.path.join(tmp, "mcp.json")
        with open(sp, "w", encoding="utf-8") as f:
            f.write(system)
        with open(mcp, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {}}, f)
        argv = [path, "-p", PROMPT_ARG,
                "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--tools", "", "--disallowedTools", "*",
                "--strict-mcp-config", "--mcp-config", mcp,
                "--permission-mode", "dontAsk", "--disable-slash-commands",
                "--no-session-persistence", "--max-turns", "1",
                "--system-prompt-file", sp]
        if model:
            argv += ["--model", model]
        env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
        env.update({"HOME": home, "CLAUDE_CONFIG_DIR": conf, "CLAUDE_CODE_OAUTH_TOKEN": token,
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                    "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1", "DISABLE_AUTOUPDATER": "1"})
        proc = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise CloudError("server", f"could not start claude: {e}", provider="claude_code")

    def feed():
        try:
            proc.stdin.write(data)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    threading.Thread(target=feed, daemon=True).start()
    r = ClaudeCodeRun(proc, tmp, token, model_name or model or "claude-code", timeout)
    if opened:
        opened(r._kill)
    try:
        r.prime()
    except CloudError:
        r.close()
        raise
    return r
