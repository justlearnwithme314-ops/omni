"""Agent Client Protocol (ACP) server: editors that speak ACP (Zed and others) use Omni as their coding agent.

    omni acp [--profile NAME] [--model PATTERN]     serve ACP on stdin/stdout (the editor starts this)
    omni acp --print-config                         the `agent_servers` snippet for Zed's settings.json

Transport: JSON-RPC 2.0, one JSON object per line, UTF-8. stdout carries nothing but protocol lines; logs go to
stderr (`OMNI_ACP_DEBUG=1` for a trace). Standard library only - the wire format is written by hand.

Client -> agent
    initialize          -> {protocolVersion: 1, agentCapabilities, agentInfo, authMethods: []}
    authenticate        -> {}                                  (nothing to do: Omni reads its own credentials)
    session/new         {cwd, mcpServers} -> {sessionId}
    session/load        {sessionId, cwd, mcpServers} -> {}     history is replayed as session/update first
    session/prompt      {sessionId, prompt: [content blocks]} -> {stopReason}
    session/cancel      {sessionId}                            notification: aborts the running turn
Agent -> client
    session/update              notification {sessionId, update: {sessionUpdate: ..., ...}}
        agent_message_chunk / agent_thought_chunk / user_message_chunk   {content: {type: "text", text}}
        tool_call               {toolCallId, title, kind, status, rawInput, locations, content}
        tool_call_update        {toolCallId, status, content, ...}
        plan                    {entries: [{content, priority, status}]}
    session/request_permission  request {sessionId, toolCall, options} -> {outcome: {outcome, optionId}}

Where the shapes come from
--------------------------
Read from Hermes' `acp_adapter` (it builds these through the `acp` Python package, with snake_case names):
  - the method set, and that `session/load` must stream the transcript *before* it answers;
  - `sessionUpdate` tags `agent_message_chunk`, `agent_thought_chunk`, `user_message_chunk`, `tool_call`,
    `tool_call_update`, `plan`, and that chunk content is a `{type: "text", text}` block;
  - tool calls: id, title, kind, status, content, locations (path, line), raw input / raw output; kinds
    read / edit / search / execute / fetch / think / other; a diff content item with path, old text, new text;
  - plan entries `{content, priority: "medium", status: pending | in_progress | completed}`;
  - permission options `{optionId, name, kind}` with kinds allow_once / allow_always / reject_once /
    reject_always, a tool-call-update payload attached to the request, and the answer's `selected` outcome
    carrying the option id;
  - stop reasons `end_turn`, `cancelled`, `refusal`; `initialize` answering protocol version, agent info
    (name, version), agent capabilities (load session, prompt capabilities), auth methods.
From memory of the ACP specification (the package hides the JSON names; not checked against a live client):
  - every camelCase spelling: `protocolVersion`, `agentCapabilities`, `loadSession`, `promptCapabilities`
    {image, audio, embeddedContext}, `mcpCapabilities` {http, sse}, `agentInfo`, `authMethods`, `sessionId`,
    `sessionUpdate`, `toolCallId`, `rawInput`, `rawOutput`, `optionId`, `stopReason`, `oldText`, `newText`,
    `mimeType`;
  - protocol version being the integer 1;
  - tool content items being `{type: "content", content: <block>}` and `{type: "diff", path, oldText, newText}`;
  - the permission answer `{outcome: {outcome: "selected", optionId}}` / `{outcome: {outcome: "cancelled"}}`;
  - prompt blocks `{type: "resource", resource: {uri, text | blob, mimeType}}` and
    `{type: "resource_link", uri, name, title, mimeType}`;
  - the stop reason `max_tokens`, and -32002 as the "resource not found" error code;
  - the shape of Zed's `agent_servers` setting (`type: "custom"`, `command`, `args`, `env`).
Left out on purpose: `messageId` on chunks (Hermes sets it; it is newer than the stable schema), session modes,
model selection, slash-command advertisement, `session/list`, client-side `fs/*` and `terminal/*` (Omni's own
tools touch the disk directly), and MCP servers handed over in `session/new` (accepted and ignored).
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import inspect
import io
import itertools
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

PROTOCOL_VERSION = 1
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
NOT_FOUND = -32002
MAX_TOOL_TEXT = 20_000
MAX_DIFF_BYTES = 256 * 1024
MAX_RESOURCE_CHARS = 512 * 1024
DEFAULT_PERMISSION_TIMEOUT = 300.0

KINDS = {"read": "read", "ls": "read", "edit": "edit", "write": "edit", "bash": "execute", "grep": "search",
         "find": "search", "tool_search": "search", "fetch": "fetch", "web_search": "search", "task": "other",
         "todo": "other", "codemode": "execute"}
EDIT_TOOLS = ("write", "edit")


def _log(*parts: Any) -> None:
    try:
        print("[omni acp]", *parts, file=sys.stderr, flush=True)
    except Exception:
        pass


def _debug(*parts: Any) -> None:
    if os.environ.get("OMNI_ACP_DEBUG"):
        _log(*parts)


def _version() -> str:
    try:
        from .. import __version__  # type: ignore
        return str(__version__)
    except Exception:
        return "0"


# ------------------------------------------------------------------------------------------ pure helpers
def tool_kind(name: str) -> str:
    """ACP tool kind for an Omni tool name: read / edit / execute / search / fetch / other."""
    n = (name or "").lower()
    if n in KINDS:
        return KINDS[n]
    for kind, words in (("fetch", ("fetch", "http", "browse", "download", "web")),
                        ("search", ("search", "grep", "find", "glob")),
                        ("execute", ("bash", "shell", "exec", "run", "terminal")),
                        ("edit", ("edit", "write", "patch")),
                        ("read", ("read", "view", "list"))):
        if any(w in n for w in words):
            return kind
    return "other"


def tool_title(name: str, args: Any) -> str:
    a = args if isinstance(args, dict) else {}
    for key in ("path", "command", "pattern", "url", "query", "question", "description"):
        v = a.get(key)
        if isinstance(v, str) and v.strip():
            first = v.strip().splitlines()[0]
            return f"{name}: {first[:120]}" + ("..." if len(first) > 120 or "\n" in v.strip() else "")
    return name or "tool"


def text_block(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


def tool_text(text: str) -> Dict[str, Any]:
    if len(text) > MAX_TOOL_TEXT:
        text = text[:MAX_TOOL_TEXT] + f"\n[... {len(text) - MAX_TOOL_TEXT} more characters]"
    return {"type": "content", "content": text_block(text)}


def diff_block(path: str, old: Optional[str], new: str) -> Dict[str, Any]:
    return {"type": "diff", "path": path, "oldText": old, "newText": new}


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            out.append(str(b.get("text") or ""))
        elif b.get("type") == "image":
            out.append("[image]")
    return "\n".join(out)


def path_from_uri(uri: str) -> Optional[str]:
    """A local path for a `file://` URI or a bare path; None for other schemes."""
    raw = (uri or "").strip()
    if not raw:
        return None
    if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in "/\\":
        return raw  # a bare Windows path, which urlparse would read as a scheme
    p = urlparse(raw)
    if not p.scheme:
        return unquote(raw)
    if p.scheme != "file" or p.netloc not in ("", "localhost"):
        return None
    path = unquote(p.path or "")
    if len(path) >= 3 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
        path = path[1:]  # file:///C:/x -> C:/x
    return path or None


def _mention(uri: str, cwd: str) -> str:
    path = path_from_uri(uri)
    if path is None:
        return uri
    try:
        rel = os.path.relpath(path, cwd)
        if not rel.startswith(".."):
            path = rel
    except ValueError:  # another drive
        pass
    return "@" + path.replace("\\", "/")


def prompt_from_blocks(blocks: Any, cwd: str = ".") -> Tuple[str, List[Dict[str, Any]]]:
    """ACP prompt content blocks -> (prompt text, images for `AgentSession.prompt`).

    Text is kept as is; an embedded `resource` contributes its text under an "[Attached file: ...]" header (Hermes'
    format); a `resource_link` becomes an `@path` mention for a local file, otherwise the URI."""
    parts: List[str] = []
    images: List[Dict[str, Any]] = []
    for b in blocks if isinstance(blocks, list) else []:
        if isinstance(b, str):
            parts.append(b)
            continue
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            if b.get("text"):
                parts.append(str(b["text"]))
        elif t == "resource_link":
            if b.get("uri"):
                parts.append(_mention(str(b["uri"]), cwd))
        elif t == "resource":
            r = b.get("resource") if isinstance(b.get("resource"), dict) else {}
            uri = str(r.get("uri") or "")
            name = os.path.basename(path_from_uri(uri) or uri) or uri or "resource"
            body = r.get("text")
            if body is None and r.get("blob"):
                mime = str(r.get("mimeType") or "")
                if mime.startswith("image/"):
                    images.append({"type": "image", "data": r["blob"], "mimeType": mime})
                    parts.append(f"[Attached image: {name}]")
                    continue
                try:
                    data = base64.b64decode(r["blob"])
                    body = data.decode("utf-8") if b"\x00" not in data else None
                except Exception:
                    body = None
                if body is None:
                    body = f"[Binary file omitted, mime={mime or 'unknown'}]"
            if body is None:
                if uri:
                    parts.append(_mention(uri, cwd))
                continue
            body = str(body)
            if len(body) > MAX_RESOURCE_CHARS:
                body = body[:MAX_RESOURCE_CHARS] + "\n[truncated]"
            parts.append(f"[Attached file: {name}]\nURI: {uri}\n\n{body}")
        elif t == "image":
            if b.get("data"):
                images.append({"type": "image", "data": b["data"], "mimeType": b.get("mimeType") or "image/png"})
            elif b.get("uri"):
                parts.append(str(b["uri"]))
    return "\n\n".join(parts), images


def plan_update(todos: Any) -> Optional[Dict[str, Any]]:
    """The todo tool's list as ACP's native plan (editors show it as a task panel)."""
    if not isinstance(todos, list):
        return None
    entries = []
    for t in todos:
        if isinstance(t, dict) and str(t.get("content") or "").strip():
            status = t.get("status") if t.get("status") in ("pending", "in_progress", "completed") else "pending"
            entries.append({"content": str(t["content"]), "priority": "medium", "status": status})
    return {"sessionUpdate": "plan", "entries": entries}


def permission_options(options: List[str]) -> List[Dict[str, str]]:
    """Picker choices -> ACP permission options. The option id is `opt<N>`, so the answer maps back by position."""
    out = []
    for i, label in enumerate(options):
        low = str(label).lower()
        if low.startswith("always"):
            kind = "allow_always"
        elif low.startswith(("deny", "reject", "no", "cancel", "keep ")):
            kind = "reject_once"
        else:
            kind = "allow_once"
        out.append({"optionId": f"opt{i}", "name": str(label), "kind": kind})
    return out


# ------------------------------------------------------------------------------------------ the session UI
class AcpUI:
    """`session.ui` for an ACP session: questions the agent asks (the permission gate, the `approvals`, `ask` and
    `plan` capabilities all go through `ext_select`) become `session/request_permission` requests to the editor.

    Create it unbound (`AcpUI()`) and pass it to `AgentSession(opts, ui=...)`; `serve` binds it to the connection.
    Unbound, or when the editor does not answer in time, every question resolves to its cancel value."""
    has_ui = True
    width, height = 100, 30

    def __init__(self) -> None:
        self.server: Optional["AcpServer"] = None
        self.session_id: Optional[str] = None

    def bind(self, server: "AcpServer", session_id: str) -> None:
        self.server, self.session_id = server, session_id

    def ext_select(self, title: str = "", options: Optional[List[str]] = None, **_: Any) -> Optional[str]:
        options = [str(o) for o in options or []]
        if self.server is None or not self.session_id or not options:
            return None
        return self.server.request_permission(self.session_id, title, options)

    def ext_confirm(self, title: str = "", message: str = "", **_: Any) -> bool:
        if self.server is None or not self.session_id:
            return False
        q = f"{title}\n{message}".strip() if message else title
        return self.server.request_permission(self.session_id, q, ["Allow", "Reject"]) == "Allow"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("ext_"):  # input, notify, setStatus, ...: nothing in ACP to show them with
            return lambda **kw: None
        raise AttributeError(name)


# ------------------------------------------------------------------------------------------ per-session state
DEFAULT_MODES = ("code", "plan", "ask", "architect", "default")


def _is_full_agent(agent: Any) -> bool:
    """True for real AgentSession-like agents; False for lightweight test stubs."""
    return hasattr(agent, "context_usage") or hasattr(agent, "registry")


def _iso_utc(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _acp_kv_dict(raw: Any) -> Dict[str, str]:
    """Normalize ACP env/headers list-of-pairs or dict into a flat dict."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if v is not None}
    out: Dict[str, str] = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name") is not None:
                out[str(item["name"])] = str(item.get("value") or "")
    return out


class _Session:
    def __init__(self, server: "AcpServer", session_id: str, agent: Any):
        self.server, self.id, self.agent = server, session_id, agent
        self.lock = threading.Lock()
        self.running = False
        self.cancelled = False
        self.announced: Dict[str, str] = {}        # toolCallId -> tool name (a tool_call was sent)
        self.active: List[str] = []                # toolCallIds executing now
        self.snapshots: Dict[str, Tuple[str, Optional[str]]] = {}  # toolCallId -> (abs path, text before)
        self.last_stop: Optional[str] = None
        self.error: Optional[str] = None
        self.refused = False
        self.mode: str = "code"
        self._msg_seq = 0
        self._active_msg_id: Optional[str] = None
        self._active_thought_id: Optional[str] = None
        self.attached_mcp: List[str] = []
        self.unsubscribe = agent.subscribe(self.on_event)

    def _next_id(self, prefix: str) -> str:
        self._msg_seq += 1
        return f"{prefix}-{self.id[:8]}-{self._msg_seq}"

    # -- outgoing
    def update(self, update: Dict[str, Any]) -> None:
        self.server.notify("session/update", {"sessionId": self.id, "update": update})

    def emit_available_commands(self) -> None:
        cmds: List[Dict[str, Any]] = []
        seen = set()
        cmd_reg = getattr(self.agent, "commands", None)
        all_fn = getattr(cmd_reg, "all", None) if cmd_reg is not None else None
        if callable(all_fn):
            try:
                for entry in all_fn() or []:
                    if isinstance(entry, tuple) and len(entry) >= 2:
                        name, desc = str(entry[0]).lstrip("/"), str(entry[1] or "")
                    elif isinstance(entry, dict):
                        name = str(entry.get("name") or "").lstrip("/")
                        desc = str(entry.get("description") or "")
                    else:
                        continue
                    if name and name not in seen:
                        seen.add(name)
                        cmds.append({"name": name, "description": desc})
            except Exception:
                pass
        for name, desc in (("help", "Show available commands"), ("model", "Switch or inspect model"),
                           ("compact", "Compact conversation context"), ("clear", "Clear session history")):
            if name not in seen:
                seen.add(name)
                cmds.append({"name": name, "description": desc})
        self.update({"sessionUpdate": "available_commands_update", "availableCommands": cmds})

    def emit_usage_update(self) -> None:
        fn = getattr(self.agent, "context_usage", None)
        used, size = 0, 0
        if callable(fn):
            try:
                info = fn() or {}
                used = int(info.get("used") or info.get("tokens") or 0)
                size = int(info.get("size") or info.get("contextWindow") or 0)
            except Exception:
                pass
        cost_total = 0.0
        sessions = getattr(self.agent, "sessions", None)
        entries = getattr(sessions, "entries", None) or []
        for e in entries:
            if e.get("type") == "message":
                m = e.get("message") or {}
                if m.get("role") == "assistant":
                    c = ((m.get("usage") or {}).get("cost") or {}).get("total")
                    if isinstance(c, (int, float)):
                        cost_total += float(c)
        upd: Dict[str, Any] = {"sessionUpdate": "usage_update", "used": used, "size": size}
        if cost_total > 0:
            upd["cost"] = {"amount": round(cost_total, 6), "currency": "USD"}
        self.update(upd)

    def emit_session_info_update(self) -> None:
        sessions = getattr(self.agent, "sessions", None)
        title = None
        if sessions is not None:
            sn = getattr(sessions, "session_name", None)
            if callable(sn):
                try:
                    title = sn()
                except Exception:
                    title = None
            if not title:
                for e in getattr(sessions, "entries", None) or []:
                    if e.get("type") == "message":
                        m = e.get("message") or {}
                        if m.get("role") == "user":
                            txt = _content_text(m.get("content")).strip().replace("\n", " ")
                            if txt:
                                title = txt[:80]
                                break
        self.update({
            "sessionUpdate": "session_info_update",
            "title": title or f"Session {self.id[:8]}",
            "updatedAt": _iso_utc(),
        })

    def attach_mcp_servers(self, servers: Any) -> List[str]:
        if not isinstance(servers, list) or not servers:
            return []
        mcp = getattr(self.agent, "mcp", None)
        if mcp is None and hasattr(self.agent, "agent_dir") and hasattr(self.agent, "cwd"):
            try:
                from .mcp import McpManager
                mcp = McpManager(
                    self.agent.agent_dir,
                    self.agent.cwd,
                    bool(getattr(self.agent, "trusted", False)),
                    on_change=getattr(self.agent, "_on_mcp_change", None),
                )
                self.agent.mcp = mcp
            except Exception as exc:
                _log(f"mcp init failed: {exc}")
                mcp = None
        attached: List[str] = []
        for idx, srv in enumerate(servers):
            if not isinstance(srv, dict):
                continue
            name = str(srv.get("name") or f"acp-mcp-{idx + 1}")
            cfg: Optional[Dict[str, Any]] = None
            stype = str(srv.get("type") or "").lower()
            if stype in ("http", "sse") or ("url" in srv and "command" not in srv):
                url = str(srv.get("url") or "").strip()
                if url:
                    cfg = {"url": url}
                    hdrs = _acp_kv_dict(srv.get("headers"))
                    if hdrs:
                        cfg["headers"] = hdrs
            elif srv.get("command"):
                cfg = {"command": str(srv["command"]), "args": [str(a) for a in (srv.get("args") or [])]}
                env = _acp_kv_dict(srv.get("env"))
                if env:
                    cfg["env"] = env
            if cfg is None:
                continue
            attached.append(name)
            if mcp is not None and hasattr(mcp, "register"):
                try:
                    mcp.register(name, cfg)
                except Exception as exc:
                    _log(f"mcp register {name}: {exc}")
        if attached:
            self.attached_mcp.extend(n for n in attached if n not in self.attached_mcp)
            on_chg = getattr(self.agent, "_on_mcp_change", None)
            if callable(on_chg):
                try:
                    on_chg()
                except Exception:
                    pass
        return attached

    def _abs(self, path: str) -> str:
        return path if os.path.isabs(path) else os.path.join(self.agent.cwd, path)

    def _read(self, path: str) -> Optional[str]:
        try:
            if os.path.getsize(path) > MAX_DIFF_BYTES:
                return None
            with open(path, encoding="utf-8") as f:
                return f.read()
        except (OSError, UnicodeDecodeError):
            return None

    def _announce(self, call_id: str, name: str, args: Any, status: str) -> None:
        a = args if isinstance(args, dict) else {}
        upd: Dict[str, Any] = {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": tool_title(name, a),
                               "kind": tool_kind(name), "status": status, "rawInput": a}
        if isinstance(a.get("path"), str) and a["path"]:
            loc: Dict[str, Any] = {"path": self._abs(a["path"])}
            if isinstance(a.get("offset"), int):
                loc["line"] = a["offset"]
            upd["locations"] = [loc]
        self.announced[call_id] = name
        self.update(upd)

    # -- incoming agent events (worker and tool-pool threads)
    def on_event(self, ev: Dict[str, Any]) -> None:
        try:
            self._on_event(ev)
        except Exception as e:  # a rendering problem must never break the turn
            _log(f"event {ev.get('type')}: {type(e).__name__}: {e}")

    def _on_event(self, ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "message_start":
            self._active_msg_id = None
            self._active_thought_id = None
        elif t == "message_update":
            d = ev.get("assistantMessageEvent") or {}
            if d.get("type") == "text_delta" and d.get("delta"):
                if self._active_msg_id is None:
                    self._active_msg_id = self._next_id("msg")
                self.update({
                    "sessionUpdate": "agent_message_chunk",
                    "messageId": self._active_msg_id,
                    "content": text_block(d["delta"]),
                })
            elif d.get("type") == "thinking_delta" and d.get("delta"):
                if self._active_thought_id is None:
                    self._active_thought_id = self._next_id("thought")
                self.update({
                    "sessionUpdate": "agent_thought_chunk",
                    "messageId": self._active_thought_id,
                    "content": text_block(d["delta"]),
                })
            elif d.get("type") == "toolcall_end" and isinstance(d.get("toolCall"), dict):
                c = d["toolCall"]
                self._announce(str(c.get("id")), str(c.get("name")), c.get("arguments"), "pending")
        elif t == "tool_execution_start":
            cid, name, args = str(ev.get("toolCallId")), str(ev.get("toolName")), ev.get("args") or {}
            if name in EDIT_TOOLS and isinstance(args.get("path"), str):
                p = self._abs(args["path"])
                self.snapshots[cid] = (p, self._read(p) if os.path.exists(p) else "")
            self.active.append(cid)
            if cid in self.announced:
                self.update({"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "in_progress"})
            else:
                self._announce(cid, name, args, "in_progress")
        elif t == "tool_execution_end":
            self._tool_end(ev)
        elif t == "message_end":
            m = ev.get("message") or {}
            self._active_msg_id = None
            self._active_thought_id = None
            if m.get("role") == "assistant":
                self.last_stop = m.get("stopReason")
                if m.get("stopReason") == "error":
                    self.error = str(m.get("errorMessage") or "the model request failed")
        elif t == "error":
            self.error = str(ev.get("message") or "error")
        elif t == "notice" and "blocked by a hook" in str(ev.get("message") or ""):
            self.refused = True
            self.update({
                "sessionUpdate": "agent_message_chunk",
                "messageId": self._next_id("msg"),
                "content": text_block(str(ev["message"])),
            })

    def _tool_end(self, ev: Dict[str, Any]) -> None:
        cid, name = str(ev.get("toolCallId")), str(ev.get("toolName"))
        result = ev.get("result") if isinstance(ev.get("result"), dict) else {}
        failed = bool(ev.get("isError"))
        if cid in self.active:
            self.active.remove(cid)
        content: List[Dict[str, Any]] = []
        snap = self.snapshots.pop(cid, None)
        if snap and not failed:
            path, old = snap
            new = self._read(path)
            if old is not None and new is not None and old != new:
                content.append(diff_block(path, old or None, new))
        text = _content_text(result.get("content"))
        if text:
            content.append(tool_text(text))
        self.announced.pop(cid, None)
        self.update({"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "failed" if failed else "completed",
                     "content": content})
        if name == "todo" and not failed:
            plan = plan_update((result.get("details") or {}).get("todos"))
            if plan:
                self.update(plan)

    def close_open_tool_calls(self) -> None:
        """A call the model emitted but the loop never ran (aborted, skipped) must not spin forever."""
        for cid in list(self.announced):
            self.announced.pop(cid, None)
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "failed",
                         "content": [tool_text("This tool call ended without a result.")]})
        self.active.clear()
        self.snapshots.clear()

    # -- history
    def replay(self) -> None:
        for idx, e in enumerate(self.agent.sessions.get_branch()):
            if e.get("type") != "message":
                continue
            m = e.get("message") or {}
            role = m.get("role")
            eid = str(e.get("id") or idx)
            if role == "user":
                text = _content_text(m.get("content"))
                if text:
                    self.update({"sessionUpdate": "user_message_chunk", "messageId": f"replay-user-{eid}",
                                 "content": text_block(text)})
            elif role == "assistant":
                for b in m.get("content") or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "thinking" and b.get("thinking"):
                        self.update({"sessionUpdate": "agent_thought_chunk", "messageId": f"replay-thought-{eid}",
                                     "content": text_block(b["thinking"])})
                    elif b.get("type") == "text" and b.get("text"):
                        self.update({"sessionUpdate": "agent_message_chunk", "messageId": f"replay-msg-{eid}",
                                     "content": text_block(b["text"])})
                    elif b.get("type") == "toolCall":
                        self._announce(str(b.get("id")), str(b.get("name")), b.get("arguments"), "pending")
            elif role == "toolResult":
                cid = str(m.get("toolCallId"))
                text = _content_text(m.get("content"))
                self.announced.pop(cid, None)
                self.update({"sessionUpdate": "tool_call_update", "toolCallId": cid,
                             "status": "failed" if m.get("isError") else "completed",
                             "content": [tool_text(text)] if text else []})
        self.close_open_tool_calls()


# ------------------------------------------------------------------------------------------ the server
class AcpServer:
    def __init__(self, make_session: Callable[..., Any], stdin: Any, stdout: Any,
                 permission_timeout: Optional[float] = None):
        self.make_session = make_session
        self.stdin, self.stdout = stdin, stdout
        self.binary = isinstance(stdout, (io.RawIOBase, io.BufferedIOBase))  # sys.stdout.buffer; else a text stream
        if permission_timeout is None:
            try:
                permission_timeout = float(os.environ.get("OMNI_ACP_PERMISSION_TIMEOUT") or DEFAULT_PERMISSION_TIMEOUT)
            except ValueError:
                permission_timeout = DEFAULT_PERMISSION_TIMEOUT
        self.permission_timeout = permission_timeout
        self.sessions: Dict[str, _Session] = {}
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.pending: Dict[str, Dict[str, Any]] = {}   # our request id -> {event, result, session}
        self.ids = itertools.count(1)
        self.workers: List[threading.Thread] = []
        self.closed = False
        self.methods: Dict[str, Tuple[Callable[[Dict[str, Any]], Any], bool]] = {
            "initialize": (self.m_initialize, False),
            "authenticate": (self.m_authenticate, False),
            "session/new": (self.m_new, True),
            "session/load": (self.m_load, True),
            "session/resume": (self.m_resume, True),
            "session/fork": (self.m_fork, True),
            "session/list": (self.m_list, True),
            "session/set_model": (self.m_set_model, True),
            "session/set_mode": (self.m_set_mode, True),
            "session/set_config_option": (self.m_set_config_option, True),
            "session/prompt": (self.m_prompt, True),
            "session/cancel": (self.m_cancel, False),
        }

    # -- wire
    def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
        with self.write_lock:
            if self.closed and "method" in obj:
                return
            try:
                self.stdout.write(line.encode("utf-8") if self.binary else line)
                self.stdout.flush()
            except Exception as e:
                _debug(f"write failed: {e}")
        _debug("->", line.rstrip()[:400])

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def reply(self, rid: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "result": result})

    def fail(self, rid: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    # -- main loop
    def run(self) -> int:
        try:
            while True:
                line = self.stdin.readline()
                if not line:
                    break
                if isinstance(line, bytes):
                    line = line.decode("utf-8", errors="replace")
                line = line.strip().lstrip("\ufeff")
                if line:
                    self.handle_line(line)
        except KeyboardInterrupt:
            pass
        finally:
            self.close()
        return 0

    def handle_line(self, line: str) -> None:
        _debug("<-", line[:400])
        try:
            msg = json.loads(line)
        except ValueError as e:
            self.fail(None, PARSE_ERROR, f"Parse error: {e}")
            return
        if not isinstance(msg, dict):
            self.fail(None, INVALID_REQUEST, "Invalid request: expected a JSON object")
            return
        rid, method = msg.get("id"), msg.get("method")
        if method is None:  # an answer to one of our requests
            if "result" in msg or "error" in msg:
                self.resolve(str(rid), msg.get("result") if "error" not in msg else None)
            else:
                self.fail(rid, INVALID_REQUEST, "Invalid request: no method")
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        entry = self.methods.get(method) if isinstance(method, str) else None
        if entry is None:
            if rid is not None:  # unknown notifications are ignored, as JSON-RPC asks
                self.fail(rid, METHOD_NOT_FOUND, f"Method not found: {method}")
            return
        fn, threaded = entry
        if threaded:
            t = threading.Thread(target=self.call, args=(fn, rid, params), name=f"acp-{method}", daemon=False)
            with self.state_lock:
                self.workers = [w for w in self.workers if w.is_alive()] + [t]
            t.start()
        else:
            self.call(fn, rid, params)

    def call(self, fn: Callable[[Dict[str, Any]], Any], rid: Any, params: Dict[str, Any]) -> None:
        try:
            result = fn(params)
        except RpcError as e:
            if rid is not None:
                self.fail(rid, e.code, str(e))
            return
        except BaseException as e:  # SystemExit from session start included
            _log(f"{getattr(fn, '__name__', fn)}: {type(e).__name__}: {e}")
            if rid is not None:
                self.fail(rid, INTERNAL_ERROR, f"{type(e).__name__}: {e}")
            return
        if rid is not None:
            self.reply(rid, result)

    def close(self) -> None:
        """EOF: stop every turn, wait for the workers, shut the sessions down."""
        with self.write_lock:
            self.closed = True
        with self.state_lock:
            sessions = list(self.sessions.values())
            waiting = list(self.pending.values())
            workers = list(self.workers)
        for p in waiting:
            p["event"].set()
        for s in sessions:
            s.cancelled = True
            try:
                s.agent.abort()
            except Exception:
                pass
        for w in workers:
            w.join(timeout=30)
        for s in sessions:
            try:
                s.unsubscribe()
                s.agent.shutdown("quit")
            except Exception as e:
                _log(f"shutdown: {e}")
        with self.state_lock:
            self.sessions.clear()

    # -- agent -> client requests
    def resolve(self, rid: str, result: Any) -> None:
        with self.state_lock:
            p = self.pending.get(rid)
        if p is not None:
            p["result"] = result
            p["event"].set()

    def request(self, method: str, params: Dict[str, Any], timeout: float, session_id: Optional[str] = None) -> Any:
        """Send a request to the editor and block for its answer; None on timeout, error, cancel or EOF."""
        rid = f"omni-{next(self.ids)}"
        p = {"event": threading.Event(), "result": None, "session": session_id}
        with self.state_lock:
            if self.closed:
                return None
            self.pending[rid] = p
        try:
            self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if not p["event"].wait(timeout):
                _log(f"{method} timed out after {timeout:g}s")
            return p["result"]
        finally:
            with self.state_lock:
                self.pending.pop(rid, None)

    def request_permission(self, session_id: str, question: str, options: List[str]) -> Optional[str]:
        """Forward a question to the editor; returns the chosen option text, or None (rejected / cancelled / late)."""
        s = self.sessions.get(session_id)
        opts = permission_options(options)
        own_bubble = True
        call: Dict[str, Any] = {"toolCallId": f"perm-{next(self.ids)}", "title": question.strip().splitlines()[0][:200] if question.strip() else "Permission",
                                "kind": "other", "status": "pending", "content": [tool_text(question)]}
        if s is not None and len(s.active) == 1:  # asked from inside a tool: attach to that tool call
            cid = s.active[0]
            call = {"toolCallId": cid, "title": tool_title(s.announced.get(cid, ""), {}) + " - " + call["title"],
                    "content": [tool_text(question)]}
            own_bubble = False
        result = self.request("session/request_permission", {"sessionId": session_id, "toolCall": call, "options": opts},
                              self.permission_timeout, session_id)
        outcome = result.get("outcome") if isinstance(result, dict) else None
        picked = None
        if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
            for o, label in zip(opts, options):
                if o["optionId"] == outcome.get("optionId"):
                    picked = label
        if own_bubble and s is not None:
            allowed = picked is not None and not permission_options([picked])[0]["kind"].startswith("reject")
            s.update({"sessionUpdate": "tool_call_update", "toolCallId": call["toolCallId"],
                      "status": "completed" if allowed else "failed"})
        return picked

    # -- session metadata helpers
    def _models_meta(self, s: _Session) -> Optional[Dict[str, Any]]:
        reg = getattr(s.agent, "registry", None)
        cur = getattr(s.agent, "model", None)
        if reg is None and cur is None:
            return None
        available: List[Dict[str, Any]] = []
        if reg is not None and hasattr(reg, "all"):
            try:
                for m in reg.all() or []:
                    if isinstance(m, dict) and m.get("provider") and m.get("id"):
                        available.append({
                            "modelId": f"{m['provider']}/{m['id']}",
                            "name": str(m.get("name") or m["id"]),
                        })
            except Exception:
                pass
        cur_id = f"{cur['provider']}/{cur['id']}" if isinstance(cur, dict) and cur.get("provider") else ""
        if cur_id and not any(x["modelId"] == cur_id for x in available):
            available.insert(0, {"modelId": cur_id, "name": str(cur.get("name") or cur["id"])})
        return {"currentModelId": cur_id, "availableModels": available}

    def _modes_meta(self, s: _Session) -> Dict[str, Any]:
        return {
            "currentModeId": s.mode,
            "availableModes": [{"id": m, "name": m.capitalize()} for m in DEFAULT_MODES],
        }

    def _config_options(self, s: _Session) -> List[Dict[str, Any]]:
        opts: List[Dict[str, Any]] = [
            {
                "id": "mode",
                "name": "Mode",
                "type": "select",
                "currentValue": s.mode,
                "options": [{"value": m, "name": m.capitalize()} for m in DEFAULT_MODES],
            },
            {
                "id": "thinking",
                "name": "Thinking Level",
                "type": "select",
                "currentValue": str(getattr(s.agent, "thinking_level", "off") or "off"),
                "options": [{"value": lv, "name": lv.capitalize()}
                            for lv in ("off", "minimal", "low", "medium", "high", "xhigh")],
            },
        ]
        m_meta = self._models_meta(s)
        if m_meta is not None:
            opts.append({
                "id": "model",
                "name": "Model",
                "type": "select",
                "currentValue": m_meta["currentModelId"],
                "options": [{"value": m["modelId"], "name": m["name"]} for m in m_meta["availableModels"]],
            })
        return opts

    def _session_meta(self, s: _Session) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "modes": self._modes_meta(s),
            "configOptions": self._config_options(s),
        }
        m_meta = self._models_meta(s)
        if m_meta is not None:
            meta["models"] = m_meta
        return meta

    def _open_or_get(self, p: Dict[str, Any]) -> _Session:
        sid = p.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise RpcError(INVALID_PARAMS, "sessionId is required")
        s = self.sessions.get(sid)
        if s is None:
            cwd = self._cwd(p)
            try:
                agent = self.make_session(cwd, sid)
            except (SystemExit, FileNotFoundError, ValueError) as e:
                raise RpcError(NOT_FOUND, f"Session not found: {sid} ({e})")
            if str(agent.sessions.session_id) != sid:  # a prefix matched some other session
                try:
                    agent.shutdown("quit")
                except Exception:
                    pass
                raise RpcError(NOT_FOUND, f"Session not found: {sid}")
            s = self._adopt(agent)
        elif s.running:
            raise RpcError(INVALID_REQUEST, "session is busy")
        return s

    # -- methods
    def m_initialize(self, p: Dict[str, Any]) -> Dict[str, Any]:
        return {"protocolVersion": PROTOCOL_VERSION,
                "agentCapabilities": {"loadSession": True,
                                      "sessionCapabilities": {"list": {}, "resume": {}, "fork": {}},
                                      "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                                      "mcpCapabilities": {"http": True, "sse": True}},
                "agentInfo": {"name": "omni", "title": "Omni", "version": _version()},
                "authMethods": []}

    def m_authenticate(self, p: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def _adopt(self, agent: Any) -> _Session:
        sid = str(agent.sessions.session_id)
        if isinstance(getattr(agent, "ui", None), AcpUI):
            ui = agent.ui
        else:  # a session built with another headless UI: give it one that can ask the editor
            ui = agent.ui = AcpUI()
            gate = getattr(agent, "gate", None)
            if gate is not None and getattr(gate, "ask", None) is None:
                gate.ask = agent._ask_permission
        ui.bind(self, sid)
        s = _Session(self, sid, agent)
        with self.state_lock:
            self.sessions[sid] = s
        return s

    def _cwd(self, p: Dict[str, Any]) -> str:
        cwd = p.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            raise RpcError(INVALID_PARAMS, "cwd is required")
        if not os.path.isdir(cwd):
            raise RpcError(INVALID_PARAMS, f"cwd is not a directory: {cwd}")
        return cwd

    def m_new(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._adopt(self.make_session(self._cwd(p)))
        s.attach_mcp_servers(p.get("mcpServers"))
        for d in getattr(s.agent, "diagnostics", None) or []:
            _log(f"warning: {d}")
        if _is_full_agent(s.agent):
            s.emit_available_commands()
            return {"sessionId": s.id, **self._session_meta(s)}
        return {"sessionId": s.id}

    def m_load(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._open_or_get(p)
        s.attach_mcp_servers(p.get("mcpServers"))
        s.replay()
        return {}

    def m_resume(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._open_or_get(p)
        s.attach_mcp_servers(p.get("mcpServers"))
        if p.get("replay"):
            s.replay()
        if _is_full_agent(s.agent):
            s.emit_available_commands()
            return {"sessionId": s.id, **self._session_meta(s)}
        return {"sessionId": s.id}

    def m_fork(self, p: Dict[str, Any]) -> Dict[str, Any]:
        sid = p.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise RpcError(INVALID_PARAMS, "sessionId is required")
        src = self.sessions.get(sid)
        if src is None:
            src = self._open_or_get(p)
        elif src.running:
            raise RpcError(INVALID_REQUEST, "session is busy")

        cwd = p.get("cwd") or getattr(src.agent, "cwd", None)
        if not isinstance(cwd, str) or not os.path.isdir(cwd):
            raise RpcError(INVALID_PARAMS, f"cwd is not a directory: {cwd}")

        entry_id = p.get("entryId")
        branch = src.agent.sessions.get_branch(entry_id) if entry_id else src.agent.sessions.get_branch()
        copied_entries = [dict(e) for e in branch]

        forked_agent = self.make_session(cwd)
        if hasattr(forked_agent.sessions, "_append") and hasattr(forked_agent.sessions, "new_session"):
            parent_file = str(getattr(src.agent.sessions, "file", "") or "") or None
            forked_agent.sessions.new_session(parent_session=parent_file)
            for e in copied_entries:
                # Re-append preserving content into the brand new independent JSONL
                row = dict(e)
                row.pop("id", None)
                row.pop("parentId", None)
                forked_agent.sessions._append(row)
            rebuild = getattr(forked_agent.sessions, "build_context", None)
            if callable(rebuild) and hasattr(forked_agent, "messages"):
                ctx = rebuild()
                if isinstance(ctx, dict) and isinstance(ctx.get("messages"), list):
                    forked_agent.messages = ctx["messages"]
        forked_s = self._adopt(forked_agent)
        forked_s.mode = src.mode
        if getattr(src.agent, "model", None) is not None and hasattr(forked_agent, "set_model"):
            try:
                forked_agent.set_model(src.agent.model)
            except Exception:
                pass
        forked_s.attach_mcp_servers(p.get("mcpServers"))
        if _is_full_agent(forked_s.agent):
            forked_s.emit_available_commands()
            return {"sessionId": forked_s.id, "parentSessionId": src.id, **self._session_meta(forked_s)}
        return {"sessionId": forked_s.id, "parentSessionId": src.id}

    def m_list(self, p: Dict[str, Any]) -> Dict[str, Any]:
        from .session import SessionManager
        filter_cwd = p.get("cwd")
        if filter_cwd is not None and (not isinstance(filter_cwd, str) or not filter_cwd):
            raise RpcError(INVALID_PARAMS, "cwd must be a non-empty string when supplied")
        limit = int(p.get("limit") or 50)
        limit = max(1, min(limit, 200))
        cursor_raw = p.get("cursor")
        offset = 0
        if cursor_raw is not None:
            try:
                offset = max(0, int(cursor_raw))
            except (TypeError, ValueError):
                raise RpcError(INVALID_PARAMS, f"Invalid cursor: {cursor_raw}")

        by_id: Dict[str, Dict[str, Any]] = {}
        agent_dirs: List[Path] = []
        for sess in list(self.sessions.values()):
            ad = getattr(sess.agent, "agent_dir", None)
            if ad:
                agent_dirs.append(Path(ad))
            scwd = getattr(sess.agent, "cwd", "") or ""
            if filter_cwd and os.path.abspath(scwd) != os.path.abspath(filter_cwd):
                continue
            title = ""
            sn = getattr(getattr(sess.agent, "sessions", None), "session_name", None)
            if callable(sn):
                try:
                    title = sn() or ""
                except Exception:
                    title = ""
            by_id[sess.id] = {
                "sessionId": sess.id,
                "cwd": scwd,
                "title": title,
                "updatedAt": _iso_utc(),
                "_mtime": time.time(),
            }

        if p.get("agentDir"):
            agent_dirs.append(Path(str(p["agentDir"])))
        env_ad = os.environ.get("PI_CODING_AGENT_DIR")
        if env_ad:
            agent_dirs.append(Path(env_ad))
        if not agent_dirs:
            agent_dirs.append(Path.home() / ".pi" / "agent")

        seen_dirs = set()
        for ad in agent_dirs:
            key = str(ad.resolve()) if ad.exists() else str(ad)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            for info in SessionManager.list_all_sessions(ad):
                sid = str(info.get("id") or "")
                scwd = str(info.get("cwd") or "")
                if not sid:
                    continue
                if filter_cwd and os.path.abspath(scwd) != os.path.abspath(filter_cwd):
                    continue
                if sid not in by_id:
                    mtime = float(info.get("mtime") or time.time())
                    by_id[sid] = {
                        "sessionId": sid,
                        "cwd": scwd,
                        "title": str(info.get("name") or info.get("firstMessage") or ""),
                        "updatedAt": _iso_utc(mtime),
                        "_mtime": mtime,
                    }

        ordered = sorted(by_id.values(), key=lambda x: float(x.get("_mtime") or 0.0), reverse=True)
        page_raw = ordered[offset:offset + limit]
        sessions_out = [{k: v for k, v in item.items() if k != "_mtime"} for item in page_raw]
        res: Dict[str, Any] = {"sessions": sessions_out}
        if offset + limit < len(ordered):
            res["nextCursor"] = str(offset + limit)
        return res

    def m_set_model(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._session(p)
        model_id = p.get("modelId")
        if not isinstance(model_id, str) or not model_id.strip():
            raise RpcError(INVALID_PARAMS, "modelId is required")
        reg = getattr(s.agent, "registry", None)
        if reg is not None and hasattr(reg, "resolve"):
            m = reg.resolve(model_id.strip())
            if m is None:
                raise RpcError(INVALID_PARAMS, f"Unknown model: {model_id}")
        else:
            m = model_id.strip()
        setter = getattr(s.agent, "set_model", None)
        if not callable(setter):
            raise RpcError(METHOD_NOT_FOUND, "Session does not support changing model")
        setter(m)
        if _is_full_agent(s.agent):
            s.emit_session_info_update()
        cur = getattr(s.agent, "model", None)
        cur_id = f"{cur['provider']}/{cur['id']}" if isinstance(cur, dict) and cur.get("provider") else str(model_id)
        return {"modelId": cur_id, **({"configOptions": self._config_options(s)} if _is_full_agent(s.agent) else {})}

    def m_set_mode(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._session(p)
        mode_id = p.get("modeId")
        if not isinstance(mode_id, str) or mode_id not in DEFAULT_MODES:
            raise RpcError(INVALID_PARAMS, f"Unknown modeId '{mode_id}'. Allowed: {', '.join(DEFAULT_MODES)}")
        s.mode = mode_id
        s.update({"sessionUpdate": "current_mode_update", "currentModeId": mode_id})
        return {"modeId": mode_id, **({"configOptions": self._config_options(s)} if _is_full_agent(s.agent) else {})}

    def m_set_config_option(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._session(p)
        cid = str(p.get("configId") or "")
        val = p.get("value")
        if not cid:
            raise RpcError(INVALID_PARAMS, "configId is required")
        if cid == "mode":
            return self.m_set_mode({"sessionId": s.id, "modeId": val})
        if cid == "model":
            return self.m_set_model({"sessionId": s.id, "modelId": val})
        if cid in ("thinking", "thinking_level", "reasoning_effort"):
            setter = getattr(s.agent, "set_thinking_level", None)
            if callable(setter):
                setter(str(val or "off"))
            else:
                setattr(s.agent, "thinking_level", str(val or "off"))
            return {"configOptions": self._config_options(s)}
        raise RpcError(INVALID_PARAMS, f"Unknown configId: {cid}")

    def _session(self, p: Dict[str, Any]) -> _Session:
        s = self.sessions.get(str(p.get("sessionId")))
        if s is None:
            raise RpcError(NOT_FOUND, f"Unknown session: {p.get('sessionId')}")
        return s

    def m_prompt(self, p: Dict[str, Any]) -> Dict[str, Any]:
        s = self._session(p)
        text, images = prompt_from_blocks(p.get("prompt"), s.agent.cwd)
        if not text.strip() and not images:
            raise RpcError(INVALID_PARAMS, "prompt is empty")
        with s.lock:
            if s.running:
                raise RpcError(INVALID_REQUEST, "a prompt is already running in this session")
            s.running, s.cancelled, s.last_stop, s.error, s.refused = True, False, None, None, False
        try:
            s.agent.prompt(text, images or None, "acp")
            s.agent.wait_for_idle(5)
        finally:
            s.close_open_tool_calls()
            s.running = False
        if s.cancelled or s.last_stop == "aborted":
            return {"stopReason": "cancelled"}
        if s.error:
            raise RpcError(INTERNAL_ERROR, s.error)
        if s.refused or s.last_stop == "refusal":
            return {"stopReason": "refusal"}
        if _is_full_agent(s.agent):
            s.emit_usage_update()
            s.emit_session_info_update()
        return {"stopReason": "max_tokens" if s.last_stop == "length" else "end_turn"}

    def m_cancel(self, p: Dict[str, Any]) -> None:
        s = self.sessions.get(str(p.get("sessionId")))
        if s is None:
            return None
        if s.running:
            s.cancelled = True
        s.agent.abort()
        with self.state_lock:
            waiting = [w for w in self.pending.values() if w["session"] == s.id]
        for w in waiting:  # a question nobody will answer any more
            w["event"].set()
        return None


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def serve(make_session: Callable[..., Any], stdin: Any = None, stdout: Any = None,
          permission_timeout: Optional[float] = None) -> int:
    """Serve ACP until stdin closes. `make_session(cwd, session_path=None)` returns a started headless
    `AgentSession`; `session_path` is a stored session's id (or file) for `session/load`.

    With the process' own streams (`stdout=None`), `sys.stdout` is pointed at stderr for the duration, so a stray
    `print` from a tool or plugin cannot corrupt the protocol stream."""
    own = stdout is None
    saved = sys.stdout
    if stdin is None:
        stdin = getattr(sys.stdin, "buffer", sys.stdin)
    if own:
        stdout = getattr(sys.stdout, "buffer", sys.stdout)
        sys.stdout = sys.stderr
    try:
        return AcpServer(make_session, stdin, stdout, permission_timeout).run()
    finally:
        if own:
            sys.stdout = saved


# ------------------------------------------------------------------------------------------ command line
def zed_config(profile: Optional[str] = None, model: Optional[str] = None) -> str:
    """The snippet for Zed's settings.json: Omni as a custom agent server."""
    main = Path(__file__).resolve().parents[2] / "omni_main.py"
    args = [str(main), "acp"]
    if profile:
        args += ["--profile", profile]
    if model:
        args += ["--model", model]
    return json.dumps({"agent_servers": {"Omni": {"type": "custom", "command": sys.executable, "args": args, "env": {}}}},
                      indent=2)


def _call_factory(make_session: Callable[..., Any], cwd: str, session_path: Optional[str], extra: Dict[str, Any]) -> Any:
    """Call the launcher's factory with the keywords it accepts (profile, model, ui)."""
    try:
        params = inspect.signature(make_session).parameters
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            extra = {k: v for k, v in extra.items() if k in params}
    except (TypeError, ValueError):
        extra = {}
    return make_session(cwd, session_path, **extra)


def cli(argv: List[str], make_session: Callable[..., Any]) -> int:
    """`omni acp [--profile NAME] [--model PATTERN] [--print-config]`.

    `make_session(cwd, session_path=None, profile=None, model=None, ui=None)` builds and starts the session."""
    ap = argparse.ArgumentParser(prog="omni acp", description="Serve the Agent Client Protocol on stdin/stdout.")
    ap.add_argument("--profile", help="profile for every session of this server")
    ap.add_argument("--model", help="model pattern (provider/id)")
    ap.add_argument("--print-config", action="store_true", help="print the agent_servers snippet for Zed's settings.json")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if a.print_config:
        print(zed_config(a.profile, a.model))
        return 0

    def factory(cwd: str, session_path: Optional[str] = None) -> Any:
        return _call_factory(make_session, cwd, session_path, {"profile": a.profile, "model": a.model, "ui": AcpUI()})

    return serve(factory)
