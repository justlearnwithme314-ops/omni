"""`omni mcp serve`: Omni as a Model Context Protocol server, so other agents and editors can use it as a tool.

Hermes has `mcp serve` and OpenClaw ships an MCP server; this is the same idea. Claude Desktop, Cursor, another
harness - anything that speaks MCP over stdio - starts Omni as a child process and gets:

    omni_agent(prompt, new_session?)   run a full agent turn (its own tools, profile and model) and return the answer.
                                       The conversation continues from call to call; `new_session: true` starts over.
    omni_status()                      model, profile, cwd, enabled capabilities and context usage, as JSON.

With `--expose agent,tools` the session's own active tools are offered as well, each under its name with an `omni_`
prefix (`omni_read`, `omni_bash`, `omni_edit`, `omni_write`, and whatever the profile's capabilities add) and with
its real JSON schema. They run through the same gates as inside a conversation: plan mode keeps the session
read-only and the permission gate still refuses what it would refuse. A refused or failed call comes back as a
tool result with `isError: true`, never as a protocol error.

    omni mcp serve [--expose agent,tools] [--profile NAME] [--model PATTERN] [--cwd DIR]
    omni mcp serve --print-config      the snippet to paste into the client's MCP configuration

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout, UTF-8, one message per line. Nothing else is ever
written to stdout; diagnostics and anything a tool or the session prints go to stderr. Tool calls run one at a time
on a worker (a second call waits for the first), while `ping`, `tools/list` and `omni_status` answer immediately.
`notifications/cancelled` aborts the running turn; a cancelled request gets no response, as the protocol asks.
There is no terminal, so dialogs resolve to "cancel": a tool that needs to ask the user gets no answer.
"""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

from .mcp import PROTOCOL_VERSION
from .tools.base import ToolContext, ToolError

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "omni"
EXPOSE = ("agent", "tools", "resources", "prompts", "logging")
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
PREFIX = "omni_"
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
RESOURCE_NOT_FOUND = -32002

AGENT_TOOL = {
    "name": "omni_agent",
    "description": ("Give a task or question to the Omni coding agent. It works in its own project folder with its own "
                    "tools (reading and editing files, running commands, and more, depending on its profile), runs until "
                    "it is done and returns its final answer. Calls continue the same conversation; pass new_session: "
                    "true to start a fresh one."),
    "inputSchema": {"type": "object", "properties": {
        "prompt": {"type": "string", "description": "The task or question, with all the context the agent needs."},
        "new_session": {"type": "boolean", "description": "Start a fresh conversation before this prompt (default false)."}},
        "required": ["prompt"]},
}
STATUS_TOOL = {
    "name": "omni_status",
    "description": "Omni's current model, profile, working directory, enabled capabilities and context usage, as JSON.",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}


def _log(text: str) -> None:
    try:
        sys.stderr.write(f"[omni mcp] {text}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _version() -> str:
    try:
        from . import PI_COMPAT_VERSION
        return str(PI_COMPAT_VERSION)
    except Exception:
        return "0"


def default_session_factory(opts: Any) -> Any:
    """A started headless session, as print and rpc modes create it."""
    from .agent import AgentSession
    from .modes import HeadlessUI
    s = AgentSession(opts, ui=HeadlessUI())
    s.start()
    for d in s.diagnostics:
        _log(f"warning: {d}")
    return s


def mcp_content(blocks: Any) -> List[Dict[str, Any]]:
    """Omni tool-result content -> MCP content. Text passes through; images need base64 data and a MIME type."""
    out: List[Dict[str, Any]] = []
    if isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    for b in blocks or []:
        if not isinstance(b, dict):
            out.append({"type": "text", "text": str(b)})
            continue
        t = b.get("type")
        if t == "text":
            out.append({"type": "text", "text": str(b.get("text", ""))})
        elif t == "image":
            src = b.get("source") if isinstance(b.get("source"), dict) else {}
            data = b.get("data") or src.get("data")
            mime = b.get("mimeType") or b.get("mime_type") or src.get("media_type") or src.get("mimeType")
            if isinstance(data, str) and data and isinstance(mime, str) and mime:
                out.append({"type": "image", "data": data, "mimeType": mime})
            else:
                out.append({"type": "text", "text": "[image omitted: no inline data to pass on]"})
        else:
            out.append({"type": "text", "text": f"[{t or 'unknown'} content omitted]"})
    return out or [{"type": "text", "text": ""}]


def _result(text: str, is_error: bool = False) -> Dict[str, Any]:
    r: Dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        r["isError"] = True
    return r


class _Call:
    def __init__(self, rid: Any, name: str, args: Dict[str, Any], progress_token: Any = None):
        self.id, self.name, self.args = rid, name, args
        self.progress_token = progress_token
        self.cancelled = threading.Event()
        self.signal: Any = None  # AbortSignal of a direct tool call


def _expand_expose(expose: Sequence[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for item in expose:
        val = str(item).strip().lower()
        if val == "all":
            for e in EXPOSE:
                if e not in out:
                    out.append(e)
        elif val and val not in out:
            out.append(val)
    return tuple(out) or ("agent",)


class McpServer:
    """One stdio or HTTP MCP server instance. Tool calls execute serially on a worker thread."""

    def __init__(self, opts: Any, stdin: Any, stdout: Any, expose: Sequence[str] = ("agent",),
                 session_factory: Optional[Callable[[Any], Any]] = None,
                 on_message: Optional[Callable[[Dict[str, Any]], None]] = None):
        self.opts = opts
        self.expose = _expand_expose(expose)
        self.factory = session_factory or default_session_factory
        self._in = getattr(stdin, "buffer", stdin) if stdin is not None else None
        self._out = getattr(stdout, "buffer", stdout) if stdout is not None else None
        self._on_message = on_message
        self._write_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.session: Any = None
        self._queue: "queue.Queue[Optional[_Call]]" = queue.Queue()
        self._calls: Dict[Any, _Call] = {}      # queued or running, by JSON-RPC id
        self._running: Optional[_Call] = None
        self._worker: Optional[threading.Thread] = None
        self._dead = False                       # stdout is gone: stop working for nobody
        self.initialized = False
        self.log_level: str = "info"
        self._custom_resources: Dict[str, Dict[str, Any]] = {}
        self._custom_prompts: Dict[str, Dict[str, Any]] = {}

    # ---------------------------------------------------------------------------------- registrations
    def register_resource(self, uri: str, name: str, content: Any,
                          description: str = "", mime_type: str = "text/plain") -> None:
        self._custom_resources[uri] = {
            "uri": uri, "name": name, "description": description, "mimeType": mime_type, "content": content
        }

    def register_prompt(self, name: str, description: str = "",
                        arguments: Optional[List[Dict[str, Any]]] = None,
                        handler: Optional[Callable[[Dict[str, Any]], str]] = None,
                        template: str = "") -> None:
        self._custom_prompts[name] = {
            "name": name,
            "description": description,
            "arguments": list(arguments or []),
            "handler": handler,
            "template": template,
        }

    # ---------------------------------------------------------------------------------- transport
    def _send(self, msg: Dict[str, Any]) -> None:
        if self._on_message is not None:
            try:
                self._on_message(msg)
            except Exception as e:
                _log(f"on_message failed ({type(e).__name__}: {e})")
            return
        line = json.dumps(msg, ensure_ascii=True, default=str) + "\n"  # ASCII: safe whatever the pipe's encoding
        with self._write_lock:
            if self._dead or self._out is None:
                return
            try:
                try:
                    self._out.write(line.encode("ascii"))
                except TypeError:  # a text stream
                    self._out.write(line)
                self._out.flush()
            except Exception as e:
                self._dead = True
                _log(f"cannot write to the client ({type(e).__name__}: {e}); stopping")
        if self._dead:
            self._abort_running()

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def emit_progress(self, token: Any, progress: float, total: Optional[float] = None, message: Optional[str] = None) -> None:
        if token is None:
            return
        p: Dict[str, Any] = {"progressToken": token, "progress": progress}
        if total is not None:
            p["total"] = total
        if message:
            p["message"] = str(message)
        self._notify("notifications/progress", p)

    def send_log(self, level: str, data: Any, logger: str = "omni") -> None:
        if "logging" not in self.expose:
            return
        if level not in LOG_LEVELS:
            return
        if LOG_LEVELS.index(level) < LOG_LEVELS.index(self.log_level):
            return
        self._notify("notifications/message", {"level": level, "logger": logger, "data": data})

    def _reply(self, rid: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": rid, "result": result})

    def _error(self, rid: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    def run(self) -> int:
        try:
            while not self._dead:
                try:
                    raw = self._in.readline()
                except (OSError, ValueError):
                    break
                if not raw:
                    break
                if isinstance(raw, bytes):
                    try:
                        line = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        self._error(None, PARSE_ERROR, "Parse error: the line is not valid UTF-8")
                        continue
                else:
                    line = raw
                line = line.lstrip("\ufeff").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError as e:
                    self._error(None, PARSE_ERROR, f"Parse error: {e}")
                    continue
                if isinstance(msg, list):  # JSON-RPC batch (allowed by protocol 2025-03-26)
                    if not msg:
                        self._error(None, INVALID_REQUEST, "Invalid request: empty batch")
                    for m in msg:
                        self._dispatch(m)
                else:
                    self._dispatch(msg)
        finally:
            self._close()
        return 0

    def _close(self) -> None:
        """EOF: calls already accepted finish (unless the client is gone), then the session shuts down."""
        if self._dead:
            self._abort_running()
        self._queue.put(None)
        w = self._worker
        if w is not None:
            w.join()
        s, self.session = self.session, None
        if s is not None:
            try:
                s.shutdown("quit")
            except Exception as e:
                _log(f"shutdown: {type(e).__name__}: {e}")

    # ---------------------------------------------------------------------------------- dispatch
    def _dispatch(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            self._error(None, INVALID_REQUEST, "Invalid request: expected a JSON object")
            return
        method = msg.get("method")
        has_id = "id" in msg and msg["id"] is not None
        rid = msg.get("id")
        if method is None:
            if has_id and ("result" in msg or "error" in msg):
                return  # a response to something we never asked: ignore
            self._error(rid, INVALID_REQUEST, "Invalid request: no method")
            return
        if not isinstance(method, str):
            self._error(rid, INVALID_REQUEST, "Invalid request: method must be a string")
            return
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                self._error(rid, INVALID_PARAMS, "Invalid params: expected an object")
            return
        if not has_id:  # notification: never answered
            if method == "notifications/initialized":
                self.initialized = True
            elif method == "notifications/cancelled":
                self._cancel(params.get("requestId"))
            return
        try:
            if method == "initialize":
                self._reply(rid, self._initialize(params))
            elif method == "ping":
                self._reply(rid, {})
            elif method == "tools/list":
                self._reply(rid, {"tools": self.list_tools()})
            elif method == "tools/call":
                self._tools_call(rid, params)
            elif method == "resources/list" and "resources" in self.expose:
                self._reply(rid, self.list_resources(params))
            elif method == "resources/templates/list" and "resources" in self.expose:
                self._reply(rid, {"resourceTemplates": self.list_resource_templates()})
            elif method == "resources/read" and "resources" in self.expose:
                res = self.read_resource(params)
                if isinstance(res, tuple):
                    self._error(rid, res[0], res[1])
                else:
                    self._reply(rid, res)
            elif method == "prompts/list" and "prompts" in self.expose:
                self._reply(rid, self.list_prompts(params))
            elif method == "prompts/get" and "prompts" in self.expose:
                res = self.get_prompt(params)
                if isinstance(res, tuple):
                    self._error(rid, res[0], res[1])
                else:
                    self._reply(rid, res)
            elif method == "logging/setLevel" and "logging" in self.expose:
                res = self.set_log_level(params)
                if isinstance(res, tuple):
                    self._error(rid, res[0], res[1])
                else:
                    self._reply(rid, res)
            else:
                self._error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")
        except Exception as e:
            _log(f"{method}: {type(e).__name__}: {e}")
            self._error(rid, INTERNAL_ERROR, f"{type(e).__name__}: {e}")

    def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        asked = params.get("protocolVersion")
        version = asked if asked in SUPPORTED_VERSIONS else PROTOCOL_VERSION
        caps: Dict[str, Any] = {"tools": {}}
        if "resources" in self.expose:
            caps["resources"] = {}
        if "prompts" in self.expose:
            caps["prompts"] = {}
        if "logging" in self.expose:
            caps["logging"] = {}
        extra = " Its own tools are also available directly, prefixed omni_." if "tools" in self.expose else ""
        return {"protocolVersion": version, "capabilities": caps,
                "serverInfo": {"name": SERVER_NAME, "title": "Omni", "version": _version()},
                "instructions": "Omni is a coding agent. omni_agent runs a task in its project folder and returns the "
                                "answer; the conversation continues between calls." + extra}

    # ---------------------------------------------------------------------------------- resources & prompts
    def list_resources(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        s = self.get_session()
        items: List[Dict[str, Any]] = []
        for uri, meta in sorted(self._custom_resources.items()):
            items.append({
                "uri": uri,
                "name": meta["name"],
                "description": meta["description"],
                "mimeType": meta["mimeType"],
            })
        items.append({
            "uri": "omni://session/status",
            "name": "session-status",
            "description": "Current Omni session status as JSON",
            "mimeType": "application/json",
        })
        for sk in getattr(s, "skills", None) or []:
            items.append({
                "uri": f"omni://skill/{sk.name}",
                "name": sk.name,
                "description": str(getattr(sk, "description", "") or sk.name),
                "mimeType": "text/markdown",
            })
        agent_dir = getattr(s, "agent_dir", None)
        if agent_dir:
            mem_dir = Path(agent_dir) / "memories"
            if mem_dir.is_dir():
                for mf in sorted(mem_dir.glob("*.md")):
                    items.append({
                        "uri": f"omni://memory/{mf.name}",
                        "name": mf.name,
                        "description": f"Memory file {mf.name}",
                        "mimeType": "text/markdown",
                    })
        cwd = getattr(s, "cwd", None)
        if cwd:
            for doc in ("AGENTS.md", "README.md"):
                dp = Path(cwd) / doc
                if dp.is_file():
                    items.append({
                        "uri": dp.as_uri(),
                        "name": doc,
                        "description": f"Project {doc}",
                        "mimeType": "text/markdown",
                    })
        return {"resources": items}

    def list_resource_templates(self) -> List[Dict[str, Any]]:
        return [
            {"uriTemplate": "omni://skill/{name}", "name": "skill", "description": "Skill instructions markdown", "mimeType": "text/markdown"},
            {"uriTemplate": "omni://memory/{name}", "name": "memory", "description": "Agent core memory file", "mimeType": "text/markdown"},
        ]

    def read_resource(self, params: Dict[str, Any]) -> Any:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return (INVALID_PARAMS, "Invalid params: `uri` is required")
        uri = uri.strip()
        if uri in self._custom_resources:
            meta = self._custom_resources[uri]
            raw = meta["content"]() if callable(meta["content"]) else meta["content"]
            return {"contents": [{"uri": uri, "mimeType": meta["mimeType"], "text": str(raw)}]}

        s = self.get_session()
        if uri == "omni://session/status":
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(self.status(), indent=2, default=str)}]}

        if uri.startswith("omni://skill/"):
            sname = uri[len("omni://skill/"):].strip("/")
            sk = next((k for k in (getattr(s, "skills", None) or []) if k.name == sname), None)
            if sk is None:
                return (RESOURCE_NOT_FOUND, f"Resource not found: {uri}")
            try:
                text = Path(sk.file_path).read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                return (RESOURCE_NOT_FOUND, f"Cannot read skill resource {uri}: {e}")
            return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]}

        if uri.startswith("omni://memory/"):
            fname = os.path.basename(uri[len("omni://memory/"):].strip("/"))
            agent_dir = getattr(s, "agent_dir", None)
            if not agent_dir or not fname:
                return (RESOURCE_NOT_FOUND, f"Resource not found: {uri}")
            mf = (Path(agent_dir) / "memories" / fname).resolve()
            mem_root = (Path(agent_dir) / "memories").resolve()
            if not str(mf).startswith(str(mem_root)) or not mf.is_file():
                return (RESOURCE_NOT_FOUND, f"Resource not found: {uri}")
            return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": mf.read_text(encoding="utf-8", errors="replace")}]}

        parsed = urlparse(uri)
        if parsed.scheme == "file":
            path = unquote(parsed.path)
            if len(path) >= 3 and path[0] == "/" and path[2] == ":":
                path = path[1:]
            p = Path(path).resolve()
            allowed_roots = [Path(r).resolve() for r in (getattr(s, "cwd", None), getattr(s, "agent_dir", None)) if r]
            if not any(str(p).startswith(str(r)) for r in allowed_roots) or not p.is_file():
                return (RESOURCE_NOT_FOUND, f"Resource not found: {uri}")
            return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": p.read_text(encoding="utf-8", errors="replace")}]}

        return (RESOURCE_NOT_FOUND, f"Resource not found: {uri}")

    def list_prompts(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        s = self.get_session()
        prompts: List[Dict[str, Any]] = []
        seen = set()
        for name, meta in sorted(self._custom_prompts.items()):
            seen.add(name)
            prompts.append({
                "name": name,
                "description": meta["description"],
                "arguments": meta["arguments"],
            })
        for tpl in getattr(s, "templates", None) or []:
            if tpl.name in seen:
                continue
            seen.add(tpl.name)
            prompts.append({
                "name": tpl.name,
                "description": str(getattr(tpl, "description", "") or tpl.name),
                "arguments": [{"name": "arguments", "description": "Arguments passed to template", "required": False}],
            })
        for sk in getattr(s, "skills", None) or []:
            pname = f"skill:{sk.name}"
            if pname in seen:
                continue
            seen.add(pname)
            prompts.append({
                "name": pname,
                "description": str(getattr(sk, "description", "") or sk.name),
                "arguments": [{"name": "arguments", "description": "Task arguments for skill", "required": False}],
            })
        return {"prompts": prompts}

    def get_prompt(self, params: Dict[str, Any]) -> Any:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return (INVALID_PARAMS, "Invalid params: `name` is required")
        name = name.strip()
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return (INVALID_PARAMS, "Invalid params: `arguments` must be an object")

        if name in self._custom_prompts:
            meta = self._custom_prompts[name]
            if callable(meta.get("handler")):
                text = str(meta["handler"](args))
            else:
                text = str(meta.get("template") or "")
                for k, v in args.items():
                    text = text.replace(f"{{{{{k}}}}}", str(v))
            return {
                "description": meta.get("description") or name,
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            }

        s = self.get_session()
        arg_str = str(args.get("arguments") or " ".join(f"{k}={v}" for k, v in args.items()))
        from .resources import expand_skill_command, expand_template
        tpl = next((t for t in (getattr(s, "templates", None) or []) if t.name == name), None)
        if tpl is not None:
            text = expand_template(tpl, arg_str)
            return {
                "description": str(getattr(tpl, "description", "") or tpl.name),
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            }
        if name.startswith("skill:"):
            sname = name[len("skill:"):]
            sk = next((k for k in (getattr(s, "skills", None) or []) if k.name == sname), None)
            if sk is not None:
                raw_cmd = f"/skill:{sk.name} {arg_str}".strip()
                text = expand_skill_command(raw_cmd, [sk])
                return {
                    "description": str(getattr(sk, "description", "") or sk.name),
                    "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                }
        return (INVALID_PARAMS, f"Unknown prompt: {name}")

    def set_log_level(self, params: Dict[str, Any]) -> Any:
        level = params.get("level")
        if not isinstance(level, str) or level.lower() not in LOG_LEVELS:
            return (INVALID_PARAMS, f"Invalid params: `level` must be one of {', '.join(LOG_LEVELS)}")
        self.log_level = level.lower()
        return {}

    # ---------------------------------------------------------------------------------- session
    def get_session(self) -> Any:
        with self._session_lock:
            if self.session is None:
                self.session = self.factory(self.opts)
            return self.session

    def _session_tools(self) -> Dict[str, Any]:
        """exposed name -> ToolDef, for the session's active tools."""
        s = self.get_session()
        out: Dict[str, Any] = {}
        for t in s.active_tools():
            name = PREFIX + re.sub(r"[^A-Za-z0-9_-]", "_", t.name)
            if name not in (AGENT_TOOL["name"], STATUS_TOOL["name"]) and name not in out:
                out[name] = t
        return out

    def list_tools(self) -> List[Dict[str, Any]]:
        tools: List[Dict[str, Any]] = []
        if "agent" in self.expose:
            tools += [AGENT_TOOL, STATUS_TOOL]
        if "tools" in self.expose:
            for name, t in self._session_tools().items():
                schema = dict(t.parameters) if isinstance(t.parameters, dict) else {}
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                d: Dict[str, Any] = {"name": name, "description": t.description or t.label or t.name, "inputSchema": schema}
                if t.read_only:
                    d["annotations"] = {"readOnlyHint": True}
                tools.append(d)
        return tools

    def status(self) -> Dict[str, Any]:
        s = self.get_session()
        m = s.model or {}
        try:
            usage = s.context_usage()
        except Exception:
            usage = None
        return {"model": f"{m.get('provider')}/{m.get('id')}" if m else None, "profile": (s.profile or {}).get("name"),
                "cwd": s.cwd, "capabilities": list(s.caps.enabled), "tools": list(s.active_tool_names),
                "contextUsage": usage, "busy": bool(s.is_streaming), "sessionId": s.sessions.session_id,
                "expose": list(self.expose)}

    # ---------------------------------------------------------------------------------- tools/call
    def _tools_call(self, rid: Any, params: Dict[str, Any]) -> None:
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(name, str) or not name:
            self._error(rid, INVALID_PARAMS, "Invalid params: `name` (string) is required")
            return
        if not isinstance(args, dict):
            self._error(rid, INVALID_PARAMS, "Invalid params: `arguments` must be an object")
            return
        fixed = name in (AGENT_TOOL["name"], STATUS_TOOL["name"]) and "agent" in self.expose
        if not fixed and not ("tools" in self.expose and name.startswith(PREFIX)):
            self._error(rid, INVALID_PARAMS, f"Unknown tool: {name}")
            return
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        if name == STATUS_TOOL["name"] and fixed and self.session is not None:
            if progress_token is not None:
                self.emit_progress(progress_token, 1, 1, "omni_status")
            self._reply(rid, _result(json.dumps(self.status(), indent=1, default=str)))  # answers during a running turn
            return
        call = _Call(rid, name, args, progress_token=progress_token)
        with self._state_lock:
            self._calls[rid] = call
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="omni-mcp-worker", daemon=True)
                self._worker.start()
        self._queue.put(call)

    def _work(self) -> None:
        while True:
            call = self._queue.get()
            if call is None:
                return
            with self._state_lock:
                self._running = call
            answer: Tuple[str, Any] = ("result", _result("", True))
            try:
                if not call.cancelled.is_set() and not self._dead:
                    if call.progress_token is not None:
                        self.emit_progress(call.progress_token, 0, 100, f"Starting {call.name}")
                    answer = self._execute(call)
                    if call.progress_token is not None and not call.cancelled.is_set():
                        self.emit_progress(call.progress_token, 100, 100, f"Finished {call.name}")
            except Exception as e:  # never let one call take the worker down
                _log(f"{call.name}: {type(e).__name__}: {e}")
                answer = ("result", _result(f"{type(e).__name__}: {e}", True))
            finally:
                with self._state_lock:
                    self._running = None
                    self._calls.pop(call.id, None)
            if call.cancelled.is_set():
                continue  # a cancelled request is not answered
            if answer[0] == "error":
                self._error(call.id, answer[1][0], answer[1][1])
            else:
                self._reply(call.id, answer[1])

    def _execute(self, call: _Call) -> Tuple[str, Any]:
        try:
            s = self.get_session()
        except Exception as e:
            return "result", _result(f"Omni could not start a session: {type(e).__name__}: {e}", True)
        if call.name == STATUS_TOOL["name"] and "agent" in self.expose:
            return "result", _result(json.dumps(self.status(), indent=1, default=str))
        if call.name == AGENT_TOOL["name"] and "agent" in self.expose:
            return "result", self._run_agent(s, call)
        tool = self._session_tools().get(call.name)
        if tool is None:
            return "error", (INVALID_PARAMS, f"Unknown tool: {call.name}")
        return "result", self._run_tool(s, tool, call)

    def _run_agent(self, s: Any, call: _Call) -> Dict[str, Any]:
        prompt = call.args.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return _result("omni_agent: `prompt` (a non-empty string) is required", True)
        if call.args.get("new_session"):
            if s.sessions.entries and not s.new_session():
                return _result("omni_agent: starting a new session was cancelled by an extension", True)
        before = {e.get("id") for e in s.sessions.get_branch()}
        errors: List[str] = []
        outcome: List[str] = []
        step = [10]

        def on_event(ev: Dict[str, Any]) -> None:
            t = ev.get("type")
            if t == "error":
                errors.append(str(ev.get("message")))
            elif t == "agent_end":
                outcome.append(str(ev.get("outcome")))
            elif t == "notice" and ev.get("level") in ("warning", "error"):
                errors.append(str(ev.get("message")))
            if call.progress_token is not None and t in ("tool_execution_start", "tool_execution_end", "message_end"):
                step[0] = min(90, step[0] + 15)
                self.emit_progress(call.progress_token, step[0], 100, str(ev.get("toolName") or t))
            if call.cancelled.is_set():  # cancelled before the turn had a signal to abort
                s.abort()

        unsubscribe = s.subscribe(on_event)
        try:
            s.prompt(prompt, source="mcp")
        finally:
            unsubscribe()
        last = None
        text = ""
        for e in reversed(s.sessions.get_branch()):
            if e.get("id") in before:
                break
            if e.get("type") == "message" and e["message"].get("role") == "assistant":
                m = e["message"]
                last = last or m
                t = "".join(b.get("text", "") for b in m.get("content") or [] if b.get("type") == "text")
                if t.strip():
                    text = t
                    break
        if last is not None and last.get("stopReason") == "error":
            return _result(f"Omni's model request failed: {last.get('errorMessage')}", True)
        if (last is not None and last.get("stopReason") == "aborted") or outcome[-1:] == ["aborted"]:
            return _result((text + "\n\n" if text else "") + "[The turn was aborted before it finished.]", True)
        if text:
            return _result(text)
        if errors:
            return _result("\n".join(errors), True)
        return _result("(Omni finished without a text answer.)")

    def _run_tool(self, s: Any, tool: Any, call: _Call) -> Dict[str, Any]:
        """A direct tool call: the same checks a conversation applies (arguments, capability gate, permission gate)."""
        from .ai.stream import AbortSignal
        args: Any = call.args
        try:
            if tool.prepare_arguments:
                args = tool.prepare_arguments(args)
            missing = [k for k in (tool.parameters.get("required") or []) if k not in (args or {})]
            if missing:
                return _result("Validation failed for tool \"%s\":\n%s" % (tool.name, "\n".join(f"- {k}: missing" for k in missing)), True)
            why = s.caps.gate(tool.name, args)
            if not why and getattr(s, "gate", None) is not None:
                ok, reason = s.gate.check(tool.name, args)
                why = None if ok else (reason or f"{tool.name} was refused by the permission gate")
            if why:
                return _result(str(why), True)
            call.signal = AbortSignal()
            if call.cancelled.is_set():
                call.signal.abort()
            ctx = ToolContext(cwd=s.cwd, signal=call.signal, model=s.model, session=s)

            def on_update(upd: Any) -> None:
                if call.progress_token is None:
                    return
                txt = ""
                if isinstance(upd, dict):
                    txt = "".join(b.get("text", "") for b in upd.get("content") or [] if isinstance(b, dict))
                elif isinstance(upd, str):
                    txt = upd
                self.emit_progress(call.progress_token, 50, 100, txt[:200] or tool.name)

            result = tool.execute(f"mcp_{call.id}", args, call.signal, on_update if call.progress_token is not None else None, ctx)
            if not isinstance(result, dict):
                result = {"content": [{"type": "text", "text": "" if result is None else str(result)}]}
            try:
                result = s.caps.after_tool(tool.name, args, result) or result
            except Exception as e:
                _log(f"after_tool {tool.name}: {type(e).__name__}: {e}")
        except ToolError as e:
            return _result(str(e), True)
        except Exception as e:
            return _result(f"{type(e).__name__}: {e}", True)
        out: Dict[str, Any] = {"content": mcp_content(result.get("content"))}
        if result.get("isError"):
            out["isError"] = True
        return out

    # ---------------------------------------------------------------------------------- cancellation
    def _cancel(self, rid: Any) -> None:
        with self._state_lock:
            call = self._calls.get(rid)
            running = call is not None and call is self._running
        if call is None:
            return
        call.cancelled.set()
        if running:
            self._abort(call)

    def _abort_running(self) -> None:
        with self._state_lock:
            call = self._running
            for c in self._calls.values():
                c.cancelled.set()
        if call is not None:
            self._abort(call)

    def _abort(self, call: _Call) -> None:
        try:
            if call.signal is not None:
                call.signal.abort()
            elif self.session is not None:
                self.session.abort()
        except Exception as e:
            _log(f"abort: {type(e).__name__}: {e}")


def _drain_http_body(handler: BaseHTTPRequestHandler, limit: int = 4 * 1024 * 1024) -> Tuple[bytes, bool]:
    """Read and drain full POST/request body before any early 4xx/5xx write (prevents Windows RST)."""
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        buf = bytearray()
        too_large = False
        while True:
            size_line = handler.rfile.readline(4096)
            if not size_line:
                break
            try:
                size = int(size_line.strip().split(b";", 1)[0], 16)
            except ValueError:
                break
            if size == 0:
                # consume trailing headers up to empty line
                while True:
                    trl = handler.rfile.readline(4096)
                    if not trl or trl in (b"\r\n", b"\n"):
                        break
                break
            rem = size
            while rem > 0:
                piece = handler.rfile.read(min(65536, rem))
                if not piece:
                    break
                rem -= len(piece)
                if len(buf) < limit:
                    buf.extend(piece[:max(0, limit - len(buf))])
                else:
                    too_large = True
            handler.rfile.readline(4096)  # consume CRLF after chunk
        return bytes(buf), too_large

    raw_len = handler.headers.get("Content-Length")
    if not raw_len:
        return b"", False
    try:
        total = max(0, int(raw_len))
    except ValueError:
        return b"", False
    too_large = total > limit
    buf = bytearray()
    rem = total
    while rem > 0:
        piece = handler.rfile.read(min(65536, rem))
        if not piece:
            break
        rem -= len(piece)
        if len(buf) < limit:
            buf.extend(piece[:max(0, limit - len(buf))])
    return bytes(buf), too_large


class StreamableHttpMcpServer:
    """MCP Streamable HTTP transport wrapping `McpServer` over stdlib `ThreadingHTTPServer`."""

    def __init__(
        self,
        opts: Any,
        host: str = "127.0.0.1",
        port: int = 8080,
        expose: Sequence[str] = EXPOSE,
        session_factory: Optional[Callable[[Any], Any]] = None,
        endpoint: str = "/mcp",
    ):
        self.host = host
        self.port = int(port)
        self.endpoint = endpoint if endpoint.startswith("/") else "/" + endpoint
        self.session_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._waiters: Dict[Any, Tuple[threading.Event, List[Dict[str, Any]]]] = {}
        self._active_token_waiter: Optional[Tuple[Any, List[Dict[str, Any]]]] = None
        self.mcp = McpServer(
            opts,
            stdin=None,
            stdout=None,
            expose=expose,
            session_factory=session_factory,
            on_message=self._on_mcp_message,
        )
        self._httpd = self._build_httpd()
        self.server_address = self._httpd.server_address

    def _on_mcp_message(self, msg: Dict[str, Any]) -> None:
        with self._lock:
            if "id" in msg and msg["id"] is not None:
                entry = self._waiters.get(msg["id"])
                if entry is not None:
                    ev, bucket = entry
                    bucket.append(msg)
                    ev.set()
            elif msg.get("method") == "notifications/progress":
                tok = ((msg.get("params") or {}).get("progressToken"))
                if self._active_token_waiter is not None and self._active_token_waiter[0] == tok:
                    self._active_token_waiter[1].append(msg)

    def _dispatch_sync(self, msg: Any, timeout: float = 300.0) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Dispatch single JSON-RPC message or batch synchronously and collect notifications + responses."""
        msgs = msg if isinstance(msg, list) else [msg]
        events: List[Tuple[Any, threading.Event, List[Dict[str, Any]]]] = []
        notes: List[Dict[str, Any]] = []
        tokens = [
            ((m.get("params") or {}).get("_meta") or {}).get("progressToken")
            for m in msgs if isinstance(m, dict) and isinstance(m.get("params"), dict)
        ]
        prog_tok = next((t for t in tokens if t is not None), None)
        with self._lock:
            if prog_tok is not None:
                self._active_token_waiter = (prog_tok, notes)
            for m in msgs:
                if isinstance(m, dict) and m.get("id") is not None and m.get("method") is not None:
                    ev = threading.Event()
                    bucket: List[Dict[str, Any]] = []
                    self._waiters[m["id"]] = (ev, bucket)
                    events.append((m["id"], ev, bucket))

        try:
            for m in msgs:
                self.mcp._dispatch(m)
            responses: List[Dict[str, Any]] = []
            for rid, ev, bucket in events:
                ev.wait(timeout)
                with self._lock:
                    self._waiters.pop(rid, None)
                responses.extend(bucket)
            return responses, list(notes)
        finally:
            with self._lock:
                for rid, _ev, _b in events:
                    self._waiters.pop(rid, None)
                self._active_token_waiter = None

    def _build_httpd(self) -> ThreadingHTTPServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _send_json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
                body = json.dumps(obj, ensure_ascii=True, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                _drain_http_body(self)
                path = urlparse(self.path).path
                if path not in (parent.endpoint, "/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                accept = (self.headers.get("Accept") or "").lower()
                if "text/event-stream" in accept:
                    ready = f"event: endpoint\ndata: {parent.endpoint}\n\n".encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Mcp-Session-Id", parent.session_id)
                    self.send_header("Content-Length", str(len(ready)))
                    self.end_headers()
                    self.wfile.write(ready)
                    return
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed; POST JSON-RPC or Accept: text/event-stream"})

            def do_DELETE(self) -> None:
                _drain_http_body(self)
                path = urlparse(self.path).path
                if path not in (parent.endpoint, "/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                self._send_json(HTTPStatus.OK, {"closed": True, "sessionId": parent.session_id})

            def do_PUT(self) -> None:
                _drain_http_body(self)
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})

            def do_PATCH(self) -> None:
                _drain_http_body(self)
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})

            def do_POST(self) -> None:
                raw, too_large = _drain_http_body(self)
                path = urlparse(self.path).path
                if path not in (parent.endpoint, "/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                if too_large:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body too large"})
                    return
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" not in ctype:
                    self._send_json(
                        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "Content-Type must be application/json"}},
                    )
                    return
                sid_hdr = self.headers.get("Mcp-Session-Id")
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": PARSE_ERROR, "message": f"Parse error: {exc}"}},
                    )
                    return

                is_init = (isinstance(payload, dict) and payload.get("method") == "initialize")
                if sid_hdr and not is_init and sid_hdr != parent.session_id:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown Mcp-Session-Id: {sid_hdr}"})
                    return

                is_batch = isinstance(payload, list)
                if is_batch and not payload:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "Invalid request: empty batch"}},
                    )
                    return

                has_any_id = any(
                    isinstance(m, dict) and m.get("id") is not None and m.get("method") is not None
                    for m in (payload if is_batch else [payload])
                )
                if not has_any_id:
                    parent._dispatch_sync(payload)
                    self.send_response(HTTPStatus.ACCEPTED)
                    self.send_header("Content-Length", "0")
                    self.send_header("Mcp-Session-Id", parent.session_id)
                    self.end_headers()
                    return

                responses, notes = parent._dispatch_sync(payload)
                accept = (self.headers.get("Accept") or "").lower()
                want_sse = "text/event-stream" in accept and "application/json" not in accept
                if want_sse:
                    frames = []
                    for item in notes + responses:
                        frames.append(f"event: message\ndata: {json.dumps(item, ensure_ascii=True, default=str)}\n\n")
                    blob = "".join(frames).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Mcp-Session-Id", parent.session_id)
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                out_obj: Any = responses if is_batch else (responses[0] if responses else {"jsonrpc": "2.0", "id": None, "result": {}})
                self._send_json(HTTPStatus.OK, out_obj, extra_headers={"Mcp-Session-Id": parent.session_id})

        ThreadingHTTPServer.allow_reuse_address = True
        return ThreadingHTTPServer((self.host, self.port), _Handler)

    def serve_forever(self) -> int:
        try:
            self._httpd.serve_forever(poll_interval=0.1)
        finally:
            self.close()
        return 0

    def close(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self.mcp._close()


def serve_http(
    opts: Any,
    host: str = "127.0.0.1",
    port: int = 8080,
    expose: Sequence[str] = EXPOSE,
    session_factory: Optional[Callable[[Any], Any]] = None,
) -> int:
    """Serve MCP over Streamable HTTP until interrupted."""
    srv = StreamableHttpMcpServer(opts, host=host, port=port, expose=expose, session_factory=session_factory)
    sys.stderr.write(f"[omni mcp] Streamable HTTP listening on http://{srv.server_address[0]}:{srv.server_address[1]}{srv.endpoint}\n")
    sys.stderr.flush()
    try:
        return srv.serve_forever()
    except KeyboardInterrupt:
        srv.close()
        return 0


def serve(opts: Any, stdin: Any = None, stdout: Any = None, expose: Sequence[str] = ("agent",),
          session_factory: Optional[Callable[[Any], Any]] = None) -> int:
    """Serve MCP on stdin/stdout until EOF. While it runs, `sys.stdout` points at stderr, so a stray `print` from
    the session, a tool or a plugin can never corrupt the protocol stream."""
    out = stdout if stdout is not None else sys.stdout
    inp = stdin if stdin is not None else sys.stdin
    saved = sys.stdout
    sys.stdout = sys.stderr
    try:
        return McpServer(opts, inp, out, expose, session_factory).run()
    finally:
        sys.stdout = saved


def config_snippet() -> Dict[str, Any]:
    main = Path(__file__).resolve().parents[2] / "omni_main.py"
    return {"mcpServers": {"omni": {"command": sys.executable, "args": [str(main), "mcp", "serve"]}}}


def print_config(out: Any = None) -> None:
    """The JSON a client needs (Claude Desktop's claude_desktop_config.json, Cursor's mcp.json, ...)."""
    (out or sys.stdout).write(json.dumps(config_snippet(), indent=2) + "\n")


USAGE = ("usage: omni mcp serve [--expose agent,tools,resources,prompts,logging|all] [--profile NAME] [--model PATTERN] [--cwd DIR] [--http [--host HOST] [--port PORT]]\n"
         "       omni mcp serve --print-config\n"
         "  Runs Omni as an MCP server on stdin/stdout (or Streamable HTTP with --http). --expose agent (default) offers omni_agent and omni_status;\n"
         "  adding tools, resources, prompts, logging (or all) exposes the corresponding MCP capabilities.")


def cli(argv: List[str], make_opts: Callable[[Optional[str], Optional[str], str], Any],
        session_factory: Optional[Callable[[Any], Any]] = None, stdin: Any = None, stdout: Any = None) -> int:
    """`omni mcp serve ...`; `argv` is what follows `mcp` (a leading `serve` is optional).
    `make_opts(profile, model, cwd)` builds the SessionOptions; profile and model are None when not given."""
    args = list(argv[1:] if argv[:1] == ["serve"] else argv)
    expose, profile, model, cwd, show = "agent", None, None, None, False
    use_http, host, port = False, "127.0.0.1", 8080
    i = 0
    while i < len(args):
        a = args[i]
        key, eq, val = a.partition("=")
        if a in ("-h", "--help"):
            sys.stderr.write(USAGE + "\n")
            return 0
        if a == "--print-config":
            show = True
            i += 1
            continue
        if a == "--http":
            use_http = True
            i += 1
            continue
        if key in ("--expose", "--profile", "--model", "--cwd", "--host", "--port"):
            if not eq:
                if i + 1 >= len(args):
                    sys.stderr.write(f"omni mcp serve: {key} needs a value\n{USAGE}\n")
                    return 2
                val = args[i + 1]
                i += 1
            i += 1
            if key == "--expose":
                expose = val
            elif key == "--profile":
                profile = val
            elif key == "--model":
                model = val
            elif key == "--cwd":
                cwd = val
            elif key == "--host":
                host = val
            else:
                try:
                    port = int(val)
                except ValueError:
                    sys.stderr.write(f"omni mcp serve: --port must be an integer, not '{val}'\n")
                    return 2
            continue
        sys.stderr.write(f"omni mcp serve: unknown argument {a}\n{USAGE}\n")
        return 2
    if show:
        print_config(stdout)
        return 0
    raw_modes = [m.strip().lower() for m in expose.split(",") if m.strip()]
    allowed = EXPOSE + ("all",)
    bad = [m for m in raw_modes if m not in allowed]
    if bad or not raw_modes:
        sys.stderr.write(f"omni mcp serve: --expose takes {', '.join(allowed)}, not '{expose}'\n")
        return 2
    modes = _expand_expose(raw_modes)
    cwd = os.path.abspath(os.path.expanduser(cwd)) if cwd else os.getcwd()
    if not os.path.isdir(cwd):
        sys.stderr.write(f"omni mcp serve: --cwd {cwd} is not a folder\n")
        return 2
    opts = make_opts(profile, model, cwd)
    if use_http:
        return serve_http(opts, host=host, port=port, expose=modes, session_factory=session_factory)
    return serve(opts, stdin=stdin, stdout=stdout, expose=modes, session_factory=session_factory)
