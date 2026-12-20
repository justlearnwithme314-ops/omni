"""`claude-cli`: use the official Claude Code program (`claude`) as a model in Omni.

    /model -> claude-cli -> haiku | sonnet | opus

Each turn runs the unmodified `claude` program in the session's folder - `claude -p --output-format stream-json
--verbose --model <model>` with your message on standard input - exactly as you would from a terminal or a script,
signed in the way you signed in to Claude Code yourself. Omni never reads, stores or forwards Claude Code's
credentials.

One `claude` program stays open for the whole Omni conversation (`--input-format stream-json`): each message is
written to it, so there is no start-up or reload per turn, and its answer streams in as it is written
(`--include-partial-messages`). Which Claude Code session belongs to which Omni conversation is saved in
`claude-cli-sessions.json` in the agent folder, so after Omni restarts the next message continues the same Claude
Code session (`--resume <session id>`) with all its context, tool results included. A program is started again
(resuming the session) when the model, thinking level or claudeCli settings change, after a stop (esc), or after
`idleMinutes` without a message.

Claude Code works with its own tools and its own permission rules, and Omni shows its answer, with its reasoning
(thinking summaries: Claude Code streams thinking empty unless `showThinkingSummaries` is on, which Omni sets) and the
tools it used shown as thinking lines - each with how long it took and whether it failed, subagents' tools and words
indented under them - and what it is doing right now (waiting for the model, thinking, which tool since when) in the
status bar. Omni's system prompt is not sent to it. The active profile's own Omni tools (todo, memory,
web_search, task, ...) are offered to it through Omni's MCP server as `mcp__omni__<name>` and run inside Omni, with
the profile's gates and hooks - except Omni's file/shell tools (Claude Code has its own), codemode/tool_search and
cycle_memory (Claude Code compacts its own context). Claude Code asks before using them unless your permission mode
or allowedTools ("mcp__omni" = all of them) allows them.

Images you paste or attach in Omni are sent along with your message. The profile's own instructions
(APPEND_SYSTEM.md, prompt_append, capability notes) follow Claude Code's system prompt via
--append-system-prompt-file, together with appendSystemPrompt; Claude Code records that prompt on a conversation's
first request, so a change applies from the next conversation ("profilePrompt": false turns this off).

Usage: Claude Code's end-of-turn totals add up every API call of the turn (each tool round re-reads the whole
context), so Omni records the last call's usage - the real context size - with the totals kept as `turnUsage`, and
takes the context window Claude Code reports for the model (often 1M) instead of a fixed 200k.

Settings (`settings.json` -> "claudeCli", all optional; a profile may set its own "claudeCli" defaults, such as its
subagents in "agents", and settings.json wins over them key by key, its "agents" added to the profile's):

    "claudeCli": {
      "path": "C:/Users/me/AppData/Roaming/npm/claude.cmd",   # when `claude` is not on PATH
      "permissionMode": "default",       # default | acceptEdits | plan | auto | dontAsk | bypassPermissions
      "allowedTools": ["Read", "Bash(git log *)"],   # passed as --allowedTools, one rule each
      "disallowedTools": ["Bash(rm *)"],             # passed as --disallowedTools
      "appendSystemPrompt": "",          # passed as --append-system-prompt
      "minimal": false,                  # true: no skills, slash commands, MCP, hooks, CLAUDE.md or auto memory
      "claudeMd": false,                 # with minimal: true still loads CLAUDE.md files (the gamedev profile sets it)
      "tools": "Bash,Read,Edit,Write,Glob,Grep",   # built-in tools (--tools); "" = none; minimal's default shown
      "settings": {},                    # extra Claude Code settings, passed as --settings
      "systemPrompt": "",                # replaces Claude Code's system prompt entirely (--system-prompt)
      "env": {},                         # extra environment variables for claude
      "extraArgs": [],
      "persistent": true,                # false: a new claude program per message (the older way)
      "partialMessages": true,           # false: show each message only when it is complete
      "idleMinutes": 30,                 # close a kept-open claude after this long without a message
      "omniTools": true,                 # false: none of Omni's tools; or a list of names to offer
      "profilePrompt": true,             # false: do not add the profile's instructions to Claude Code's prompt
      "thinkingSummaries": true,         # false: no showThinkingSummaries (thinking then arrives empty)
      "diffPreviewLines": 10,            # changed lines shown under each edit, coloured; 0 = only the +/- counts
      "subagentText": true,              # false: show only subagents' tool calls, not what they say (--forward-subagent-text)
      # token efficiency (every API call re-sends the whole conversation; 0/false = Claude Code's own default)
      "compactWindow": 200000,           # Claude Code compacts near this many tokens (min 100000; its default ~1M)
      "bashOutputChars": 20000,          # BASH_MAX_OUTPUT_LENGTH
      "mcpOutputTokens": 10000,          # MAX_MCP_OUTPUT_TOKENS (Omni's tools' results)
      "subagents": true,                 # a cheap `scout` subagent (scoutModel, default haiku) to delegate reading to
      "scoutModel": "haiku", "agents": {},   # more subagents: Claude Code's --agents format
      "backgroundTasks": false,          # true: let subagents/commands run past the end of a turn
      "efficiencyNote": true             # a short note asking the model to delegate and keep output small
    }

`/compact` in Omni compacts the Claude Code session itself (a short `claude --resume` running `/compact`); Omni's
own automatic compaction is off for these models, since Claude Code compacts at compactWindow by itself.

`/claude-minimal on|off` switches minimal mode and saves it.

When Omni has a window, Claude Code's permission questions come to you there (allow once, allow that tool for the
rest of the session, or deny) through a small approval tool Omni gives it (`--permission-prompt-tool`); set
"askPermission": false to turn that off. Without a window (omni -p), questions are refused. Allow what you trust with `permissionMode` or `allowedTools`; nothing is allowed by default.
`/claude-permissions` picks the mode and saves it to settings.json. Omni's thinking level (shift+tab) is passed as
`--effort`; "off" passes `--effort low`, the least thinking Claude Code allows.

Whether using a Claude subscription this way is within Anthropic's terms is for you to judge: their pages say
subscription use is for "ordinary use of Claude Code" and prohibit routing third-party traffic against subscription
limits. Signing Claude Code in with a Console API key avoids the question.
"""
from __future__ import annotations

import atexit
import collections
import json
import os
import queue
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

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
MINIMAL_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Agent"

# ---- token efficiency. Every API call re-sends the whole conversation, so its size is what costs most.
COMPACT_WINDOW = 200_000        # Claude Code compacts when the context nears this (its own default follows the 1M window)
BASH_OUTPUT_CHARS = 20_000      # Claude Code's default is 30k
MCP_OUTPUT_TOKENS = 10_000      # Omni's tools' results (Claude Code's default is 25k)
SCOUT = {"description": "Cheap, fast helper for broad searches and for reading many or large files. Give it a precise "
                        "question; it returns a short summary with file paths and line numbers.",
         "prompt": "Find exactly what you are asked. Use Glob/Grep first, read only the relevant parts (offset/limit). "
                   "Reply in at most 15 lines: the answer, with file:line references. No preamble.",
         "tools": ["Read", "Glob", "Grep", "Bash"], "model": "haiku"}
EFFICIENCY_NOTE = (
    "Token budget: every tool call re-sends this whole conversation, so keep it small. Delegate broad searches and "
    "reading of many or large files to the `scout` subagent (Agent tool) and work from its summary. Read only what you "
    "need (Grep, offset/limit) rather than whole files; trim command output (head, tail, grep, quiet flags). Batch "
    "independent commands into one call, do not re-read a file you just edited, and run long test suites once, at "
    "the end, rather than repeatedly.")
# Omni tools not offered to Claude Code: it has its own file/shell tools, codemode/tool_search are Omni's own model
# plumbing, and cycle_memory / checkpoint / rewind edit Omni's copy of the chat, not Claude Code's own context (so for
# Claude Code they would only cost two tool calls and leave it believing it freed context it did not)
NOT_BRIDGED = frozenset({"read", "bash", "edit", "write", "grep", "find", "ls", "codemode", "tool_search", "cycle_memory",
                         "checkpoint", "rewind"})
MINIMAL_ENV = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# Omni's thinking levels -> Claude Code's --effort (low | medium | high | xhigh | max; which apply depends on the model).
# Claude Code has no way to turn thinking off (MAX_THINKING_TOKENS=0, CLAUDE_CODE_DISABLE_THINKING and
# alwaysThinkingEnabled false all still think, tested with 2.1.345), so "off" is the least it allows: low effort.
EFFORT = {"off": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}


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
    if level and level in EFFORT:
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
    if settings.get("thinkingSummaries", True) is not False:
        # without it Claude Code streams every thinking block empty (only the signature), so Omni had no reasoning to show
        extra_settings.setdefault("showThinkingSummaries", True)
    if extra_settings:
        args += ["--settings", json.dumps(extra_settings)]
    if settings.get("subagents", True) is not False:   # a cheap helper the model can delegate reading/searching to
        agents = {"scout": dict(SCOUT, model=str(settings.get("scoutModel") or "haiku"))}
        if isinstance(settings.get("agents"), dict):
            agents.update(settings["agents"])
        args += ["--agents", json.dumps(agents)]
    if settings.get("subagentText", True) is not False:  # what subagents say and think, not only their tool calls
        args += ["--forward-subagent-text"]
    if settings.get("systemPrompt"):                   # replaces Claude Code's whole prompt, tool guidance included
        args += ["--system-prompt", str(settings["systemPrompt"])]
    if session_id:
        args += ["--resume", session_id]
    return args


# ------------------------------------------------------------------------------- asking you in Omni
class _ApprovalServer:
    """127.0.0.1 endpoint the MCP server (claude_approval_mcp.py) talks to. Each claude run gets its own random token,
    mapped to the function that asks the user (/approve) and to the bridge that lists and runs Omni's own tools
    (/tools, /call)."""

    def __init__(self) -> None:
        import http.server
        self.approvers: Dict[str, Any] = {}
        self.bridges: Dict[str, Any] = {}
        self.controls: Dict[str, Any] = {}     # token -> the session's control handler (omni_* tools)
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                pass

            def _find(self, table: Dict[str, Any]) -> Any:
                import hmac
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                return next((f for t, f in list(table.items()) if hmac.compare_digest(t, token)), None)

            def do_POST(self) -> None:  # noqa: N802
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                path = self.path.split("?")[0].rstrip("/")
                answer: Any
                if path.endswith("/control"):
                    fn = self._find(outer.controls)
                    try:
                        answer = fn(body) if fn is not None else {"text": "Omni control is not enabled for this run.", "isError": True}
                    except Exception as e:  # never leave Claude Code waiting
                        answer = {"text": f"Omni control failed: {type(e).__name__}: {e}", "isError": True}
                elif path.endswith("/tools"):
                    bridge = self._find(outer.bridges)
                    try:
                        answer = {"tools": bridge.list() if bridge is not None else []}
                    except Exception as e:
                        answer = {"tools": [], "error": str(e)}
                elif path.endswith("/call"):
                    bridge = self._find(outer.bridges)
                    if bridge is None:
                        answer = {"content": [{"type": "text", "text": "unknown token"}], "isError": True}
                    else:
                        try:
                            answer = bridge.call(str(body.get("name") or ""),
                                                 body.get("arguments") if isinstance(body.get("arguments"), dict) else {})
                        except Exception as e:  # never leave Claude Code waiting
                            answer = {"content": [{"type": "text", "text": f"Omni tool failed: {type(e).__name__}: {e}"}],
                                      "isError": True}
                else:
                    fn = self._find(outer.approvers)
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

    def forget(self, token: Optional[str]) -> None:
        if token:
            self.approvers.pop(token, None)
            self.bridges.pop(token, None)
            self.controls.pop(token, None)


_approval_server: Optional[_ApprovalServer] = None


def approval_args(token: str, ask: bool = True, control: bool = False) -> List[str]:
    """The flags that connect Claude Code to Omni: our MCP server (Omni's tools, and the `approve` tool) plus, when
    the user is asked, --permission-prompt-tool."""
    global _approval_server
    with _LOCK:
        if _approval_server is None:
            _approval_server = _ApprovalServer()
        url = _approval_server.url
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_approval_mcp.py")
    import sys
    cfg = {"mcpServers": {"omni": {"command": sys.executable, "args": [script],
                                   "env": {"OMNI_APPROVAL_URL": url, "OMNI_APPROVAL_TOKEN": token,
                                           **({"OMNI_CONTROL": "1"} if control else {})}}}}
    args = ["--mcp-config", json.dumps(cfg)]
    if ask:
        args += ["--permission-prompt-tool", "mcp__omni__approve", "--permission-prompts", "host"]
    return args


def describe_request(tool: str, tool_input: Dict[str, Any]) -> str:
    for key in ("command", "file_path", "path", "url", "pattern", "query"):
        if tool_input.get(key):
            return f"{tool}: {str(tool_input[key])[:300]}"
    return f"{tool} {json.dumps(tool_input)[:300]}" if tool_input else tool


def efficiency_env(settings: Dict[str, Any]) -> Dict[str, str]:
    """Claude Code limits that keep the context small (each 0/false leaves Claude Code's own default)."""
    out: Dict[str, str] = {}
    window = settings.get("compactWindow", COMPACT_WINDOW)
    if window:
        out["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(max(100_000, int(window)))      # Claude Code's minimum
    if settings.get("backgroundTasks", False) is not True:
        out["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"   # subagents finish inside the turn, not after Omni moved on
    for key, env_name, default in (("bashOutputChars", "BASH_MAX_OUTPUT_LENGTH", BASH_OUTPUT_CHARS),
                                   ("mcpOutputTokens", "MAX_MCP_OUTPUT_TOKENS", MCP_OUTPUT_TOKENS)):
        v = settings.get(key, default)
        if v:
            out[env_name] = str(int(v))
    return out


def build_env(settings: Dict[str, Any], base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if base is None else base)
    if settings.get("minimal"):
        env.update(MINIMAL_ENV)
        if settings.get("claudeMd") is True:           # minimal, but still the project's CLAUDE.md (its build commands)
            env.pop("CLAUDE_CODE_DISABLE_CLAUDE_MDS", None)
    env.update(efficiency_env(settings))
    if isinstance(settings.get("env"), dict):
        env.update({str(k): str(v) for k, v in settings["env"].items()})
    return env


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def conversation_key(context: Dict[str, Any]) -> str:
    """Fallback when Omni gives no session id: a hash of the first user message. Two conversations that start with
    the same words share it, so Omni passes its own session id (options["sessionKey"]) instead."""
    import hashlib
    first = next((m for m in context.get("messages") or [] if m.get("role") == "user"), None)
    return hashlib.sha256(_text(first.get("content") if first else "").encode("utf-8")).hexdigest()[:24]


def turn_prompt(context: Dict[str, Any], resuming: bool) -> str:
    """What to send: everything new since Claude Code's last answer - your message plus anything Omni or its
    extensions added after it (they arrive as user messages too), in order. A new Claude Code session that starts
    mid-conversation (nothing saved to resume) gets the earlier exchange as a short transcript first."""
    msgs = [m for m in context.get("messages") or [] if m.get("role") in ("user", "assistant")]
    cut = len(msgs)
    while cut > 0 and msgs[cut - 1].get("role") == "user":
        cut -= 1
    new = [_text(m.get("content")).strip() for m in msgs[cut:]]
    latest = "\n\n".join(t for t in new if t)
    earlier = msgs[:cut]
    if resuming or not earlier:
        return latest
    lines = [f"{'User' if m['role'] == 'user' else 'Assistant'}: {_text(m.get('content')).strip()}" for m in earlier
             if _text(m.get("content")).strip()]
    history = "\n\n".join(lines)[-12000:]
    return f"Earlier in this conversation:\n\n{history}\n\nNow: {latest}" if history else latest


def turn_images(context: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Images in the new messages (pasted or attached in Omni), as Claude Code's input blocks."""
    msgs = [m for m in context.get("messages") or [] if m.get("role") in ("user", "assistant")]
    cut = len(msgs)
    while cut > 0 and msgs[cut - 1].get("role") == "user":
        cut -= 1
    out = []
    for m in msgs[cut:]:
        content = m.get("content")
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "image" and b.get("data"):
                out.append({"type": "image", "source": {"type": "base64", "media_type": b.get("mimeType") or "image/png",
                                                        "data": b["data"]}})
    return out


def _one(v: Any, n: int = 140) -> str:
    """One line, at most n characters."""
    t = " ".join(str(v).split())
    return t if len(t) <= n else t[:n - 1] + "…"


def _short_path(path: Any, cwd: str = "") -> str:
    p = str(path or "")
    if cwd and p:
        try:
            if os.path.isabs(p) and os.path.commonpath([os.path.abspath(p), os.path.abspath(cwd)]) == os.path.abspath(cwd):
                p = os.path.relpath(p, cwd)
        except ValueError:                              # another drive
            pass
    return p.replace("\\", "/")


def _nlines(v: Any) -> int:
    return len(str(v or "").splitlines())             # "a\nb\n" is two lines


def _tool_label(block: Dict[str, Any], cwd: str = "") -> str:
    """What a tool call does, in one line: the command and its description, the file and line range read, how many
    lines an edit removes and adds, the pattern searched and where, which subagent does what."""
    name = str(block.get("name") or "tool")
    a = block.get("input") if isinstance(block.get("input"), dict) else {}
    path = _short_path(a.get("file_path") or a.get("notebook_path") or a.get("path") or "", cwd)
    if name == "Bash":
        out = f"Bash: {_one(a.get('command', ''))}"
        if a.get("description"):
            out += f"  — {_one(a['description'], 80)}"
        return out + ("  (background)" if a.get("run_in_background") else "")
    if name == "Read":
        rng = ""
        if a.get("offset") or a.get("limit"):
            start = int(a.get("offset") or 1)
            rng = f":{start}" + (f"-{start + int(a['limit']) - 1}" if a.get("limit") else "+")
        elif a.get("pages"):
            rng = f" (pages {a['pages']})"
        return f"Read: {path}{rng}"
    if name == "Edit":                                  # the exact +/- and the changed lines come with the result
        return f"Edit: {path}" + (" (every match)" if a.get("replace_all") else "")
    if name == "MultiEdit":
        return f"Edit: {path} ({len(a.get('edits') or [])} edits)"
    if name == "Write":
        return f"Write: {path} ({_nlines(a.get('content'))} lines)"
    if name == "Grep":
        where = f" in {path}" if path else ""
        filt = "".join(f" {k}={a[k]}" for k in ("glob", "type") if a.get(k))
        return f"Grep: /{_one(a.get('pattern', ''), 80)}/{where}{filt}" + (f" ({a['output_mode']})" if a.get("output_mode") else "")
    if name == "Glob":
        return f"Glob: {a.get('pattern', '')}" + (f" in {path}" if path else "")
    if name in ("Agent", "Task"):
        return f"Agent({a.get('subagent_type') or 'general'}): {_one(a.get('description') or a.get('prompt') or '', 100)}"
    if name == "WebFetch":
        return f"WebFetch: {a.get('url', '')}"
    if name == "WebSearch":
        return f"WebSearch: {_one(a.get('query', ''), 100)}"
    if name == "Skill":
        return f"Skill: {a.get('skill') or a.get('name') or ''}"
    if name.startswith("mcp__"):
        _, server, tool = (name.split("__", 2) + ["", ""])[:3]
        name = f"{server} {tool}" if server == "omni" else f"{server}/{tool}"
    hint = next((a[k] for k in ("command", "file_path", "path", "pattern", "url", "query", "description", "goal", "prompt")
                 if a.get(k)), None)
    if hint is None and a:
        hint = json.dumps(a, ensure_ascii=False)
    return name + (f": {_one(hint, 120)}" if hint else "")


def _tool_line(block: Dict[str, Any]) -> str:
    return "▸ " + _tool_label(block) + "\n"


def _secs(t: float) -> str:
    return f"{t:.1f}s" if t < 60 else f"{int(t // 60)}m{int(t % 60):02d}s"


def _result_body(block: Dict[str, Any]) -> str:
    c = block.get("content")
    return c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [] if isinstance(x, dict))


def _result_text(block: Dict[str, Any]) -> str:
    """The first line of a failed tool's output (with the line after "Exit code N", which says what failed)."""
    lines = [" ".join(ln.split()) for ln in _result_body(block).splitlines() if ln.strip()]
    if not lines:
        return ""
    head = lines[0]
    if head.lower().startswith("exit code") and len(lines) > 1:
        head += " · " + lines[1]
    return head[:160]


def _result_stats(name: str, block: Dict[str, Any]) -> str:
    """How much a finished tool returned: output lines of a command, lines read, matches found."""
    body = _result_body(block).strip()
    n = len([ln for ln in body.splitlines() if ln.strip()]) if body else 0
    if name == "Bash":
        return f"{n} line{'s' * (n != 1)} of output" if n else "no output"
    if name == "Read":
        return f"{n} line{'s' * (n != 1)}"
    if name in ("Grep", "Glob"):
        return f"{n} result{'s' * (n != 1)}" if n and not body.lower().startswith(("no matches", "no files")) else "nothing found"
    return ""


EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
DIFF_PREVIEW_LINES = 10         # changed lines shown under an edit (claudeCli.diffPreviewLines; 0 = counts only)
DIFF_LINE_CHARS = 160


def _tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _diff_rows(result: Any, name: str, args: Dict[str, Any]) -> Optional[Tuple[int, int, List[Tuple[str, Optional[int], str]]]]:
    """(added, removed, rows) for a finished edit; rows are (sign, line number, text) with sign "-", "+", " " (one line
    of context around each change) or "…" (a gap between changes). From Claude Code's own patch (tool_use_result:
    structuredPatch, or a new file's content), else worked out from the call's old and new text (no line numbers)."""
    rows: List[Tuple[str, Optional[int], str]] = []
    if isinstance(result, dict) and isinstance(result.get("structuredPatch"), list) and (
            result["structuredPatch"] or result.get("type") != "create"):
        added = removed = 0
        for hunk in result["structuredPatch"]:
            if not isinstance(hunk, dict):
                continue
            old_no, new_no = int(hunk.get("oldStart") or 1), int(hunk.get("newStart") or 1)
            lines = [str(x) for x in hunk.get("lines") or []]
            changed = [i for i, ln in enumerate(lines) if ln[:1] in "-+"]
            keep = {j for i in changed for j in (i - 1, i, i + 1)}
            last = None
            for i, ln in enumerate(lines):
                sign, text = (ln[:1] or " "), ln[1:]
                if i in keep:
                    if rows and last is not None and i != last + 1:
                        rows.append(("…", None, ""))
                    elif rows and last is None:                # a new hunk
                        rows.append(("…", None, ""))
                    rows.append((sign if sign in "-+" else " ", old_no if sign == "-" else new_no, text))
                    last = i
                if sign == "-":
                    old_no, removed = old_no + 1, removed + 1
                elif sign == "+":
                    new_no, added = new_no + 1, added + 1
                else:
                    old_no, new_no = old_no + 1, new_no + 1
        return added, removed, rows
    if isinstance(result, dict) and result.get("type") == "create" and isinstance(result.get("content"), str):
        lines = result["content"].splitlines()
        return len(lines), 0, [("+", i, ln) for i, ln in enumerate(lines, 1)]
    if name == "Write" and isinstance(args.get("content"), str):
        lines = args["content"].splitlines()
        return len(lines), 0, [("+", i, ln) for i, ln in enumerate(lines, 1)]
    edits = args.get("edits") if name == "MultiEdit" and isinstance(args.get("edits"), list) else [args]
    pairs = [(str(e.get("old_string") or ""), str(e.get("new_string") or "")) for e in edits
             if isinstance(e, dict) and ("old_string" in e or "new_string" in e)]
    if not pairs:
        return None
    import difflib
    added = removed = 0
    for old, new in pairs:
        if rows:
            rows.append(("…", None, ""))
        for ln in difflib.ndiff(old.splitlines(), new.splitlines()):
            if ln[:2] in ("- ", "+ "):
                rows.append((ln[0], None, ln[2:]))
                added, removed = added + (ln[0] == "+"), removed + (ln[0] == "-")
    return added, removed, rows


def _diff_lines(rows: List[Tuple[str, Optional[int], str]], limit: int, lead: str = "") -> str:
    """The preview under an edit: `┊-   12 old text` / `┊+   12 new text`, at most `limit` changed lines."""
    out, shown, width = [], 0, max((len(str(n)) for _, n, _ in rows if n), default=1)
    for i, (sign, no, text) in enumerate(rows):
        if sign in "-+":
            if shown >= limit:
                more = sum(1 for r in rows[i:] if r[0] in "-+")
                out.append(f"{lead}  ┊… {more} more changed line{'s' * (more != 1)}\n")
                break
            shown += 1
        elif sign == " " and shown >= limit:
            continue
        if sign == "…":
            if out:
                out.append(f"{lead}  ┊… {'':>{width}}\n")
            continue
        text = text.expandtabs(4).rstrip("\r")
        if len(text) > DIFF_LINE_CHARS:
            text = text[:DIFF_LINE_CHARS - 1] + "…"
        out.append(f"{lead}  ┊{sign} {str(no) if no else '':>{width}} {text}\n")
    while out and out[-1].lstrip(" ").startswith("┊… ") and not out[-1].strip().endswith(("line", "lines")):
        out.pop()                                       # no gap marker at the end
    return "".join(out)


PLAN_TOOLS = {"TodoWrite", "mcp__omni__todo", "todo"}
PLAN_MARK = {"completed": "✓", "in_progress": "▸", "pending": "☐", "cancelled": "–"}

SUB = "  ↳ "                    # prefix of a subagent's lines
SUB_TEXT_CHARS = 600            # a subagent's text/thinking shown per block (its full report reaches the main agent)
SLOW_TOOL = 2.0                 # a finished tool whose line was already closed gets its own line from this many seconds


# every edit Claude Code made, per Omni conversation (for /changes): file, +/- counts, the full diff rows, who made it
CHANGES: Dict[str, List[Dict[str, Any]]] = {}
MAX_CHANGES = 500


def record_change(key: Optional[str], change: Dict[str, Any]) -> None:
    if not key:
        return
    with _LOCK:
        lst = CHANGES.setdefault(key, [])
        lst.append(change)
        del lst[:-MAX_CHANGES]


def session_changes(key: Optional[str]) -> List[Dict[str, Any]]:
    with _LOCK:
        return list(CHANGES.get(key or "", []))


def full_diff(change: Dict[str, Any]) -> List[str]:
    """All of an edit's changed lines, numbered (the transcript shows only the first few)."""
    return _diff_lines(change.get("rows") or [], 100000).rstrip("\n").split("\n")


class _Feed:
    """Turns Claude Code's stream into what Omni shows: the thinking, one line per tool call saying exactly what it does
    and then how long it took and what came back or why it failed (on the same line when nothing came in between),
    the plan with the step being worked on, subagents' tools and words indented, and the current activity
    (`{"type": "activity"}`: waiting for the model, thinking, which tool runs since when, the plan) for the status bar,
    so a long tool call shows as running rather than stuck."""

    def __init__(self, b: Any, cwd: str = "", diff_lines: int = DIFF_PREVIEW_LINES):
        self.b = b
        self.key: Optional[str] = None                  # the Omni conversation, for /changes
        self.cwd = cwd
        self.diff_lines = diff_lines
        self.pending: Dict[str, Dict[str, Any]] = {}   # tool_use_id -> label, name, start, sub
        self.open: Optional[str] = None                 # the tool whose line waits for its result
        self.nl = True                                  # the thinking text so far ends a line
        self.phase, self.label, self.since = "starting", "", time.time()
        self.summary = ""
        self.plan: List[Dict[str, Any]] = []            # [{"id", "content", "status"}] from TodoWrite / Omni's todo
        self._last: Any = None
        # for the turn's summary line and the status bar
        self.started = time.time()
        self.counts: Dict[str, int] = {}                # tool name -> calls (subagents' included)
        self.files: set = set()                         # files edited or written
        self.added = self.removed = self.failed = 0
        self.bg: Dict[str, Dict[str, Any]] = {}         # background task id -> description, start
        self.think_tokens = 0                           # Claude Code's estimate for the thinking now being written
        self.retry = ""                                 # "API retry 2/10 (overloaded)" while Claude Code waits to retry
        self.calls = self.out_tokens = 0
        self.cost = 0.0
        self.denied: List[str] = []
        self.warned_limit = False

    def _last_is_thinking(self) -> bool:
        content = getattr(self.b, "content", None)
        return bool(content) and content[-1].get("type") == "thinking"

    def think(self, s: str, line: bool = False) -> Dict[str, Any]:
        if (self.open is not None or (line and not self.nl)) and self._last_is_thinking():
            s = "\n" + s                                # close the tool line or the sentence before this line
        self.open = None
        self.nl = s.endswith("\n")
        return self.b.thinking(s, None)

    def text(self, s: str) -> Dict[str, Any]:
        self.open, self.nl = None, True                 # a text block starts; the open tool line stays as it is
        return self.b.text(s)

    def sub_words(self, s: str) -> Optional[Dict[str, Any]]:
        s = s.strip()
        if not s:
            return None
        if len(s) > SUB_TEXT_CHARS:
            s = s[:SUB_TEXT_CHARS].rstrip() + " …"
        return self.think("".join(SUB + ln + "\n" for ln in s.splitlines() if ln.strip()), line=True)

    # -- the plan
    def _plan_update(self, name: str, a: Dict[str, Any]) -> Optional[str]:
        """Apply a TodoWrite / todo call to the plan; the lines that show the change (None: not a plan change)."""
        todos = a.get("todos")
        if not isinstance(todos, list):
            return None
        old = [dict(t) for t in self.plan]
        merge = bool(a.get("merge")) and name != "TodoWrite"
        by_id = {t["id"]: t for t in old} if merge else {}
        order = [t["id"] for t in old] if merge else []
        for i, raw in enumerate(todos):
            if not isinstance(raw, dict):
                continue
            tid = str(raw.get("id") or (raw.get("content") if name == "TodoWrite" else None) or len(order) + 1)
            prev = by_id.get(tid, {})
            by_id[tid] = {"id": tid, "content": _one(raw.get("content") or prev.get("content") or "", 90),
                          "status": str(raw.get("status") or prev.get("status") or "pending"),
                          "active": _one(raw.get("activeForm") or "", 90)}
            if tid not in order:
                order.append(tid)
        self.plan = [by_id[i] for i in order]
        done = sum(1 for t in self.plan if t["status"] == "completed")
        now = next((t for t in self.plan if t["status"] == "in_progress"), None)
        head = f"☰ plan {done}/{len(self.plan)} done"
        if [t["content"] for t in old] != [t["content"] for t in self.plan]:     # new or changed steps: all of them
            return head + "\n" + "".join(f"   {PLAN_MARK.get(t['status'], '☐')} {i}. {t['content']}\n"
                                         for i, t in enumerate(self.plan, 1))
        before = {t["id"]: t["status"] for t in old}
        finished = [t["content"] for t in self.plan if t["status"] == "completed" and before.get(t["id"]) != "completed"]
        out = head + "".join(f" · ✓ {c}" for c in finished)
        if now is not None:
            out += f" · now step {self.plan.index(now) + 1}: {now['active'] or now['content']}"
        return out + "\n"

    def tool_start(self, block: Dict[str, Any], sub: bool) -> List[Dict[str, Any]]:
        name = str(block.get("name") or "")
        tid = str(block.get("id") or "")
        plan_lines = self._plan_update(name, block.get("input") or {}) if name in PLAN_TOOLS and not sub else None
        if plan_lines is not None:                      # the plan instead of a JSON blob
            ev = self.think(plan_lines, line=True)
            if tid:
                self.pending[tid] = {"label": "updating the plan", "name": name, "start": time.time(), "sub": sub, "quiet": True}
            return [ev, *self.activity("tool")]
        label = _tool_label(block, self.cwd)
        short = name[len("mcp__omni__"):] if name.startswith("mcp__omni__") else name
        self.counts[short] = self.counts.get(short, 0) + 1
        self.retry = ""
        ev = self.think((SUB if sub else "") + "▸ " + label, line=True)   # no newline yet: the result goes after it
        self.nl = False
        if tid:
            self.open = tid
            self.pending[tid] = {"label": label, "name": name, "start": time.time(), "sub": sub,
                                 "args": block.get("input") if name in EDIT_TOOLS and isinstance(block.get("input"), dict) else None}
        return [ev, *self.activity("tool")]

    def tool_end(self, block: Dict[str, Any], result: Any = None) -> List[Dict[str, Any]]:
        """A tool finished. `result` is Claude Code's structured result for it (tool_use_result), when it sent one."""
        p = self.pending.pop(str(block.get("tool_use_id") or ""), None)
        if p is None:
            return []
        dt = time.time() - p["start"]
        err = bool(block.get("is_error"))
        out: List[Dict[str, Any]] = []
        if p.get("quiet") and not err:
            return out + self.activity("requesting" if not self.pending else None)
        diff = None if err or p.get("args") is None else _diff_rows(result, p["name"], p["args"])
        self.failed += err
        if diff is not None:                            # an edit: exactly how many lines, and which
            stats = f"+{diff[0]} −{diff[1]}" if diff[1] else f"+{diff[0]}"
            path = (result.get("filePath") if isinstance(result, dict) else None) or p["args"].get("file_path") \
                or p["args"].get("notebook_path") or ""
            self.files.add(str(path))
            self.added, self.removed = self.added + diff[0], self.removed + diff[1]
            record_change(self.key, {"file": str(path), "tool": p["name"], "added": diff[0], "removed": diff[1],
                                     "rows": diff[2], "agent": "subagent" if p["sub"] else "main", "at": time.time()})
        else:
            stats = "" if err else _result_stats(p["name"], block)
        note = f" {_result_text(block)}" if err else (f" · {stats}" if stats else "")
        mark = "✗" if err else "✓"
        lead = SUB if p["sub"] else ""
        preview = _diff_lines(diff[2], self.diff_lines, lead) if diff is not None and self.diff_lines > 0 else ""
        if self.open == block.get("tool_use_id") and self._last_is_thinking():
            out.append(self.b.thinking(f"  {mark} {_secs(dt)}{note}\n{preview}", None))
            self.open, self.nl = None, True
        elif err or dt >= SLOW_TOOL or diff is not None:
            out.append(self.think(f"{lead}  {mark} {p['label'][:60]} · {_secs(dt)}{note}\n{preview}", line=True))
        out += self.activity("requesting" if not self.pending else None)
        return out

    # -- what Claude Code reports besides the model's own stream ---------------------------------------------------
    def system(self, ev: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Background tasks, thinking-token estimates, API retries and the end-of-turn summary."""
        st, out = ev.get("subtype"), []
        if st == "task_started" and ev.get("is_backgrounded"):
            desc = str(ev.get("description") or ev.get("task_type") or "task")[:80]
            self.bg[str(ev.get("task_id"))] = {"desc": desc, "start": time.time()}
            out.append(self.think(f"⧗ background: {desc}\n", line=True))
        elif st == "task_notification" and str(ev.get("task_id")) in self.bg:
            t = self.bg.pop(str(ev.get("task_id")))
            status = str(ev.get("status") or "completed")
            mark = "✓" if status == "completed" else "✗"
            out.append(self.think(f"{mark} background {'done' if status == 'completed' else status}: {t['desc']} · "
                                  f"{_secs(time.time() - t['start'])}\n", line=True))
        elif st == "background_tasks_changed" and isinstance(ev.get("tasks"), list):
            live = {str(t.get("task_id")) for t in ev["tasks"] if isinstance(t, dict)}
            for tid in [k for k in self.bg if k not in live]:
                self.bg.pop(tid)                        # finished without a notification (killed, or the turn ended)
        elif st == "thinking_tokens":
            self.think_tokens = int(ev.get("estimated_tokens") or 0)
        elif st == "api_retry":
            n, top = ev.get("attempt"), ev.get("max_retries")
            why = str(ev.get("error") or ev.get("error_status") or "").strip()[:60]
            delay = ev.get("retry_delay_ms")
            self.retry = f"API retry {n}/{top}" + (f" in {_secs(float(delay) / 1000)}" if delay else "") + (f" ({why})" if why else "")
            out.append(self.think(f"↻ {self.retry}\n", line=True))
        elif st == "post_turn_summary" and str(ev.get("needs_action") or "").strip():
            out.append(self.think(f"⚑ needs you: {str(ev['needs_action']).strip()[:300]}\n", line=True))
        return out + self.activity()

    def rate_limit(self, info: Dict[str, Any]) -> List[Dict[str, Any]]:
        """A warning line, once a turn, when a plan window is 90% used or exhausted."""
        status = str(info.get("status") or "")
        kind = str(info.get("rateLimitType") or "")
        used = info.get("utilization")
        win = (info.get("unifiedWindows") or {}).get(kind) if isinstance(info.get("unifiedWindows"), dict) else None
        if not isinstance(used, (int, float)) and isinstance(win, dict):
            used = win.get("utilization")
        high = isinstance(used, (int, float)) and used >= 0.9
        if self.warned_limit or not status or (status == "allowed" and not high):
            return []
        self.warned_limit = True
        name = {"five_hour": "5-hour", "seven_day": "7-day", "seven_day_opus": "7-day Opus",
                "seven_day_sonnet": "7-day Sonnet"}.get(kind, kind.replace("_", " ") or "plan")
        when = ""
        if info.get("resetsAt"):
            try:
                when = " · resets " + time.strftime("%H:%M", time.localtime(float(info["resetsAt"])))
            except (TypeError, ValueError, OSError):
                pass
        what = "reached" if status == "rejected" else (f"{float(used) * 100:.0f}% used" if isinstance(used, (int, float)) else "nearly used up")
        return [self.think(f"⚠ Claude {name} limit {what}{when}\n", line=True)]

    def result(self, ev: Dict[str, Any]) -> None:
        """Add up a result's numbers (a steered answer can span two Claude Code turns)."""
        self.calls += int(ev.get("num_turns") or 0)
        self.cost += float(ev.get("total_cost_usd") or 0.0)
        self.out_tokens += int((ev.get("usage") or {}).get("output_tokens") or 0)
        for d in ev.get("permission_denials") or []:
            if isinstance(d, dict):
                self.denied.append(str(d.get("tool_name") or "tool"))
        self.bg.clear()
        self.think_tokens, self.retry = 0, ""

    def summary_line(self) -> str:
        """`12.3s · 4 model calls · 7 tools: 3 Bash, 2 Read, 2 Edit · 2 files +12 −3 · 1 failed · $0.0027`."""
        parts = [_secs(time.time() - self.started)]
        if self.calls:
            parts.append(f"{self.calls} model call{'s' * (self.calls != 1)}")
        n = sum(self.counts.values())
        if n:
            top = sorted(self.counts.items(), key=lambda kv: (-kv[1], kv[0]))
            names = ", ".join(f"{c} {k}" for k, c in top[:4]) + (f", +{len(top) - 4} more" if len(top) > 4 else "")
            parts.append(f"{n} tool{'s' * (n != 1)}: {names}")
        if self.files:
            parts.append(f"{len(self.files)} file{'s' * (len(self.files) != 1)} +{self.added} −{self.removed}")
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.denied:
            names = sorted(set(self.denied))
            parts.append(f"{len(self.denied)} denied ({', '.join(names[:3])})")
        if self.out_tokens:
            parts.append(f"{_tokens(self.out_tokens)} tokens out")
        if self.cost:
            parts.append(f"${self.cost:.4f}" if self.cost < 1 else f"${self.cost:.2f}")
        return " · ".join(parts)

    def activity_now(self) -> Dict[str, Any]:
        """The current activity, whether or not it changed since the last event (for tests and callers that poll)."""
        self.activity()
        return dict(self._last or {})

    def activity(self, phase: Optional[str] = None, label: str = "") -> List[Dict[str, Any]]:
        """The activity event, when something in it changed."""
        if phase is not None and (phase, label) != (self.phase, self.label):
            self.phase, self.label, self.since = phase, label, time.time()
        cur = max(self.pending.values(), key=lambda p: p["start"]) if self.pending else None
        act = {"phase": self.phase, "label": self.label, "since": self.since, "summary": self.summary,
               "tool": cur["label"] if cur else "", "toolSince": cur["start"] if cur else 0.0,
               "tools": len(self.pending), "plan": [dict(t) for t in self.plan],
               "background": [t["desc"] for t in self.bg.values()], "thinkTokens": self.think_tokens,
               "retry": self.retry, "done": sum(self.counts.values()),
               "edits": [len(self.files), self.added, self.removed]}
        if act == self._last:
            return []
        self._last = act
        return [{"type": "activity", "activity": dict(act)}]


# ------------------------------------------------------------------------------- remembering Claude Code sessions
# Omni conversation -> Claude Code session, saved in the agent folder so `--resume` still works after Omni restarts.
STORE_FILE = "claude-cli-sessions.json"
STORE_LIMIT = 500


def _store_path(agent_dir: Optional[str]) -> Optional[Path]:
    return Path(agent_dir) / STORE_FILE if agent_dir else None


def _load_store(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def remember_session(agent_dir: Optional[str], key: str, claude_id: str, cwd: str) -> None:
    with _LOCK:
        _SESSIONS[key] = claude_id
        path = _store_path(agent_dir)
        if path is None:
            return
        data = _load_store(path)
        old = data.get(key) if isinstance(data.get(key), dict) else {}
        if old.get("claude") == claude_id and _same_dir(str(old.get("cwd") or ""), cwd):
            return
        data[key] = {"claude": claude_id, "cwd": os.path.abspath(cwd), "updated": int(time.time())}
        if len(data) > STORE_LIMIT:                    # keep the most recently used
            newest = sorted(data.items(), key=lambda kv: (kv[1] or {}).get("updated", 0) if isinstance(kv[1], dict) else 0)
            data = dict(newest[-STORE_LIMIT:])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass                                       # still remembered in memory for this run


def recall_session(agent_dir: Optional[str], key: str, cwd: str) -> Optional[str]:
    """The Claude Code session for this Omni conversation, if it was made in the same folder (Claude Code keeps
    sessions per folder, so one from elsewhere cannot be resumed here)."""
    with _LOCK:
        if key in _SESSIONS:
            return _SESSIONS[key]
        rec = _load_store(_store_path(agent_dir)).get(key)
    if isinstance(rec, dict) and rec.get("claude") and _same_dir(str(rec.get("cwd") or cwd), cwd):
        return str(rec["claude"])
    return None


# ------------------------------------------------------------------------------- running claude
IDLE_SECONDS = 30 * 60          # a kept-open claude with no new message for this long is closed
MAX_LIVE = 4                    # at most this many kept-open claude programs (least recently used closes first)


def _kill(proc: Any) -> None:
    try:
        if proc.poll() is not None:
            return
        if os.name == "nt":                            # the whole tree: cmd shim -> node / claude.exe
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        else:
            proc.kill()
    except Exception:
        pass


def _json_args_to_files(args: List[str], files: List[str]) -> List[str]:
    """For a Windows .cmd shim: cmd.exe re-parses the command line and can break JSON values (quotes, &, |, ^), so
    --mcp-config and --settings get a temporary file instead (Claude Code accepts either)."""
    out = list(args)
    for i in range(len(out) - 1):
        if out[i] in ("--mcp-config", "--settings", "--agents") and out[i + 1].lstrip().startswith("{"):
            fd, path = tempfile.mkstemp(prefix="omni-claude-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(out[i + 1])
            files.append(path)
            out[i + 1] = path
    return out


class _Live:
    """One running claude program: either kept open for a whole conversation (stream-json input) or for one turn."""

    def __init__(self, proc: Any, sig: Any, token: Optional[str], files: List[str]):
        self.proc, self.sig, self.token, self.files = proc, sig, token, files
        self.used = time.time()
        self.busy = threading.Lock()
        self.closed = False
        self.hot: Dict[str, str] = {}                 # model / permission mode the program runs with now
        self._wlock = threading.Lock()
        self._pending: Dict[str, Any] = {}
        self._stderr: "collections.deque[str]" = collections.deque(maxlen=200)
        self._reader = threading.Thread(target=self._drain, daemon=True, name="omni-claude-cli-stderr")
        self._reader.start()
        # stdout is read on its own thread, so a turn can wait a short while for more output (after a steer)
        self.out: "queue.Queue[Optional[str]]" = queue.Queue()
        threading.Thread(target=self._read_out, daemon=True, name="omni-claude-cli-stdout").start()
        self.in_turn = False                          # a turn is running: messages written now steer it
        self.unread_steers = 0                        # steering written since Claude Code last started a request
        self.steered = 0                              # steering written during the current turn

    def _drain(self) -> None:
        try:
            for line in self.proc.stderr or ():
                self._stderr.append(line)
        except (OSError, ValueError):
            pass

    def _read_out(self) -> None:
        try:
            for line in self.proc.stdout or ():
                self.out.put(line)
        except (OSError, ValueError):
            pass
        self.out.put(None)                            # end of output: claude exited

    def steer(self, content: Any) -> bool:
        """Write a message into the running turn. Claude Code reads it at its next request (after the tool that runs
        now) and carries on with it, in the same turn - or, if it arrives while the final answer is being written,
        right after that answer, as one more turn that the running Omni request reads too."""
        with self._wlock:
            if not self.in_turn or not self.alive():
                return False
            try:
                self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError, AttributeError):
                return False
            self.unread_steers += 1
            self.steered += 1
            return True

    def stderr_text(self) -> str:
        self._reader.join(2)
        return "".join(self._stderr)

    def send_control(self, request: Dict[str, Any], wait: float = 0.0) -> Optional[Dict[str, Any]]:
        """Claude Code's stream-json control protocol (set_model, set_permission_mode ...). The reply is read by the
        running turn's stdout loop; with wait=0 (no turn running) it is consumed later and ignored."""
        rid = "omni-" + secrets.token_hex(6)
        ev = threading.Event()
        self._pending[rid] = [ev, None]
        try:
            with self._wlock:
                self.proc.stdin.write(json.dumps({"type": "control_request", "request_id": rid, "request": request}) + "\n")
                self.proc.stdin.flush()
        except (OSError, ValueError, AttributeError) as e:
            self._pending.pop(rid, None)
            return {"subtype": "error", "error": f"claude is not running: {e}"}
        if wait <= 0:
            return None
        ev.wait(wait)
        slot = self._pending.pop(rid, [None, None])
        return slot[1]

    def answer(self, ev: Dict[str, Any]) -> None:
        """Claude Code asked the host something over stdout (control_request). Omni answers through its MCP server
        instead, so say no rather than leave Claude Code waiting for a reply that never comes (a turn that hangs)."""
        req = ev.get("request") or {}
        rid = ev.get("request_id")
        if req.get("subtype") == "can_use_tool":
            resp = {"subtype": "success", "request_id": rid,
                    "response": {"behavior": "deny", "message": "Omni answers permission questions through mcp__omni__approve."}}
        else:
            resp = {"subtype": "error", "request_id": rid, "error": f"Omni does not handle {req.get('subtype') or 'this request'}"}
        try:
            with self._wlock:
                self.proc.stdin.write(json.dumps({"type": "control_response", "response": resp}) + "\n")
                self.proc.stdin.flush()
        except (OSError, ValueError, AttributeError):
            pass

    def resolve(self, ev: Dict[str, Any]) -> None:
        resp = ev.get("response") or {}
        slot = self._pending.get(str(resp.get("request_id") or ""))
        if slot is not None:
            slot[1] = resp
            slot[0].set()

    def alive(self) -> bool:
        return not self.closed and self.proc.poll() is None

    def close(self, graceful: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        if graceful and self.proc.poll() is None:
            try:                                       # end of input: claude finishes and exits by itself
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
                self.proc.wait(timeout=5)
            except Exception:
                pass
        _kill(self.proc)
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass
        self._reader.join(2)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass
        if _approval_server is not None:
            _approval_server.forget(self.token)
        for f in self.files:
            try:
                os.remove(f)
            except OSError:
                pass


def _hot_fields(base: List[str]) -> Dict[str, str]:
    out = {}
    for flag, k in (("--model", "model"), ("--permission-mode", "mode")):
        if flag in base and base.index(flag) + 1 < len(base):
            out[k] = base[base.index(flag) + 1]
    return out


def _without_hot(base: List[str]) -> List[str]:
    out, skip = [], False
    for a in base:
        if skip:
            skip = False
            continue
        if a in ("--model", "--permission-mode"):
            skip = True
            continue
        out.append(a)
    return out


def apply_live(key: str, model: Optional[str] = None, mode: Optional[str] = None, wait: float = 5.0) -> str:
    """Switch the running claude of conversation `key` to another model / permission mode right now (mid-turn)."""
    live = _LIVE.get(key)
    if live is None or not live.alive():
        return "applies from the next message"
    notes = []
    for k, sub, val in (("model", "set_model", model), ("mode", "set_permission_mode", mode)):
        if not val:
            continue
        r = live.send_control({"subtype": sub, k: val}, wait=wait)
        if r is None:
            notes.append(f"{sub}: sent (no reply yet)")
        elif r.get("subtype") == "success":
            live.hot[k] = val
            notes.append(f"{sub}: applied now")
        else:
            notes.append(f"{sub}: refused ({r.get('error') or r}); applies from the next message")
    return "; ".join(notes) or "nothing to apply"


_LIVE: Dict[str, _Live] = {}                    # Omni conversation -> its kept-open claude


def _next_turn_start(live: "_Live", wait: float) -> Optional[str]:
    """After a result: the first line of a turn Claude Code starts by itself (for a message sent while it was
    finishing), if one starts within `wait` seconds. Events that trail a result (task_summary, rate limits, answers to
    control requests) are not a new turn and are skipped."""
    deadline = time.time() + wait
    while True:
        left = deadline - time.time()
        if left <= 0:
            return None
        try:
            raw = live.out.get(timeout=left)
        except queue.Empty:
            return None
        if raw is None:                                 # claude exited
            live.out.put(None)
            return None
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "control_response":
            live.resolve(ev)
        elif t == "control_request":
            live.answer(ev)
        elif (t == "system" and ev.get("subtype") in ("init", "status")) or t in ("stream_event", "assistant", "user"):
            return raw


def steer_live(key: str, content: Any) -> bool:
    """Steer the turn running for conversation `key` right now; False when there is none (Omni queues it instead)."""
    live = _LIVE.get(key)
    return live is not None and live.steer(content)


def _sweep(idle_seconds: float) -> List[_Live]:
    """(under _LOCK) Take out idle, dead and surplus programs; the caller closes them outside the lock."""
    now, out = time.time(), []
    for k, lv in list(_LIVE.items()):
        if not lv.busy.locked() and (not lv.alive() or now - lv.used > idle_seconds):
            out.append(_LIVE.pop(k))
    idle = sorted((lv.used, k) for k, lv in _LIVE.items() if not lv.busy.locked())
    while len(_LIVE) >= MAX_LIVE and idle:
        out.append(_LIVE.pop(idle.pop(0)[1]))
    return out


def close_all() -> None:
    with _LOCK:
        lives = list(_LIVE.values())
        _LIVE.clear()
    for lv in lives:
        lv.close()


atexit.register(close_all)


def stream_claude_cli(model, context, options, _builder_cls=None, _popen=subprocess.Popen) -> Iterator[Dict[str, Any]]:
    from .stream import AbortedError, ProviderError, _Builder
    b = (_builder_cls or _Builder)(model)
    settings = options.get("claudeCli") if isinstance(options.get("claudeCli"), dict) else {}
    side = bool(options.get("sideCall"))
    if side:
        # /btw and other quick side questions: a separate, one-off Claude Code with no tools, Omni's own system prompt
        # in place of Claude Code's, and nothing kept or remembered - it must never act on the project or share the
        # conversation's running program
        settings = {**settings, "persistent": False, "tools": "", "minimal": True, "efficiencyNote": False,
                    "profilePrompt": False, "askPermission": False, "controlTools": False}
        options = {k: v for k, v in options.items()
                   if k not in ("claudeApprover", "claudeTools", "claudeControl", "claudeAppendPrompt", "sessionKey", "agentDir", "addDirs")}
        import uuid as _uuid
        options["sessionKey"] = "side-" + _uuid.uuid4().hex
    cmd = find_claude(settings.get("path"))
    if cmd is None:
        raise ProviderError("The claude program was not found. Install Claude Code (npm i -g @anthropic-ai/claude-code), "
                            "sign in once by running `claude`, or set claudeCli.path in settings.", status=400)
    cwd = os.path.abspath(options.get("cwd") or os.getcwd())
    agent_dir = options.get("agentDir")
    key = str(options.get("sessionKey") or "") or conversation_key(context)
    persistent = settings.get("persistent", True) is not False
    try:
        base = build_args(str(model.get("cliModel") or model.get("id") or ""), settings, None, options.get("reasoning"))
    except ClaudeCliError as e:
        raise ProviderError(str(e), status=400) from None
    for d in options.get("addDirs") or []:            # /add-dir folders (restart keeps the conversation via --resume)
        base += ["--add-dir", str(d)]
    if settings.get("partialMessages", True) is not False:
        base += ["--include-partial-messages"]
    hot = _hot_fields(base)          # text as it is written, not a whole message at a time
    approver = options.get("claudeApprover")
    ask = callable(approver) and settings.get("askPermission", True) is not False
    bridge = options.get("claudeTools")                # Omni's own tools, offered to Claude Code as mcp__omni__*
    control = options.get("claudeControl") if settings.get("controlTools", True) is not False else None
    try:
        bridged = tuple(bridge.names()) if bridge is not None else ()
    except Exception:
        bridged = ()
    if not bridged:
        bridge = None
    env = build_env(settings)
    # anything that changes how claude was started means a fresh program (resuming the same Claude Code session);
    # Claude Code reads the MCP tool list once, so a different set of Omni tools (profile switch) restarts it too
    sig = (tuple(cmd), tuple(_without_hot(base)), cwd, ask, bridged, control is not None, json.dumps({k: v for k, v in env.items() if os.environ.get(k) != v},
                                                                  sort_keys=True))
    # the profile's instructions (APPEND_SYSTEM.md, prompt_append, capability notes) go after Claude Code's own
    # prompt, together with claudeCli.appendSystemPrompt, through a file (multi-line text does not survive cmd.exe).
    # Claude Code records the prompt on a conversation's first request, so a change applies to new conversations.
    profile_prompt = str(options.get("claudeAppendPrompt") or "").strip() if settings.get("profilePrompt", True) is not False else ""
    if settings.get("efficiencyNote", True) is not False:
        profile_prompt = (profile_prompt + "\n\n" if profile_prompt else "") + EFFICIENCY_NOTE
    if profile_prompt:
        if "--append-system-prompt" in base:
            i = base.index("--append-system-prompt")
            profile_prompt = base[i + 1] + "\n\n" + profile_prompt
            base = base[:i] + base[i + 2:]
    try:
        idle_seconds = float(settings.get("idleMinutes", IDLE_SECONDS / 60)) * 60
    except (TypeError, ValueError):
        idle_seconds = IDLE_SECONDS

    live: Optional[_Live] = None
    stale: List[_Live] = []
    if persistent:
        with _LOCK:
            stale = _sweep(idle_seconds)
            cur = _LIVE.get(key)
            if cur is not None and (cur.sig != sig or not cur.alive()) and not cur.busy.locked():
                stale.append(_LIVE.pop(key))
            elif cur is not None:
                live = cur
        for lv in stale:
            lv.close()
        if live is not None and not live.busy.acquire(blocking=False):
            raise ProviderError("Claude Code is still answering the previous message in this conversation.", status=409)
    if live is not None and live.hot != hot:           # model / permission mode: switched in place, no restart
        for k, sub in (("model", "set_model"), ("mode", "set_permission_mode")):
            if hot.get(k) != live.hot.get(k) and hot.get(k):
                live.send_control({"subtype": sub, k: hot[k]})
        live.hot = dict(hot)
    reused = live is not None
    session_id = None if reused else recall_session(agent_dir, key, cwd)
    if live is None:
        args = list(base) + ["--input-format", "stream-json"]
        files: List[str] = []
        if profile_prompt:
            fd, path = tempfile.mkstemp(prefix="omni-claude-prompt-", suffix=".md")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(profile_prompt)
            files.append(path)
            args += ["--append-system-prompt-file", path]
        if side and str(context.get("systemPrompt") or "").strip():
            fd, path = tempfile.mkstemp(prefix="omni-claude-side-", suffix=".md")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(context["systemPrompt"]))
            files.append(path)
            args += ["--system-prompt-file", path]
        if session_id:
            args += ["--resume", session_id]
        token = None
        if ask or bridge is not None or control is not None:
            token = secrets.token_urlsafe(24)
            args += approval_args(token, ask=ask, control=control is not None)
            if control is not None:
                _approval_server.controls[token] = control         # type: ignore[union-attr]
            if ask:
                _approval_server.approvers[token] = approver       # type: ignore[union-attr]
            if bridge is not None:
                _approval_server.bridges[token] = bridge           # type: ignore[union-attr]
        full = cmd + (_json_args_to_files(args, files) if len(cmd) > 1 else args)
        kwargs: Dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        try:
            proc = _popen(full, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **kwargs)
        except OSError as e:
            if _approval_server is not None:
                _approval_server.forget(token)
            for f in files:
                try:
                    os.remove(f)
                except OSError:
                    pass
            raise ProviderError(f"could not start claude: {e}", status=400) from None
        live = _Live(proc, sig, token, files)
        live.hot = dict(hot)
        live.busy.acquire()
        if persistent:
            with _LOCK:
                _LIVE[key] = live
    elif live.token and _approval_server is not None:              # the window and session that answer now
        if ask:
            _approval_server.approvers[live.token] = approver
        if bridge is not None:
            _approval_server.bridges[live.token] = bridge
        if control is not None:
            _approval_server.controls[live.token] = control
    proc = live.proc
    prompt = turn_prompt(context, resuming=reused or bool(session_id))
    images = turn_images(context)
    content: Any = ([{"type": "text", "text": prompt}] if prompt else []) + images if images else prompt

    signal = options.get("signal")
    stop_watch = threading.Event()
    if signal is not None:
        def watch() -> None:
            while not stop_watch.wait(0.2):
                if getattr(signal, "aborted", False):
                    _kill(live.proc)                        # type: ignore[union-attr]  # cleanup happens below
                    return
        threading.Thread(target=watch, daemon=True, name="omni-claude-cli-abort").start()

    yield {"type": "start"}
    error: Optional[str] = None
    finished = False
    turn_usage: Dict[str, int] = {}
    window = 0
    try:
        with live._wlock:
            try:
                proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n")
                proc.stdin.flush()
                if not persistent:
                    proc.stdin.close()                  # one message, then claude finishes and exits
            except (OSError, ValueError):
                pass                                    # claude already exited; reported below
            live.in_turn, live.unread_steers, live.steered = persistent, 0, 0
        got_text = False
        streamed: set = set()                           # messages whose text/thinking already came in pieces
        current: Optional[str] = None
        last_call: Dict[str, Any] = {}                  # usage of the latest API call = the real context size
        try:
            diff_lines = max(0, int(settings.get("diffPreviewLines", DIFF_PREVIEW_LINES)))
        except (TypeError, ValueError):
            diff_lines = DIFF_PREVIEW_LINES
        feed = _Feed(b, cwd, diff_lines)
        feed.key = key
        yield from feed.activity("starting")
        pushed: Optional[str] = None
        while True:
            raw, pushed = (pushed, None) if pushed is not None else (live.out.get(), None)
            if raw is None:                             # claude exited
                break
            line = raw.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "control_response":   # answers to our control requests, not part of the turn
                live.resolve(ev)
                continue
            if ev.get("type") == "control_request":    # nothing to ask us here; say so instead of leaving it waiting
                live.answer(ev)
                continue
            t = ev.get("type")
            sub = bool(ev.get("parent_tool_use_id"))    # from a subagent (Agent tool) rather than the main model
            if t == "rate_limit_event":                 # plan limits (5-hour / 7-day) for Omni's status bar
                record_rate_limit(ev.get("rate_limit_info") or {}, options.get("agentDir"))
                yield from feed.rate_limit(ev.get("rate_limit_info") or {})
                continue
            if t == "system":
                if ev.get("session_id"):
                    remember_session(agent_dir, key, str(ev["session_id"]), cwd)
                st = ev.get("subtype")
                if st == "status" and ev.get("status") == "requesting":
                    if live.unread_steers and not sub:  # this request carries the message you sent meanwhile
                        live.unread_steers = 0
                        yield feed.think("✉ Claude Code read your message\n", line=True)
                    if not feed.pending:
                        yield from feed.activity("requesting")
                elif st == "status" and ev.get("status") == "compacting":
                    yield from feed.activity("compacting")
                elif st == "task_summary":              # Claude Code's own one-line "what I am doing now"
                    feed.summary = str(ev.get("detail") or "")[:120]
                    yield from feed.activity()
                elif st == "compact_boundary":
                    yield feed.think("⟲ Claude Code compacted its context\n", line=True)
                elif not sub:
                    yield from feed.system(ev)
            elif t == "stream_event":
                if sub:                                 # a subagent's pieces: its whole messages are shown instead
                    continue
                e = ev.get("event") or {}
                if e.get("type") == "message_start":
                    current = (e.get("message") or {}).get("id")
                    last_call = dict((e.get("message") or {}).get("usage") or {})
                elif e.get("type") == "message_delta" and isinstance(e.get("usage"), dict):
                    last_call.update({k: v for k, v in e["usage"].items() if isinstance(v, int)})
                elif e.get("type") == "content_block_start":
                    cb = e.get("content_block") or {}
                    kind = cb.get("type")
                    if kind in ("thinking", "redacted_thinking"):
                        feed.think_tokens, feed.retry = 0, ""
                        yield from feed.activity("thinking")
                    elif kind == "text":
                        yield from feed.activity("writing")
                    elif kind == "tool_use":            # its input is still being written
                        yield from feed.activity("preparing", str(cb.get("name") or "tool"))
                elif e.get("type") == "content_block_delta":
                    d = e.get("delta") or {}
                    if d.get("type") == "text_delta" and d.get("text"):
                        streamed.add(current)
                        got_text = True
                        yield feed.text(d["text"])
                    elif d.get("type") == "thinking_delta" and d.get("thinking"):
                        streamed.add(current)
                        yield feed.think(d["thinking"])
            elif t == "assistant":
                msg = ev.get("message") or {}
                pieces = msg.get("id") in streamed
                if not sub and isinstance(msg.get("usage"), dict) and not pieces:
                    last_call = dict(msg["usage"])
                for block in msg.get("content") or []:
                    bt = block.get("type")
                    if bt == "tool_use":
                        yield from feed.tool_start(block, sub)
                    elif sub and bt in ("text", "thinking"):    # a subagent's words: indented, never the answer
                        w = feed.sub_words(str(block.get(bt) or ""))
                        if w is not None:
                            yield w
                    elif bt == "text" and block.get("text") and not pieces:
                        got_text = True
                        yield feed.text(block["text"])
                    elif bt == "thinking" and block.get("thinking") and not pieces:
                        yield feed.think(block["thinking"])
            elif t == "user":                           # tool results: the tool finished
                content = (ev.get("message") or {}).get("content")
                results = [x for x in content if isinstance(x, dict) and x.get("type") == "tool_result"] \
                    if isinstance(content, list) else []
                for block in results:                   # (the structured result describes a lone tool result)
                    yield from feed.tool_end(block, ev.get("tool_use_result") if len(results) == 1 else None)
            elif t == "result":
                if ev.get("session_id"):
                    remember_session(agent_dir, key, str(ev["session_id"]), cwd)
                usage = ev.get("usage") or {}
                # the turn's totals add up every API call (each tool round re-reads the whole context), so they are
                # kept apart; Omni's usage is the last call's, which is what the context holds now
                turn_usage = {"input": int(usage.get("input_tokens") or 0), "output": int(usage.get("output_tokens") or 0),
                              "cacheRead": int(usage.get("cache_read_input_tokens") or 0),
                              "cacheWrite": int(usage.get("cache_creation_input_tokens") or 0)}
                its = usage.get("iterations")
                last = its[-1] if isinstance(its, list) and its and isinstance(its[-1], dict) else (last_call or usage)
                b.usage["input"] = int(last.get("input_tokens") or 0)
                b.usage["output"] = int(last.get("output_tokens") or 0)
                b.usage["cacheRead"] = int(last.get("cache_read_input_tokens") or 0)
                b.usage["cacheWrite"] = int(last.get("cache_creation_input_tokens") or 0)
                window = _context_window(ev.get("modelUsage"), str(model.get("cliModel") or model.get("id") or ""))
                feed.result(ev)
                if ev.get("is_error") or str(ev.get("subtype") or "").startswith("error"):
                    error = str(ev.get("result") or ev.get("subtype") or "Claude Code reported an error")
                elif not got_text and isinstance(ev.get("result"), str) and ev["result"].strip():
                    yield b.text(ev["result"].strip())
                finished = True
                if persistent:                          # the program stays open for the next message
                    with live._wlock:                   # from now on a message waits in Omni's queue instead
                        live.in_turn = False
                        unread, steered = live.unread_steers, live.steered
                    # a message sent while the answer was being written makes Claude Code run one more turn right
                    # after this one: read it as part of this answer rather than leave it for the next message
                    nxt = _next_turn_start(live, 20.0 if unread else 1.5) if steered else None
                    if nxt is not None:
                        pushed, finished, error = nxt, False, None
                        with live._wlock:
                            live.in_turn = True
                            live.unread_steers = 0      # that turn is the one reading what you sent
                        yield feed.think("↪ continuing with your message\n", line=True)
                        continue
                    break
        if not persistent or not finished:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                live.close(graceful=False)
    finally:
        stop_watch.set()
        with live._wlock:
            live.in_turn = False
        aborted = signal is not None and getattr(signal, "aborted", False)
        if persistent and finished and not aborted and live.alive():
            live.used = time.time()
            live.busy.release()
        else:
            with _LOCK:
                if _LIVE.get(key) is live:
                    _LIVE.pop(key)
            live.close(graceful=finished)
    if signal is not None and getattr(signal, "aborted", False):
        raise AbortedError()
    if error:
        raise ProviderError(f"Claude Code: {error[:500]}", status=400)
    if not finished:
        detail = live.stderr_text().strip()[-500:] or f"exit code {proc.returncode}"
        if "login" in detail.lower() or "auth" in detail.lower():
            detail += " - run `claude` in a terminal once to sign in"
        raise ProviderError(f"Claude Code exited with an error: {detail}", status=400)
    message = b.message()
    if turn_usage:
        message["turnUsage"] = turn_usage
    message["turnSummary"] = feed.summary_line()        # shown under the answer: time, calls, tools, edits, cost
    cw = efficiency_env(settings).get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    if cw:
        window = min(window, int(cw)) if window else int(cw)     # Omni's % then means "how close to compaction"
    if window:
        message["contextWindow"] = window
        model["contextWindow"] = window                 # what Claude Code says this model has (often 1M)
    yield {"type": "done", "message": message}


def _context_window(model_usage: Any, alias: str) -> int:
    """The context window Claude Code reports for the main model (result.modelUsage[...].contextWindow)."""
    if not isinstance(model_usage, dict):
        return 0
    rows = [(k, v) for k, v in model_usage.items() if isinstance(v, dict) and v.get("contextWindow")]
    pick = [v for k, v in rows if alias and alias.lower() in k.lower()] or [v for _, v in rows]
    try:
        return int(max(int(v["contextWindow"]) for v in pick)) if pick else 0
    except (TypeError, ValueError):
        return 0


def compact_session(model: Dict[str, Any], options: Dict[str, Any], instructions: Optional[str] = None) -> bool:
    """Omni's /compact for a claude-cli conversation: Claude Code compacts its own session (`/compact`). Runs a short
    separate `claude --resume` with slash commands on (minimal mode turns them off); the kept-open program is closed
    first and the next message resumes the compacted session. False when there is no Claude Code session yet."""
    from .stream import ProviderError
    settings = options.get("claudeCli") if isinstance(options.get("claudeCli"), dict) else {}
    cmd = find_claude(settings.get("path"))
    if cmd is None:
        raise ProviderError("The claude program was not found.", status=400)
    cwd = os.path.abspath(options.get("cwd") or os.getcwd())
    agent_dir, key = options.get("agentDir"), str(options.get("sessionKey") or "")
    sid = recall_session(agent_dir, key, cwd) if key else None
    if not sid:
        return False
    with _LOCK:
        live = _LIVE.get(key)
        if live is not None and live.busy.locked():
            raise ProviderError("Claude Code is still answering; compact after it finishes.", status=409)
        _LIVE.pop(key, None)
    if live is not None:
        live.close()
    args = [a for a in build_args(str(model.get("cliModel") or model.get("id") or ""), settings, sid)
            if a != "--disable-slash-commands"] + ["--input-format", "stream-json"]
    files: List[str] = []
    full = cmd + (_json_args_to_files(args, files) if len(cmd) > 1 else args)
    text = "/compact" + (f" {instructions.strip()}" if instructions and instructions.strip() else "")
    try:
        proc = subprocess.Popen(full, cwd=cwd, env=build_env(settings), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        try:
            out, err = proc.communicate(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n",
                                        timeout=900)
        except subprocess.TimeoutExpired:
            _kill(proc)
            raise ProviderError("Claude Code took too long to compact.", status=408) from None
    except OSError as e:
        raise ProviderError(f"could not start claude: {e}", status=400) from None
    finally:
        for f in files:
            try:
                os.remove(f)
            except OSError:
                pass
    compacted, result = False, ""
    for line in (out or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary":
            compacted = True
        if ev.get("session_id"):
            remember_session(agent_dir, key, str(ev["session_id"]), cwd)
        if ev.get("type") == "result":
            result = str(ev.get("result") or "")
    if not compacted:
        raise ProviderError(f"Claude Code did not compact: {(result or err or '').strip()[-300:]}", status=400)
    return True


def forget_sessions() -> None:
    """Close every kept-open claude and forget sessions held in memory (the saved list in the agent folder stays)."""
    close_all()
    with _LOCK:
        _SESSIONS.clear()


# -- Claude plan usage (rate_limit_event), shown in the TUI footer ------------------------------------------------
RATE_LIMIT: Dict[str, Any] = {}


def _usage_file(agent_dir: Any = None) -> Path:
    return Path(agent_dir or (Path.home() / ".pi" / "agent")) / "claude-usage.json"


def record_rate_limit(info: Dict[str, Any], agent_dir: Any = None) -> None:
    if not isinstance(info, dict) or not info:
        return
    RATE_LIMIT.clear()
    RATE_LIMIT.update(info, seenAt=time.time())
    try:
        _usage_file(agent_dir).write_text(json.dumps(RATE_LIMIT), encoding="utf-8")
    except OSError:
        pass


def usage_summary(agent_dir: Any = None, now: Optional[float] = None) -> List[Tuple[str, float, str, str]]:
    """[(window label, used 0..1, resets text, status)] from the last rate_limit_event (or the saved one)."""
    info = RATE_LIMIT
    if not info:
        try:
            info = json.loads(_usage_file(agent_dir).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    now = now or time.time()
    names = {"five_hour": "5h", "seven_day": "7d", "seven_day_opus": "7d opus", "seven_day_sonnet": "7d sonnet"}
    out = []
    wins = info.get("unifiedWindows") or {}
    if not wins and info.get("rateLimitType"):
        wins = {info["rateLimitType"]: {"utilization": info.get("utilization"), "resetsAt": info.get("resetsAt"), "status": info.get("status")}}
    for key, w in wins.items():
        if not isinstance(w, dict):
            continue
        at = float(w.get("resetsAt") or 0)
        used = float(w.get("utilization") or 0) if at > now or not at else 0.0      # window already reset
        left = max(0, int(at - now))
        when = "" if not at or left == 0 else (f"{left // 3600}h{left % 3600 // 60:02d}m" if left < 86400
                                               else time.strftime("%a %H:%M", time.localtime(at)))
        out.append((names.get(key, key), used, when, str(w.get("status") or "")))
    return out
