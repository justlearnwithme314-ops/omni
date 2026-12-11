"""`claude-cli`: use the official Claude Code program (`claude`) as a model in Omni.

    /model -> claude-cli -> haiku | sonnet | opus

Each turn runs the unmodified `claude` program in the session's folder - `claude -p --output-format stream-json
--verbose --model <model>` with your message on standard input - exactly as you would from a terminal or a script,
signed in the way you signed in to Claude Code yourself. Omni never reads, stores or forwards Claude Code's
credentials. Later turns continue the same Claude Code conversation (`--resume <session id>`).

Claude Code works with its own tools and its own permission rules: Omni's tools, system prompt and modules are not
sent to it, and Omni shows Claude Code's answer, with the tools it used shown as thinking lines. Settings
(`settings.json` -> "claudeCli", all optional):

    "claudeCli": {
      "path": "C:/Users/me/AppData/Roaming/npm/claude.cmd",   # when `claude` is not on PATH
      "permissionMode": "default",       # default | acceptEdits | plan | auto | dontAsk | bypassPermissions
      "allowedTools": ["Read", "Bash(git log *)"],   # passed as --allowedTools, one rule each
      "disallowedTools": ["Bash(rm *)"],             # passed as --disallowedTools
      "appendSystemPrompt": "",          # passed as --append-system-prompt
      "minimal": false,                  # true: no skills, slash commands, MCP, hooks, CLAUDE.md or auto memory
      "tools": "Bash,Read,Edit,Write,Glob,Grep",   # built-in tools (--tools); "" = none; minimal's default shown
      "settings": {},                    # extra Claude Code settings, passed as --settings
      "systemPrompt": "",                # replaces Claude Code's system prompt entirely (--system-prompt)
      "env": {},                         # extra environment variables for claude
      "extraArgs": []
    }

`/claude-minimal on|off` switches minimal mode and saves it.

When Omni has a window, Claude Code's permission questions come to you there (allow once, allow that tool for the
rest of the session, or deny) through a small approval tool Omni gives it (`--permission-prompt-tool`); set
"askPermission": false to turn that off. Without a window (omni -p), questions are refused. Allow what you trust with `permissionMode` or `allowedTools`; nothing is allowed by default.
`/claude-permissions` picks the mode and saves it to settings.json. Omni's thinking level (shift+tab) is passed as
`--effort`; "off" passes none, so the model's own default applies.

Whether using a Claude subscription this way is within Anthropic's terms is for you to judge: their pages say
subscription use is for "ordinary use of Claude Code" and prohibit routing third-party traffic against subscription
limits. Signing Claude Code in with a Console API key avoids the question.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from typing import Any, Dict, Iterator, List, Optional

_SESSIONS: Dict[str, str] = {}          # Omni conversation -> Claude Code session id
_LOCK = threading.Lock()
# Claude Code's --permission-mode values (code.claude.com/docs/en/cli-reference), with what each lets it do on its own
PERMISSION_MODES = ("default", "acceptEdits", "plan", "auto", "dontAsk", "bypassPermissions")
PERMISSION_HELP = {
    "default": "reads only; anything needing approval is refused (nobody can approve in this mode)",
    "acceptEdits": "reads, file edits and common file commands (mkdir, mv, cp ...)",
    "plan": "reads only, to plan changes without making them",
    "auto": "everything, with Claude Code's background safety checks reviewing each action",
    "dontAsk": "reads plus the tools you pre-approved in allowedTools; everything else refused",
    "bypassPermissions": "everything, without checks - only for an isolated container or VM",
}
# "minimal": true - Claude Code without its extras, while keeping your normal sign-in (its own --bare mode needs an
# API key): no skills or slash commands, no MCP servers, no hooks or custom status line, no CLAUDE.md or auto memory,
# and only the built-in tools needed for coding (change them with "tools").
MINIMAL_TOOLS = "Bash,Read,Edit,Write,Glob,Grep"
MINIMAL_ENV = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# Omni's thinking levels -> Claude Code's --effort (low | medium | high | xhigh | max; which apply depends on the model)
EFFORT = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}


class ClaudeCliError(Exception):
    pass


def find_claude(configured: Optional[str] = None) -> Optional[List[str]]:
    """The command that starts `claude`: the configured path, OMNI_CLAUDE_PATH, or `claude` on PATH. A Windows .cmd
    shim (npm install) runs through cmd /c."""
    # the native installer puts it in ~/.local/bin, which is only on PATH in terminals opened after installing
    home_bin = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe" if os.name == "nt" else "claude")
    for cand in (configured, os.environ.get("OMNI_CLAUDE_PATH"), "claude", home_bin):
        if not cand:
            continue
        exe = cand if os.path.isfile(cand) else shutil.which(cand)
        if exe:
            if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
                return [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe]
            return [exe]
    return None


def build_args(model: str, settings: Dict[str, Any], session_id: Optional[str], level: Optional[str] = None) -> List[str]:
    args = ["-p", "--output-format", "stream-json", "--verbose"]
    if model:
        args += ["--model", model]
    if level and level in EFFORT:                      # "off": no flag, so the model's own default applies
        args += ["--effort", EFFORT[level]]
    mode = str(settings.get("permissionMode") or "")
    if mode:
        if mode not in PERMISSION_MODES:
            raise ClaudeCliError(f"claudeCli.permissionMode must be one of {', '.join(PERMISSION_MODES)}")
        args += ["--permission-mode", mode]
    tools = settings.get("allowedTools")
    if isinstance(tools, list) and tools:              # one argument per rule, e.g. "Bash(git log *)" "Read"
        args += ["--allowedTools", *[str(t) for t in tools]]
    denied = settings.get("disallowedTools")
    if isinstance(denied, list) and denied:
        args += ["--disallowedTools", *[str(t) for t in denied]]
    if settings.get("appendSystemPrompt"):
        args += ["--append-system-prompt", str(settings["appendSystemPrompt"])]
    if isinstance(settings.get("extraArgs"), list):
        args += [str(a) for a in settings["extraArgs"]]
    minimal = bool(settings.get("minimal"))
    tools = settings.get("tools", MINIMAL_TOOLS if minimal else None)
    if tools is not None:                              # "" turns every built-in tool off
        args += ["--tools", ",".join(str(t) for t in tools) if isinstance(tools, list) else str(tools)]
    extra_settings = dict(settings.get("settings") or {}) if isinstance(settings.get("settings"), dict) else {}
    if minimal:
        args += ["--disable-slash-commands", "--strict-mcp-config"]
        extra_settings.setdefault("disableAllHooks", True)
    if extra_settings:
        args += ["--settings", json.dumps(extra_settings)]
    if settings.get("systemPrompt"):                   # replaces Claude Code's whole prompt, tool guidance included
        args += ["--system-prompt", str(settings["systemPrompt"])]
    if session_id:
        args += ["--resume", session_id]
    return args


# ------------------------------------------------------------------------------- asking you in Omni
class _ApprovalServer:
    """127.0.0.1 endpoint the approval MCP server (claude_approval_mcp.py) posts Claude Code's permission questions to.
    Each claude run gets its own random token, mapped to the function that asks the user."""

    def __init__(self) -> None:
        import http.server
        self.approvers: Dict[str, Any] = {}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                import hmac
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                fn = next((f for t, f in list(outer.approvers.items()) if hmac.compare_digest(t, token)), None)
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    body = {}
                if fn is None:
                    answer = {"behavior": "deny", "message": "unknown approval token"}
                else:
                    try:
                        answer = fn(str(body.get("tool_name") or ""), body.get("input") if isinstance(body.get("input"), dict) else {})
                    except Exception as e:  # never leave Claude Code waiting
                        answer = {"behavior": "deny", "message": f"Omni could not ask: {e}"}
                data = json.dumps(answer).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/approve"
        threading.Thread(target=self.server.serve_forever, daemon=True, name="omni-claude-approvals").start()


_approval_server: Optional[_ApprovalServer] = None


def approval_args(token: str) -> List[str]:
    """The flags that make Claude Code ask Omni: our MCP server plus --permission-prompt-tool."""
    global _approval_server
    with _LOCK:
        if _approval_server is None:
            _approval_server = _ApprovalServer()
        url = _approval_server.url
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_approval_mcp.py")
    import sys
    cfg = {"mcpServers": {"omni": {"command": sys.executable, "args": [script],
                                   "env": {"OMNI_APPROVAL_URL": url, "OMNI_APPROVAL_TOKEN": token}}}}
    return ["--mcp-config", json.dumps(cfg), "--permission-prompt-tool", "mcp__omni__approve", "--permission-prompts", "host"]


def describe_request(tool: str, tool_input: Dict[str, Any]) -> str:
    for key in ("command", "file_path", "path", "url", "pattern", "query"):
        if tool_input.get(key):
            return f"{tool}: {str(tool_input[key])[:300]}"
    return f"{tool} {json.dumps(tool_input)[:300]}" if tool_input else tool


def build_env(settings: Dict[str, Any], base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if base is None else base)
    if settings.get("minimal"):
        env.update(MINIMAL_ENV)
    if isinstance(settings.get("env"), dict):
        env.update({str(k): str(v) for k, v in settings["env"].items()})
    return env


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def conversation_key(context: Dict[str, Any]) -> str:
    """Which Omni conversation this is: its first user message (the same text every turn of one conversation)."""
    import hashlib
    first = next((m for m in context.get("messages") or [] if m.get("role") == "user"), None)
    return hashlib.sha256(_text(first.get("content") if first else "").encode("utf-8")).hexdigest()[:24]


def turn_prompt(context: Dict[str, Any], resuming: bool) -> str:
    """What to send: the latest user message. A new Claude Code session that starts mid-conversation (Omni was
    restarted) gets the earlier exchange as a short transcript first, so it has the context."""
    msgs = [m for m in context.get("messages") or [] if m.get("role") in ("user", "assistant")]
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    latest = _text(last_user.get("content")) if last_user else ""
    earlier = msgs[:-1] if msgs and msgs[-1] is last_user else msgs
    if resuming or not earlier:
        return latest
    lines = [f"{'User' if m['role'] == 'user' else 'Assistant'}: {_text(m.get('content')).strip()}" for m in earlier
             if _text(m.get("content")).strip()]
    history = "\n\n".join(lines)[-12000:]
    return f"Earlier in this conversation:\n\n{history}\n\nNow: {latest}" if history else latest


def _tool_line(block: Dict[str, Any]) -> str:
    args = block.get("input") or {}
    hint = next((str(args[k]) for k in ("command", "file_path", "path", "pattern", "url", "query", "description")
                 if isinstance(args, dict) and args.get(k)), "")
    return f"▸ {block.get('name', 'tool')}" + (f": {hint[:120]}" if hint else "") + "\n"


def stream_claude_cli(model, context, options, _builder_cls=None, _popen=subprocess.Popen) -> Iterator[Dict[str, Any]]:
    from .stream import AbortedError, ProviderError, _Builder
    b = (_builder_cls or _Builder)(model)
    settings = options.get("claudeCli") if isinstance(options.get("claudeCli"), dict) else {}
    cmd = find_claude(settings.get("path"))
    if cmd is None:
        raise ProviderError("The claude program was not found. Install Claude Code (npm i -g @anthropic-ai/claude-code), "
                            "sign in once by running `claude`, or set claudeCli.path in settings.", status=400)
    key = conversation_key(context)
    with _LOCK:
        session_id = _SESSIONS.get(key)
    try:
        args = build_args(str(model.get("cliModel") or model.get("id") or ""), settings, session_id, options.get("reasoning"))
    except ClaudeCliError as e:
        raise ProviderError(str(e), status=400) from None
    approver = options.get("claudeApprover")
    token = None
    if callable(approver) and settings.get("askPermission", True) is not False:
        import secrets
        token = secrets.token_urlsafe(24)
        args += approval_args(token)
        _approval_server.approvers[token] = approver           # type: ignore[union-attr]
    prompt = turn_prompt(context, resuming=bool(session_id))
    kwargs: Dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = _popen(cmd + args, cwd=options.get("cwd") or os.getcwd(), env=build_env(settings),
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **kwargs)
    except OSError as e:
        raise ProviderError(f"could not start claude: {e}", status=400) from None
    signal = options.get("signal")
    stop_watch = threading.Event()

    def kill() -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10)
            else:
                proc.kill()
        except Exception:
            pass

    if signal is not None:
        def watch() -> None:
            while not stop_watch.wait(0.2):
                if getattr(signal, "aborted", False):
                    kill()
                    return
        threading.Thread(target=watch, daemon=True, name="omni-claude-cli-abort").start()
    stderr_box: List[str] = []
    threading.Thread(target=lambda: stderr_box.append(proc.stderr.read() if proc.stderr else ""), daemon=True).start()
    yield {"type": "start"}
    error: Optional[str] = None
    try:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except OSError:
            pass
        got_text = False
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type")
            if t == "system" and ev.get("session_id"):
                with _LOCK:
                    _SESSIONS[key] = str(ev["session_id"])
            elif t == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        got_text = True
                        yield b.text(block["text"])
                    elif block.get("type") == "thinking" and block.get("thinking"):
                        yield b.thinking(block["thinking"], None)
                    elif block.get("type") == "tool_use":
                        yield b.thinking(_tool_line(block), None)
            elif t == "result":
                if ev.get("session_id"):
                    with _LOCK:
                        _SESSIONS[key] = str(ev["session_id"])
                usage = ev.get("usage") or {}
                b.usage["input"] = int(usage.get("input_tokens") or 0)
                b.usage["output"] = int(usage.get("output_tokens") or 0)
                b.usage["cacheRead"] = int(usage.get("cache_read_input_tokens") or 0)
                b.usage["cacheWrite"] = int(usage.get("cache_creation_input_tokens") or 0)
                if ev.get("is_error") or str(ev.get("subtype") or "").startswith("error"):
                    error = str(ev.get("result") or ev.get("subtype") or "Claude Code reported an error")
                elif not got_text and isinstance(ev.get("result"), str) and ev["result"].strip():
                    yield b.text(ev["result"].strip())
        proc.wait(timeout=30)
    finally:
        stop_watch.set()
        if token and _approval_server is not None:
            _approval_server.approvers.pop(token, None)
        if proc.poll() is None:
            kill()
    if signal is not None and getattr(signal, "aborted", False):
        raise AbortedError()
    if error:
        raise ProviderError(f"Claude Code: {error[:500]}", status=400)
    if proc.returncode not in (0, None):
        detail = (stderr_box[0] if stderr_box else "").strip()[-500:] or f"exit code {proc.returncode}"
        if "login" in detail.lower() or "auth" in detail.lower():
            detail += " - run `claude` in a terminal once to sign in"
        raise ProviderError(f"Claude Code exited with an error: {detail}", status=400)
    yield {"type": "done", "message": b.message()}


def forget_sessions() -> None:
    with _LOCK:
        _SESSIONS.clear()
