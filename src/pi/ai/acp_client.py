"""Coding agents that speak the Agent Client Protocol (ACP), used as Omni models - OpenCode first (`opencode acp`).

Model ids are `opencode-cli/<OpenCode model>`, for example `opencode-cli/opencode/big-pickle` (OpenCode's free models)
or `opencode-cli/anthropic/claude-sonnet-5-5` once you have signed in to that provider in OpenCode (`opencode auth`).
`/model` lists the models OpenCode offers; Omni asks OpenCode for the list (`opencode models`) and keeps it.

How it works: one `opencode acp` program per Omni conversation stays open (JSON-RPC over stdin/stdout). Omni opens
an OpenCode session in the conversation's folder (`session/new`), remembers its id in the agent folder and resumes it
after a restart (`session/resume`), and sends each message with `session/prompt`. OpenCode runs its own tools (read,
edit, shell, grep, task ...) and streams what it does; Omni shows it the way it shows Claude Code: the thinking, one
line per tool call with its time and result, exact +/- line counts and a diff preview for edits, the plan, subagents
indented, a status-bar timer, and a summary line under the answer. A message you send while it works goes straight
into the running turn (OpenCode's `_session/steering`). OpenCode's permission questions come to Omni's window.

settings.json:

    "opencodeCli": {
      "path": "",                       # opencode program (default: on PATH, or OMNI_OPENCODE_PATH)
      "command": [],                    # or the whole launch command, for another ACP agent (["gemini", "--acp"])
      "permissions": "ask",             # what to answer when OpenCode asks: ask (in Omni) | allow | deny
      "mode": "",                       # OpenCode agent: build (default) | plan (read-only)
      "persistent": true,               # keep the program open between messages
      "idleMinutes": 30,                # close a kept-open program after this long without a message
      "diffPreviewLines": 10            # changed lines shown under each edit; 0 = only the +/- counts
    }
"""
from __future__ import annotations

import difflib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from .claude_cli import (DIFF_PREVIEW_LINES, SUB, _Feed, _kill, _result_body, _same_dir, conversation_key, turn_prompt)

AGENTS: Dict[str, Dict[str, Any]] = {
    "opencode-cli": {
        "name": "OpenCode",
        "settings": "opencodeCli",
        "program": "opencode",
        "env": "OMNI_OPENCODE_PATH",
        "args": ["acp"],
        "models": ["models"],                 # `opencode models` prints one provider/model per line
        "steer": "_session/steering",
        "install": "npm i -g @opencode/cli",
    },
}

# OpenCode's tool names -> the names Omni's activity lines know (their argument names are mapped too)
TOOL_NAMES = {"read": "Read", "edit": "Edit", "write": "Write", "shell": "Bash", "bash": "Bash", "grep": "Grep",
              "glob": "Glob", "list": "LS", "ls": "LS", "webfetch": "WebFetch", "websearch": "WebSearch", "task": "Agent",
              "todowrite": "TodoWrite", "skill": "Skill", "apply_patch": "Patch", "patch": "Patch", "multiedit": "MultiEdit"}
ARG_NAMES = {"path": "file_path", "filePath": "file_path", "oldString": "old_string", "newString": "new_string",
             "replaceAll": "replace_all", "include": "glob", "subagentType": "subagent_type", "subagent": "subagent_type"}
EFFORT = {"minimal": "low", "low": "low", "medium": "default", "high": "high", "xhigh": "max", "max": "max"}
IDLE_SECONDS = 30 * 60
MAX_LIVE = 4
STORE_FILE = "acp-sessions.json"
INIT_TIMEOUT = 60.0
CANCEL_GRACE = 15.0

_LOCK = threading.RLock()
_LIVE: Dict[Tuple[str, str], "_Agent"] = {}


class AcpError(Exception):
    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------------------------------- finding the program
def find_agent(provider: str, configured: Optional[str] = None) -> Optional[List[str]]:
    """The command that starts the agent. A Windows npm shim (.cmd) is skipped for the real program next to it when it
    can be found (killing a cmd.exe shim leaves the program running), else run through cmd /c."""
    spec = AGENTS[provider]
    for cand in (configured, os.environ.get(spec["env"]), spec["program"]):
        if not cand:
            continue
        exe = cand if os.path.isfile(cand) else shutil.which(cand)
        if not exe:
            continue
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat", ".ps1")) or (os.name == "nt" and not os.path.splitext(exe)[1]):
            real = _npm_binary(Path(exe).parent, spec["program"])
            if real:
                return [real]
            if exe.lower().endswith((".cmd", ".bat")):
                return [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe]
            continue
        return [exe]
    return None


def _npm_binary(npm_dir: Path, program: str) -> Optional[str]:
    """`<npm>/node_modules/@opencode/cli/bin/opencode.exe` (or opencode-ai/bin/...) behind an npm shim."""
    for pkg in ("@opencode/cli", "opencode-ai", program):
        for rel in (f"node_modules/{pkg}/bin/{program}.exe", f"node_modules/{pkg}/bin/{program}"):
            p = npm_dir / rel
            if p.is_file():
                return str(p)
    return None


def list_models(provider: str, settings: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> List[Dict[str, Any]]:
    """The models the agent offers, as Omni catalog entries (`opencode models`)."""
    settings = settings or {}
    cmd = find_agent(provider, settings.get("path"))
    if cmd is None:
        return []
    try:
        out = subprocess.run(cmd + AGENTS[provider]["models"], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return []
    ids = [ln.strip() for ln in out.stdout.decode("utf-8", "replace").splitlines()
           if re.fullmatch(r"[\w.\-]+/[\w.\-:@/#]+", ln.strip() or "-")]
    return [catalog_entry(provider, mid) for mid in ids]


def catalog_entry(provider: str, mid: str, name: str = "") -> Dict[str, Any]:
    agent = AGENTS[provider]["name"]
    label = name or mid.split("/", 1)[-1].replace("-", " ").title()
    return {"id": mid, "name": f"{label} via {agent}", "provider": provider, "api": "acp", "baseUrl": "",
            "reasoning": True, "input": ["text", "image"], "contextWindow": 200_000, "maxTokens": 32_000,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "cliModel": mid}


# ----------------------------------------------------------------------------------------------- the running program
class _Agent:
    """One `opencode acp` program: JSON-RPC lines in and out, read by a thread."""

    def __init__(self, cmd: List[str], cwd: str, env: Dict[str, str], popen: Callable = subprocess.Popen):
        self.cmd, self.cwd = cmd, cwd
        self.proc = popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
                          bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        self.out: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()   # notifications, requests, prompt replies
        self.waiters: Dict[int, "queue.Queue[Dict[str, Any]]"] = {}
        self._next = 0
        self._wlock = threading.Lock()
        self.err: List[str] = []
        self.busy = threading.Lock()
        self.in_turn = False
        self.session_id: Optional[str] = None
        self.capabilities: Dict[str, Any] = {}
        self.config: Dict[str, str] = {}              # configId -> current value
        self.config_options: List[Dict[str, Any]] = []
        self.sig: Any = None
        self.used = time.time()
        self.steers = 0                               # messages injected into the running turn, not yet shown
        threading.Thread(target=self._read, daemon=True, name="acp-out").start()
        threading.Thread(target=self._drain_err, daemon=True, name="acp-err").start()

    def _read(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            rid = msg.get("id")
            if "method" not in msg and rid in self.waiters:
                self.waiters.pop(rid).put(msg)
            else:
                self.out.put(msg)
        self.out.put(None)
        for q in list(self.waiters.values()):
            q.put({"error": {"code": -1, "message": "the program exited"}})

    def _drain_err(self) -> None:
        for raw in iter(self.proc.stderr.readline, b""):
            self.err.append(raw.decode("utf-8", "replace").rstrip())
            del self.err[:-50]

    def _write(self, msg: Dict[str, Any]) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._wlock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as e:
                raise AcpError(f"cannot write to the program: {e}")

    def send(self, method: str, params: Dict[str, Any], wait: bool = True) -> int:
        """Send a request; with wait=False its reply arrives in `out`, in order with the notifications."""
        with self._wlock:
            self._next += 1
            rid = self._next
        if wait:
            self.waiters[rid] = queue.Queue()
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid

    def request(self, method: str, params: Dict[str, Any], timeout: float = 60.0) -> Dict[str, Any]:
        rid = self.send(method, params)
        q = self.waiters.get(rid)
        try:
            msg = q.get(timeout=timeout) if q is not None else {"error": {"message": "no reply"}}
        except queue.Empty:
            self.waiters.pop(rid, None)
            raise AcpError(f"{method}: no reply in {timeout:.0f}s")
        if msg.get("error"):
            e = msg["error"]
            raise AcpError(f"{method}: {e.get('message') or e}", int(e.get("code") or 0))
        return msg.get("result") or {}

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, rid: Any, result: Any = None, error: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        try:
            self._write(msg)
        except AcpError:
            pass

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stderr_text(self) -> str:
        return "\n".join(self.err[-10:])

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            _kill(self.proc)
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except Exception:
                pass


def _sweep(now: float) -> List[_Agent]:
    """Programs to close: idle too long, exited, or over the limit (least recently used first)."""
    out = []
    for k, lv in list(_LIVE.items()):
        if not lv.busy.locked() and (not lv.alive() or now - lv.used > IDLE_SECONDS):
            out.append(_LIVE.pop(k))
    idle = sorted(((k, lv) for k, lv in _LIVE.items() if not lv.busy.locked()), key=lambda kv: kv[1].used)
    while len(_LIVE) > MAX_LIVE and idle:
        k, lv = idle.pop(0)
        out.append(_LIVE.pop(k))
    return out


def close_all() -> None:
    with _LOCK:
        items = list(_LIVE.values())
        _LIVE.clear()
    for lv in items:
        lv.close()


# ----------------------------------------------------------------------------------------------- remembered sessions
def _store(agent_dir: Optional[str]) -> Optional[Path]:
    return Path(agent_dir) / STORE_FILE if agent_dir else None


def remember_session(agent_dir: Optional[str], key: str, sid: str, cwd: str) -> None:
    path = _store(agent_dir)
    if path is None:
        return
    with _LOCK:
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError):
            data = {}
        data[key] = {"session": sid, "cwd": os.path.abspath(cwd), "updated": int(time.time())}
        if len(data) > 500:
            data = dict(sorted(data.items(), key=lambda kv: (kv[1] or {}).get("updated", 0))[-500:])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def recall_session(agent_dir: Optional[str], key: str, cwd: str) -> Optional[str]:
    path = _store(agent_dir)
    try:
        rec = json.loads(path.read_text(encoding="utf-8")).get(key) if path and path.is_file() else None
    except (OSError, ValueError):
        rec = None
    if isinstance(rec, dict) and rec.get("session") and _same_dir(str(rec.get("cwd") or cwd), cwd):
        return str(rec["session"])
    return None


# ----------------------------------------------------------------------------------------------- translating activity
def tool_block(tc: Dict[str, Any]) -> Dict[str, Any]:
    """An ACP tool call as the tool_use block Omni's activity lines are made from."""
    raw = str(tc.get("name") or "").strip()
    kind = str(tc.get("kind") or "")
    name = TOOL_NAMES.get(raw.lower()) or ({"execute": "Bash", "read": "Read", "edit": "Edit", "search": "Grep",
                                             "fetch": "WebFetch"}.get(kind) if not raw else None) or raw or kind or "tool"
    args = tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else {}
    a = {ARG_NAMES.get(k, k): v for k, v in args.items()}
    if name == "Bash" and not a.get("command") and tc.get("title") and tc.get("title") not in ("shell", "bash"):
        a["command"] = tc["title"]
    if name == "Agent":
        a.setdefault("description", a.get("prompt") or tc.get("title") or "")
    if name not in TOOL_NAMES.values() and not a and tc.get("title") and tc["title"] != raw:
        a = {"description": tc["title"]}
    return {"type": "tool_use", "id": str(tc.get("toolCallId") or ""), "name": name, "input": a}


def _hunks(patch: str) -> List[Dict[str, Any]]:
    """A unified diff as structuredPatch hunks (oldStart, newStart, lines)."""
    out: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for ln in patch.splitlines():
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", ln)
        if m:
            cur = {"oldStart": int(m.group(1)), "oldLines": int(m.group(2) or 1), "newStart": int(m.group(3)),
                   "newLines": int(m.group(4) or 1), "lines": []}
            out.append(cur)
        elif cur is not None and ln[:1] in ("-", "+", " ") and not ln.startswith(("--- ", "+++ ")):
            cur["lines"].append(ln)
        elif cur is not None and ln == "":
            cur["lines"].append(" ")
    return out


def edit_result(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What an edit changed, as {"filePath", "structuredPatch"}: from OpenCode's patch (rawOutput.metadata.files), else
    from the ACP diff content (old and new text of the file)."""
    meta = ((update.get("rawOutput") or {}).get("metadata") or {}) if isinstance(update.get("rawOutput"), dict) else {}
    files = meta.get("files") if isinstance(meta.get("files"), list) else []
    hunks, path = [], ""
    for f in files:
        if isinstance(f, dict) and isinstance(f.get("patch"), str):
            hunks += _hunks(f["patch"])
            path = path or str(f.get("file") or "")
    if not hunks and isinstance(meta.get("diff"), str):
        hunks = _hunks(meta["diff"])
    if not hunks:
        for c in update.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "diff":
                old = str(c.get("oldText") or "").splitlines()
                new = str(c.get("newText") or "").splitlines()
                diff = "\n".join(difflib.unified_diff(old, new, lineterm="", n=1))
                hunks += _hunks(diff)
                path = path or str(c.get("path") or "")
    if not hunks:
        return None
    return {"filePath": path, "structuredPatch": hunks}


def _content_text(update: Dict[str, Any]) -> str:
    parts = []
    for c in update.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "content" and isinstance(c.get("content"), dict):
            parts.append(str(c["content"].get("text") or ""))
    return "\n".join(p for p in parts if p)


class _Turn:
    """Turns one prompt's ACP updates into Omni's stream, through the same feed Claude Code's activity uses."""

    def __init__(self, feed: _Feed, sid: str):
        self.feed, self.sid = feed, sid
        self.tools: Dict[str, Dict[str, Any]] = {}     # toolCallId -> merged tool call, "started"
        self.sub_text: Dict[str, str] = {}              # a subagent's words so far, by its session
        self.used = self.size = 0
        self.cost = 0.0
        self.got_text = False

    def _flush_sub(self, sid: str) -> List[Dict[str, Any]]:
        text = self.sub_text.pop(sid, "")
        w = self.feed.sub_words(text) if text.strip() else None
        return [w] if w is not None else []

    def update(self, sid: str, u: Dict[str, Any]) -> List[Dict[str, Any]]:
        f, kind = self.feed, u.get("sessionUpdate")
        sub = bool(sid) and sid != self.sid             # a child session: OpenCode's subagent (task tool)
        out: List[Dict[str, Any]] = []
        if kind in ("agent_thought_chunk", "agent_message_chunk"):
            text = str((u.get("content") or {}).get("text") or "")
            if not text:
                return out
            if sub:
                if kind == "agent_message_chunk":
                    self.sub_text[sid] = self.sub_text.get(sid, "") + text
                return out
            if kind == "agent_thought_chunk":
                out += f.activity("thinking")
                out.append(f.think(text))
            else:
                out += f.activity("writing")
                self.got_text = True
                out.append(f.text(text))
        elif kind in ("tool_call", "tool_call_update"):
            if sub:
                out += self._flush_sub(sid)
            tid = str(u.get("toolCallId") or "")
            tc = self.tools.setdefault(tid, {"started": False})
            for k in ("name", "title", "kind", "rawInput", "locations"):
                if u.get(k) not in (None, {}, [], ""):
                    tc[k] = u[k]
            tc["toolCallId"] = tid
            status = str(u.get("status") or "")
            if not tc["started"] and status in ("in_progress", "completed", "failed") and (tc.get("rawInput") or status != "in_progress"):
                tc["started"] = True
                block = tool_block(tc)
                if block["name"] == "TodoWrite" and not sub and self._same_plan(block["input"].get("todos")):
                    tc["quiet"] = True                  # the plan update already showed it
                else:
                    out += f.tool_start(block, sub)
            elif not tc["started"] and kind == "tool_call":
                out += f.activity("preparing", str(tc.get("name") or tc.get("title") or "tool"))
            if status in ("completed", "failed") and tc["started"] and not tc.get("ended"):
                tc["ended"] = True
                if not tc.get("quiet"):
                    result = {"tool_use_id": tid, "content": _content_text(u), "is_error": status == "failed"}
                    out += f.tool_end(result, edit_result(u))
        elif kind == "plan" and not sub:
            entries = [e for e in u.get("entries") or [] if isinstance(e, dict)]
            if entries and not self._same_plan(entries):
                lines = f._plan_update("TodoWrite", {"todos": entries})
                if lines:
                    out.append(f.think(lines, line=True))
                out += f.activity()
        elif kind == "usage_update" and not sub:
            self.used = int(u.get("used") or 0)
            self.size = int(u.get("size") or 0)
            cost = u.get("cost") if isinstance(u.get("cost"), dict) else {}
            try:
                self.cost = float(cost.get("amount") or 0.0)
            except (TypeError, ValueError):
                pass
        return out

    def _same_plan(self, entries: Any) -> bool:
        if not isinstance(entries, list):
            return False
        have = [(t["content"], t["status"]) for t in self.feed.plan]
        new = [(" ".join(str(e.get("content") or "").split())[:90], str(e.get("status") or "pending"))
               for e in entries if isinstance(e, dict)]
        return bool(have) and have == new

    def finish(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for sid in list(self.sub_text):
            out += self._flush_sub(sid)
        return out


# ----------------------------------------------------------------------------------------------- permissions
def _pick(options: List[Dict[str, Any]], prefer: Tuple[str, ...]) -> Optional[str]:
    for kind in prefer:
        for o in options:
            if o.get("kind") == kind:
                return str(o.get("optionId"))
    return None


def answer_permission(params: Dict[str, Any], policy: str, approver: Optional[Callable]) -> Dict[str, Any]:
    """The reply to session/request_permission: OpenCode's own option ids, chosen by the policy or by you."""
    options = [o for o in params.get("options") or [] if isinstance(o, dict)]
    tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    choice: Optional[str] = None
    if policy == "allow":
        choice = _pick(options, ("allow_once", "allow_always"))
    elif policy == "deny":
        choice = _pick(options, ("reject_once", "reject_always"))
    elif callable(approver):
        try:
            verdict = approver(str(tc.get("title") or tc.get("name") or "a tool"), tc.get("rawInput") or {}, tc.get("kind") or "")
        except Exception:
            verdict = {"behavior": "deny"}
        if verdict.get("behavior") == "allow":
            choice = _pick(options, ("allow_always", "allow_once") if verdict.get("always") else ("allow_once", "allow_always"))
        else:
            choice = _pick(options, ("reject_once", "reject_always"))
    else:
        choice = _pick(options, ("allow_once", "allow_always"))     # no window to ask in: OpenCode's rules decide
    if choice is None:
        return {"outcome": {"outcome": "cancelled"}}
    return {"outcome": {"outcome": "selected", "optionId": choice}}


# ----------------------------------------------------------------------------------------------- the stream
def _prompt_blocks(context: Dict[str, Any], resuming: bool) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = [{"type": "text", "text": turn_prompt(context, resuming)}]
    msgs = [m for m in context.get("messages") or [] if m.get("role") in ("user", "assistant")]
    cut = len(msgs)
    while cut > 0 and msgs[cut - 1].get("role") == "user":
        cut -= 1
    for m in msgs[cut:]:
        content = m.get("content")
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "image" and b.get("data"):
                blocks.append({"type": "image", "mimeType": b.get("mimeType") or "image/png", "data": b["data"]})
    return blocks


def _open_session(live: _Agent, cwd: str, sid: Optional[str], dirs: List[str]) -> bool:
    """Resume the remembered session if the agent can, else start one. True when an earlier session continues."""
    caps = live.capabilities.get("sessionCapabilities") or {}
    base = {"cwd": cwd, "mcpServers": []}
    if dirs and "additionalDirectories" in caps:
        base["additionalDirectories"] = dirs
    if sid:
        for method, ok in (("session/resume", "resume" in caps), ("session/load", bool(live.capabilities.get("loadSession")))):
            if not ok:
                continue
            try:
                res = live.request(method, dict(base, sessionId=sid), timeout=INIT_TIMEOUT)
                live.session_id = sid
                _take_config(live, res)
                _drain_replay(live)
                return True
            except AcpError:
                continue
    res = live.request("session/new", base, timeout=INIT_TIMEOUT)
    live.session_id = str(res.get("sessionId") or "")
    if not live.session_id:
        raise AcpError("session/new returned no session id")
    _take_config(live, res)
    return False


def _drain_replay(live: _Agent) -> None:
    """session/load replays the conversation as updates: they are history, not this turn."""
    end = time.time() + 0.3
    while time.time() < end:
        try:
            msg = live.out.get(timeout=0.05)
        except queue.Empty:
            continue
        if msg is None:
            live.out.put(None)
            return
        if msg.get("method") and "id" in msg:            # a request: answer it later in the turn loop
            live.out.put(msg)
            return


def _take_config(live: _Agent, res: Dict[str, Any]) -> None:
    opts = res.get("configOptions")
    if isinstance(opts, list):
        live.config_options = [o for o in opts if isinstance(o, dict)]
        live.config = {str(o.get("id")): str(o.get("currentValue")) for o in live.config_options if o.get("id")}


def _set_config(live: _Agent, config_id: str, value: str) -> None:
    if not value or live.config.get(config_id) == value:
        return
    opt = next((o for o in live.config_options if o.get("id") == config_id), None)
    if opt is not None and opt.get("options") and value not in [str(x.get("value")) for x in opt["options"]]:
        return                                          # the agent does not offer it (a model it is not signed in to...)
    res = live.request("session/set_config_option", {"sessionId": live.session_id, "configId": config_id, "value": value})
    _take_config(live, res)
    live.config[config_id] = value


def _effort_id(live: _Agent) -> Optional[str]:
    opt = next((o for o in live.config_options if o.get("category") == "thought_level"), None)
    return str(opt["id"]) if opt else None


def models_from_config(provider: str, live: _Agent) -> List[Dict[str, Any]]:
    opt = next((o for o in live.config_options if o.get("category") == "model" or o.get("id") == "model"), None)
    out = []
    for x in (opt or {}).get("options") or []:
        if isinstance(x, dict) and x.get("value"):
            name = str(x.get("name") or "")
            out.append(catalog_entry(provider, str(x["value"]), name.split(" / ", 1)[-1] if " / " in name else name))
    return out


def stream_acp(model: Dict[str, Any], context: Dict[str, Any], options: Dict[str, Any],
               _popen: Callable = subprocess.Popen) -> Iterator[Dict[str, Any]]:
    from .stream import AbortedError, ProviderError, _Builder
    provider = str(model.get("provider") or "opencode-cli")
    if provider not in AGENTS:
        raise ProviderError(f"No ACP agent is set up for {provider}.", status=400)
    spec = AGENTS[provider]
    settings = options.get("acpSettings") if isinstance(options.get("acpSettings"), dict) else {}
    custom = settings.get("command")                    # the whole launch command (another ACP agent, tests)
    cmd = [str(x) for x in custom] if isinstance(custom, list) and custom else find_agent(provider, settings.get("path"))
    if cmd is None:
        raise ProviderError(f"The {spec['program']} program was not found. Install {spec['name']} ({spec['install']}) "
                            f"or set {spec['settings']}.path in settings.", status=400)
    b = _Builder(model)
    cwd = os.path.abspath(options.get("cwd") or os.getcwd())
    agent_dir = options.get("agentDir")
    conv = str(options.get("sessionKey") or "") or conversation_key(context)
    key = (provider, conv)
    store_key = f"{provider}:{conv}"
    persistent = settings.get("persistent", True) is not False
    try:
        idle = float(settings.get("idleMinutes", IDLE_SECONDS / 60)) * 60
    except (TypeError, ValueError):
        idle = IDLE_SECONDS
    env = dict(os.environ)
    sig = (tuple(cmd), cwd)
    live: Optional[_Agent] = None
    stale: List[_Agent] = []
    with _LOCK:
        now = time.time()
        stale = [lv for lv in _sweep(now) if lv is not None]
        for k, lv in list(_LIVE.items()):
            if k != key and not lv.busy.locked() and now - lv.used > idle:
                stale.append(_LIVE.pop(k))
        cur = _LIVE.get(key)
        if cur is not None and (cur.sig != sig or not cur.alive()) and not cur.busy.locked():
            stale.append(_LIVE.pop(key))
        elif cur is not None:
            live = cur
    for lv in stale:
        lv.close()
    if live is not None and not live.busy.acquire(blocking=False):
        raise ProviderError(f"{spec['name']} is still answering the previous message in this conversation.", status=409)
    resuming = live is not None
    signal = options.get("signal")
    finished = False
    try:
        if live is None:
            try:
                live = _Agent(cmd if custom else cmd + spec["args"], cwd, env, popen=_popen)
            except OSError as e:
                raise ProviderError(f"Could not start {spec['name']}: {e}", status=400)
            live.busy.acquire()
            live.sig = sig
            try:
                init = live.request("initialize", {"protocolVersion": 1, "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}, timeout=INIT_TIMEOUT)
                live.capabilities = init.get("agentCapabilities") or {}
                resuming = _open_session(live, cwd, recall_session(agent_dir, store_key, cwd), list(options.get("addDirs") or []))
            except AcpError as e:
                detail = live.stderr_text().strip()[-400:]
                live.close()
                hint = " - sign in with `opencode auth login`" if "auth" in (str(e) + detail).lower() else ""
                raise ProviderError(f"{spec['name']} did not start: {e}{(' - ' + detail) if detail else ''}{hint}", status=400)
            if persistent:
                with _LOCK:
                    _LIVE[key] = live
            remember_session(agent_dir, store_key, live.session_id or "", cwd)
            if agent_dir:                               # the model names it offers, for /model
                try:
                    from .discovery import save_cached_provider
                    found = models_from_config(provider, live)
                    if found:
                        save_cached_provider(Path(agent_dir), provider, found)
                except Exception:
                    pass
        try:
            _set_config(live, "model", str(model.get("cliModel") or model.get("id") or ""))
            eff = _effort_id(live)
            level = str(options.get("reasoning") or "")
            if eff and level in EFFORT:
                _set_config(live, eff, EFFORT[level])
            elif eff and level in ("", "off"):
                _set_config(live, eff, "default")
            if settings.get("mode"):
                _set_config(live, "mode", str(settings["mode"]))
        except AcpError as e:
            raise ProviderError(f"{spec['name']}: {e}", status=400)
        try:
            diff_lines = max(0, int(settings.get("diffPreviewLines", DIFF_PREVIEW_LINES)))
        except (TypeError, ValueError):
            diff_lines = DIFF_PREVIEW_LINES
        feed = _Feed(b, cwd, diff_lines)
        feed.key = conv                                 # its edits are listed by /changes
        turn = _Turn(feed, live.session_id or "")
        approver = options.get("acpApprover")
        policy = str(settings.get("permissions") or ("ask" if callable(approver) else "allow")).lower()
        yield {"type": "start"}
        yield from feed.activity("starting")
        rid = live.send("session/prompt", {"sessionId": live.session_id, "prompt": _prompt_blocks(context, resuming)}, wait=False)
        live.in_turn = True
        result: Optional[Dict[str, Any]] = None
        error: Optional[str] = None
        cancel_at: Optional[float] = None
        while True:
            if signal is not None and getattr(signal, "aborted", False) and cancel_at is None:
                cancel_at = time.time()
                try:
                    live.notify("session/cancel", {"sessionId": live.session_id})
                except AcpError:
                    break
            if cancel_at is not None and time.time() - cancel_at > CANCEL_GRACE:
                live.close()
                break
            if live.steers:
                live.steers = 0
                yield feed.think(f"✉ {spec['name']} got your message\n", line=True)
            try:
                msg = live.out.get(timeout=0.25)
            except queue.Empty:
                continue
            if msg is None:
                break
            method = msg.get("method")
            if method == "session/update":
                p = msg.get("params") or {}
                for ev in turn.update(str(p.get("sessionId") or ""), p.get("update") or {}):
                    yield ev
            elif method == "session/request_permission" and "id" in msg:
                live.respond(msg["id"], answer_permission(msg.get("params") or {}, policy, approver))
            elif method and "id" in msg:                 # fs/terminal requests: this client offers none
                live.respond(msg["id"], error={"code": -32601, "message": f"Method not found: {method}"})
            elif msg.get("id") == rid:
                if msg.get("error"):
                    e = msg["error"]
                    error = str(e.get("message") or e)
                else:
                    result = msg.get("result") or {}
                finished = True
                break
        for ev in turn.finish():
            yield ev
        live.in_turn = False
        if signal is not None and getattr(signal, "aborted", False):
            raise AbortedError()
        if error:
            raise ProviderError(f"{spec['name']}: {error[:500]}", status=400)
        if not finished:
            raise ProviderError(f"{spec['name']} exited: {live.stderr_text().strip()[-500:] or 'no reply'}", status=400)
        stop = str((result or {}).get("stopReason") or "end_turn")
        if stop == "cancelled":
            raise AbortedError()
        if stop == "refusal":
            raise ProviderError(f"{spec['name']}: the model refused to continue", status=400)
        b.stop_reason = "length" if stop in ("max_tokens", "max_turn_requests") else "stop"
        usage = (result or {}).get("usage") or {}
        out_t = int(usage.get("outputTokens") or 0) + int(usage.get("thoughtTokens") or 0)
        cache_r = int(usage.get("cachedReadTokens") or 0)
        cache_w = int(usage.get("cachedWriteTokens") or 0)
        b.usage["output"] = out_t
        b.usage["cacheRead"] = cache_r
        b.usage["cacheWrite"] = cache_w
        # the context now holds `used` tokens (usage_update); the prompt's own totals add up every model call
        b.usage["input"] = max(0, turn.used - cache_r - cache_w - out_t) if turn.used else int(usage.get("inputTokens") or 0)
        feed.out_tokens, feed.cost = out_t, turn.cost
        message = b.message()
        message["turnSummary"] = feed.summary_line()
        message["turnUsage"] = {"input": int(usage.get("inputTokens") or 0), "output": out_t, "cacheRead": cache_r,
                                "cacheWrite": cache_w}
        if turn.size:
            message["contextWindow"] = turn.size
            model["contextWindow"] = turn.size
        yield {"type": "done", "message": message}
    finally:
        if live is not None:
            live.in_turn = False
            live.used = time.time()
            aborted = signal is not None and getattr(signal, "aborted", False)
            if persistent and finished and live.alive() and not aborted:
                live.busy.release()
            else:
                with _LOCK:
                    if _LIVE.get(key) is live:
                        _LIVE.pop(key)
                if live.busy.locked():
                    live.busy.release()
                live.close()


def steer_live(provider: str, conv: str, text: str) -> bool:
    """Put a message into the running turn (OpenCode: `_session/steering`). False when nothing is running or the agent
    did not take it, so the caller queues it instead."""
    spec = AGENTS.get(provider) or {}
    with _LOCK:
        live = _LIVE.get((provider, conv))
    if live is None or not live.in_turn or not live.session_id or not spec.get("steer"):
        return False
    try:
        res = live.request(spec["steer"], {"sessionId": live.session_id, "prompt": [{"type": "text", "text": text}]},
                           timeout=10.0)
    except AcpError:
        return False
    if str(res.get("outcome") or "") in ("injected", "queued", "accepted"):
        live.steers += 1
        return True
    return False


def run_task(provider: str, model_id: str, prompt: str, cwd: str, *, settings: Optional[Dict[str, Any]] = None,
             agent_dir: Optional[str] = None, reasoning: str = "", signal: Any = None, approver: Optional[Callable] = None,
             on_event: Optional[Callable[[Dict[str, Any]], None]] = None, timeout: float = 1800.0) -> Dict[str, Any]:
    """One self-contained job for the agent, in its own fresh session (the opencode_task tool, Omni's subagents):
    {"text": the final answer, "summary": what it did in one line, "thinking": its activity lines}."""
    import uuid
    model = catalog_entry(provider, model_id)
    perms = (settings or {}).get("taskPermissions") or ("ask" if callable(approver) else "allow")
    opts = {"cwd": cwd, "sessionKey": f"task-{uuid.uuid4().hex[:12]}", "agentDir": None,
            "acpSettings": dict(settings or {}, persistent=False, permissions=perms),
            "reasoning": reasoning, "signal": signal, "acpApprover": approver}
    ctx = {"messages": [{"role": "user", "content": prompt}]}
    started = time.time()
    final: Dict[str, Any] = {}
    for ev in stream_acp(model, ctx, opts):
        if on_event is not None:
            try:
                on_event(ev)
            except Exception:
                pass
        if ev.get("type") == "done":
            final = ev["message"]
        if time.time() - started > timeout:
            raise TimeoutError(f"{AGENTS[provider]['name']} task took longer than {timeout:.0f}s")
    content = final.get("content") or []
    return {"text": "".join(x.get("text", "") for x in content if x.get("type") == "text").strip(),
            "thinking": "".join(x.get("thinking", "") for x in content if x.get("type") == "thinking"),
            "summary": final.get("turnSummary") or "", "usage": final.get("usage") or {}}
