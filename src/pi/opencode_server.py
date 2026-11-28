"""OpenCode HTTP + SSE server (`omni serve`) and attach client (`omni attach <url>`).

Stdlib `ThreadingHTTPServer` providing:
- Optional HTTP Basic Auth (`OMNI_SERVER_USERNAME` / `OMNI_SERVER_PASSWORD`)
- Safe request-body draining before early 4xx responses (prevents WinError 10053 on Windows)
- Endpoints:
    GET  /health
    GET  /doc                  OpenAPI 3.1 JSON specification
    GET  /config               Merged OpenCode & server configuration
    GET  /agent                Discovered OpenCode agents
    GET  /tool                 Active tool declarations
    GET  /session              List active sessions
    POST /session              Create a new session
    GET  /session/{id}         Inspect a session
    DELETE /session/{id}       Close & delete a session
    GET  /session/{id}/message List messages in a session
    POST /session/{id}/message Send a prompt (`AgentSession.prompt()`)
    POST /session/{id}/abort   Abort an active turn
    GET  /event                SSE (`text/event-stream`) live event stream
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import queue
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .caps import opencode_compat as oc

MAX_BODY_BYTES = 10 * 1024 * 1024
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4096


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


class SseHub:
    """Thread-safe pub/sub fan-out for SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: List["queue.Queue[Optional[Dict[str, Any]]]"] = []
        self._closed = False

    def publish(self, event_type: str, properties: Optional[Dict[str, Any]] = None) -> None:
        payload = {"type": event_type, "properties": properties or {}, "timestamp": int(time.time() * 1000)}
        with self._lock:
            if self._closed:
                return
            for q in list(self._clients):
                q.put(payload)

    def join(self) -> "queue.Queue[Optional[Dict[str, Any]]]":
        q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        with self._lock:
            if self._closed:
                q.put(None)
            else:
                self._clients.append(q)
        return q

    def leave(self, q: "queue.Queue[Optional[Dict[str, Any]]]") -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for q in list(self._clients):
                q.put(None)


def _openapi_doc(base_url: str) -> Dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Omni OpenCode Server", "version": "1.0.0", "description": "HTTP + SSE API compatible with OpenCode clients."},
        "servers": [{"url": base_url}],
        "paths": {
            "/health": {"get": {"summary": "Server health check", "responses": {"200": {"description": "Healthy"}}}},
            "/doc": {"get": {"summary": "OpenAPI 3.1 document", "responses": {"200": {"description": "OpenAPI JSON"}}}},
            "/config": {"get": {"summary": "Merged OpenCode config", "responses": {"200": {"description": "Config object"}}}},
            "/agent": {"get": {"summary": "Available OpenCode agents", "responses": {"200": {"description": "Agent list"}}}},
            "/tool": {"get": {"summary": "Registered tool declarations", "responses": {"200": {"description": "Tool list"}}}},
            "/session": {
                "get": {"summary": "List sessions", "responses": {"200": {"description": "Sessions"}}},
                "post": {"summary": "Create session", "responses": {"200": {"description": "Created session"}}},
            },
            "/session/{id}": {
                "get": {"summary": "Get session details", "responses": {"200": {"description": "Session"}, "404": {"description": "Not found"}}},
                "delete": {"summary": "Delete session", "responses": {"200": {"description": "Deleted"}, "404": {"description": "Not found"}}},
            },
            "/session/{id}/message": {
                "get": {"summary": "List session messages", "responses": {"200": {"description": "Messages"}, "404": {"description": "Not found"}}},
                "post": {"summary": "Send prompt to session", "responses": {"200": {"description": "Assistant reply"}, "404": {"description": "Not found"}}},
            },
            "/session/{id}/abort": {
                "post": {"summary": "Abort active generation", "responses": {"200": {"description": "Aborted"}, "404": {"description": "Not found"}}},
            },
            "/event": {"get": {"summary": "SSE event stream", "responses": {"200": {"description": "text/event-stream"}}}},
        },
    }


def _translate_pi_event(sid: str, ev: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    t = ev.get("type")
    if t == "agent_start":
        return "session.status", {"sessionID": sid, "status": {"type": "busy"}}
    if t in ("agent_end", "agent_settled"):
        return "session.idle", {"sessionID": sid, "outcome": ev.get("outcome", "completed")}
    if t == "message_start":
        m = ev.get("message") or {}
        return "message.created", {"sessionID": sid, "role": m.get("role")}
    if t == "message_update":
        ame = ev.get("assistantMessageEvent") or {}
        return "message.part.updated", {
            "sessionID": sid,
            "part": {"type": ame.get("type", "text"), "text": ame.get("delta", "")},
            "delta": ame.get("delta", ""),
        }
    if t == "message_end":
        m = ev.get("message") or {}
        return "message.updated", {
            "sessionID": sid,
            "info": {"role": m.get("role"), "stopReason": m.get("stopReason"), "errorMessage": m.get("errorMessage")},
            "text": _extract_text(m.get("content")),
        }
    if t == "tool_execution_start":
        return "tool.started", {"sessionID": sid, "tool": ev.get("toolName"), "callID": ev.get("toolCallId"), "args": ev.get("args") or {}}
    if t == "tool_execution_update":
        return "tool.updated", {"sessionID": sid, "tool": ev.get("toolName"), "callID": ev.get("toolCallId")}
    if t == "tool_execution_end":
        return "tool.completed", {
            "sessionID": sid,
            "tool": ev.get("toolName"),
            "callID": ev.get("toolCallId"),
            "isError": bool(ev.get("isError")),
            "text": _extract_text((ev.get("result") or {}).get("content"))[:4000],
        }
    return None


class _ManagedSession:
    def __init__(self, session: Any, title: str = ""):
        self.session = session
        self.id = str(session.sessions.session_id)
        self.title = title or session.sessions.session_name() or f"session-{self.id[:8]}"
        self.created_at = int(time.time() * 1000)
        self.lock = threading.Lock()
        self.unsub: Optional[Callable[[], None]] = None

    def summary(self) -> Dict[str, Any]:
        from .ai.models import model_key
        s = self.session
        return {
            "id": self.id,
            "title": self.title,
            "directory": s.cwd,
            "profile": s.profile.get("name", ""),
            "model": model_key(s.model) if s.model else None,
            "agent": getattr(s, "_opencode_agent", "build"),
            "status": "busy" if s.is_streaming else "idle",
            "messageCount": len(s.sessions.entries),
            "time": {"created": self.created_at},
        }


class OpenCodeServer:
    """Multi-session OpenCode-compatible HTTP + SSE server."""

    def __init__(
        self,
        agent_dir: Path,
        cwd: Optional[str] = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        profile: str = "opencode",
        model: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        approve: Optional[bool] = True,
        no_extensions: bool = True,
        no_mcp: bool = True,
        session_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.agent_dir = Path(agent_dir)
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.host = host
        self.requested_port = int(port)
        self.profile = profile
        self.model = model
        self.username = username if username is not None else (os.environ.get("OMNI_SERVER_USERNAME") or "opencode")
        self.password = password if password is not None else (os.environ.get("OMNI_SERVER_PASSWORD") or "")
        self.approve = approve
        self.no_extensions = no_extensions
        self.no_mcp = no_mcp
        self.session_factory = session_factory

        self.hub = SseHub()
        self.sessions: Dict[str, _ManagedSession] = {}
        self._lock = threading.RLock()
        self._meta_session: Any = None
        self._httpd: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port = self.requested_port

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _build_session(self, directory: Optional[str] = None, profile: Optional[str] = None, model: Optional[str] = None, title: str = "") -> Any:
        if self.session_factory is not None:
            return self.session_factory(
                cwd=directory or self.cwd,
                agent_dir=str(self.agent_dir),
                profile=profile or self.profile,
                model=model or self.model,
            )
        from .agent import AgentSession, SessionOptions
        from .modes import HeadlessUI
        opts = SessionOptions(
            cwd=directory or self.cwd,
            mode="print",
            profile=profile or self.profile,
            model=model or self.model,
            agent_dir=str(self.agent_dir),
            approve=self.approve,
            no_extensions=self.no_extensions,
            no_mcp=self.no_mcp,
            session_name=title or None,
        )
        s = AgentSession(opts, ui=HeadlessUI())
        s.start()
        return s

    def _get_meta_session(self) -> Any:
        with self._lock:
            if self.sessions:
                return next(iter(self.sessions.values())).session
            if self._meta_session is None:
                self._meta_session = self._build_session()
            return self._meta_session

    def create_session(self, body: Optional[Dict[str, Any]] = None) -> _ManagedSession:
        data = body or {}
        title = str(data.get("title") or "").strip()
        directory = str(data.get("directory") or "").strip() or None
        profile = str(data.get("profile") or "").strip() or None
        model = data.get("model")
        if isinstance(model, dict):
            pid, mid = model.get("providerID") or model.get("provider"), model.get("modelID") or model.get("id")
            model = f"{pid}/{mid}" if pid and mid else mid
        s = self._build_session(directory=directory, profile=profile, model=str(model) if model else None, title=title)
        if data.get("agent"):
            oc._set_active_agent(s, str(data["agent"]))
        ms = _ManagedSession(s, title=title)

        def on_ev(ev: Dict[str, Any]) -> None:
            mapped = _translate_pi_event(ms.id, ev)
            if mapped is not None:
                self.hub.publish(mapped[0], mapped[1])

        ms.unsub = s.subscribe(on_ev)
        with self._lock:
            self.sessions[ms.id] = ms
        info = ms.summary()
        self.hub.publish("session.created", {"info": info})
        return ms

    def get_session(self, sid: str) -> Optional[_ManagedSession]:
        with self._lock:
            if sid in self.sessions:
                return self.sessions[sid]
            matches = [m for k, m in self.sessions.items() if k.startswith(sid)]
            return matches[0] if len(matches) == 1 else None

    def delete_session(self, sid: str) -> bool:
        with self._lock:
            ms = self.get_session(sid)
            if ms is None:
                return False
            self.sessions.pop(ms.id, None)
        if ms.unsub:
            try:
                ms.unsub()
            except Exception:
                pass
        try:
            ms.session.shutdown()
        except Exception:
            pass
        self.hub.publish("session.deleted", {"sessionID": ms.id})
        return True

    def messages_for(self, ms: _ManagedSession) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for e in ms.session.sessions.get_branch():
            if e.get("type") != "message":
                continue
            m = e.get("message") or {}
            role = m.get("role")
            content = m.get("content")
            parts: List[Dict[str, Any]] = []
            if isinstance(content, str):
                parts.append({"type": "text", "text": content})
            elif isinstance(content, list):
                parts = [dict(b) for b in content if isinstance(b, dict)]
            out.append({
                "info": {
                    "id": e.get("id"),
                    "sessionID": ms.id,
                    "role": role,
                    "model": m.get("model"),
                    "provider": m.get("provider"),
                    "stopReason": m.get("stopReason"),
                    "errorMessage": m.get("errorMessage"),
                    "time": m.get("timestamp"),
                },
                "parts": parts,
                "text": _extract_text(content),
            })
        return out

    def prompt_session(self, ms: _ManagedSession, body: Dict[str, Any]) -> Dict[str, Any]:
        parts = body.get("parts")
        text = ""
        if isinstance(parts, list):
            text = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type", "text") == "text")
        if not text:
            text = str(body.get("text") or body.get("prompt") or body.get("message") or "")
        text = text.strip()
        if not text:
            raise ValueError("message text or parts[].text is required")

        def run_turn() -> Dict[str, Any]:
            with ms.lock:
                s = ms.session
                if body.get("agent"):
                    oc._set_active_agent(s, str(body["agent"]))
                if body.get("model"):
                    m_spec = body["model"]
                    if isinstance(m_spec, dict):
                        m_spec = f"{m_spec.get('providerID') or m_spec.get('provider')}/{m_spec.get('modelID') or m_spec.get('id')}"
                    resolved = s.registry.resolve(str(m_spec))
                    if resolved:
                        s.set_model(resolved)
                before = len(s.sessions.entries)
                if text.startswith("/"):
                    from .commands import Commands

                    class _NoopPort:
                        def __init__(self):
                            self.notes: List[str] = []

                        def notify(self, msg: str, _lvl: str = "info") -> None:
                            self.notes.append(str(msg))

                        def __getattr__(self, _n: str):
                            return lambda *a, **k: None

                    port = _NoopPort()
                    if Commands(s, port).run(text[1:].split()[0], text[1:].partition(" ")[2].strip()):
                        reply_text = "\n".join(port.notes)
                        return {
                            "sessionID": ms.id,
                            "info": {"role": "assistant", "stopReason": "stop"},
                            "parts": [{"type": "text", "text": reply_text}],
                            "text": reply_text,
                        }
                s.prompt(text, source="opencode-server")
                new_msgs = [
                    e["message"] for e in s.sessions.entries[before:]
                    if e.get("type") == "message" and (e.get("message") or {}).get("role") == "assistant"
                ]
                last = new_msgs[-1] if new_msgs else {}
                reply_text = _extract_text(last.get("content"))
                return {
                    "sessionID": ms.id,
                    "info": {
                        "role": "assistant",
                        "model": last.get("model"),
                        "provider": last.get("provider"),
                        "stopReason": last.get("stopReason"),
                        "errorMessage": last.get("errorMessage"),
                    },
                    "parts": list(last.get("content") or []) if isinstance(last.get("content"), list) else [{"type": "text", "text": reply_text}],
                    "text": reply_text,
                }

        if body.get("async"):
            threading.Thread(target=run_turn, daemon=True, name=f"opencode-turn-{ms.id[:8]}").start()
            return {"accepted": True, "sessionID": ms.id}
        return run_turn()

    def abort_session(self, ms: _ManagedSession) -> Dict[str, Any]:
        ms.session.abort()
        self.hub.publish("session.aborted", {"sessionID": ms.id})
        return {"aborted": True, "id": ms.id}

    def check_auth(self, auth_header: str) -> bool:
        if not self.password:
            return True
        if not auth_header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, _, pw = raw.partition(":")
        except Exception:
            return False
        return secrets.compare_digest(user, self.username) and secrets.compare_digest(pw, self.password)

    def _make_handler(self) -> type:
        srv = self

        class OpenCodeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                pass

            def _drain_body(self) -> None:
                """Always drain Content-Length bytes before returning early 4xx on Windows to avoid WinError 10053."""
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    try:
                        while True:
                            line = self.rfile.readline(65536)
                            if not line:
                                break
                            sz = int(line.strip().split(b";", 1)[0], 16)
                            if sz == 0:
                                self.rfile.readline(65536)
                                break
                            self.rfile.read(sz + 2)
                    except Exception:
                        pass
                    return
                try:
                    remaining = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    remaining = 0
                while remaining > 0:
                    try:
                        chunk = self.rfile.read(min(remaining, 65536))
                    except Exception:
                        break
                    if not chunk:
                        break
                    remaining -= len(chunk)

            def _read_json(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._drain_body()
                    return None, (400, "invalid Content-Length")
                if n > MAX_BODY_BYTES:
                    self._drain_body()
                    return None, (413, "payload too large")
                if n <= 0:
                    return {}, None
                try:
                    raw = self.rfile.read(n).decode("utf-8")
                    data = json.loads(raw) if raw.strip() else {}
                    if not isinstance(data, dict):
                        return None, (400, "JSON body must be an object")
                    return data, None
                except (UnicodeDecodeError, ValueError) as e:
                    return None, (400, f"invalid JSON: {e}")

            def _send_json(self, status: int, obj: Any, headers: Optional[Dict[str, str]] = None) -> None:
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if headers:
                    for k, v in headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _require_auth(self) -> bool:
                if srv.check_auth(self.headers.get("Authorization") or ""):
                    return True
                self._drain_body()
                self._send_json(401, {"error": "Unauthorized"}, {"WWW-Authenticate": 'Basic realm="omni-opencode"'})
                return False

            def _serve_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                q = srv.hub.join()
                try:
                    hello = {"type": "server.connected", "properties": {"version": "1.0.0"}, "timestamp": int(time.time() * 1000)}
                    self.wfile.write(f"data: {json.dumps(hello)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            ev = q.get(timeout=15.0)
                        except queue.Empty:
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                            continue
                        if ev is None:
                            break
                        self.wfile.write(f"data: {json.dumps(ev, default=str)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    srv.hub.leave(q)
                    self.close_connection = True

            def do_GET(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return
                path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
                if path == "/health":
                    return self._send_json(200, {"healthy": True, "status": "ok", "version": "1.0.0", "app": "omni-opencode"})
                if path == "/doc":
                    return self._send_json(200, _openapi_doc(srv.url))
                if path == "/event":
                    return self._serve_sse()
                if path == "/config":
                    meta = srv._get_meta_session()
                    cfg = oc.load_opencode_config(meta)
                    return self._send_json(200, {"config": cfg, "profile": srv.profile, "cwd": srv.cwd})
                if path == "/agent":
                    meta = srv._get_meta_session()
                    agents = oc.discover_opencode_agents(meta)
                    return self._send_json(200, list(agents.values()))
                if path == "/tool":
                    meta = srv._get_meta_session()
                    tools = [
                        {"id": t.name, "name": t.name, "description": t.description, "parameters": t.parameters, "source": t.source}
                        for t in meta.active_tools()
                    ]
                    return self._send_json(200, tools)
                if path == "/session":
                    with srv._lock:
                        items = [ms.summary() for ms in srv.sessions.values()]
                    return self._send_json(200, items)
                parts = [p for p in path.split("/") if p]
                if len(parts) == 2 and parts[0] == "session":
                    ms = srv.get_session(parts[1])
                    if ms is None:
                        return self._send_json(404, {"error": f"session '{parts[1]}' not found"})
                    return self._send_json(200, {**ms.summary(), "messages": srv.messages_for(ms)})
                if len(parts) == 3 and parts[0] == "session" and parts[2] == "message":
                    ms = srv.get_session(parts[1])
                    if ms is None:
                        return self._send_json(404, {"error": f"session '{parts[1]}' not found"})
                    return self._send_json(200, srv.messages_for(ms))
                self._send_json(404, {"error": f"not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return
                path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
                if path == "/session":
                    data, err = self._read_json()
                    if err:
                        return self._send_json(err[0], {"error": err[1]})
                    ms = srv.create_session(data)
                    return self._send_json(200, ms.summary())
                parts = [p for p in path.split("/") if p]
                if len(parts) == 3 and parts[0] == "session" and parts[2] == "message":
                    ms = srv.get_session(parts[1])
                    if ms is None:
                        self._drain_body()
                        return self._send_json(404, {"error": f"session '{parts[1]}' not found"})
                    data, err = self._read_json()
                    if err:
                        return self._send_json(err[0], {"error": err[1]})
                    try:
                        res = srv.prompt_session(ms, data or {})
                    except ValueError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, res)
                if len(parts) == 3 and parts[0] == "session" and parts[2] == "abort":
                    self._drain_body()
                    ms = srv.get_session(parts[1])
                    if ms is None:
                        return self._send_json(404, {"error": f"session '{parts[1]}' not found"})
                    return self._send_json(200, srv.abort_session(ms))
                self._drain_body()
                self._send_json(404, {"error": f"not found: {path}"})

            def do_DELETE(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return
                self._drain_body()
                path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
                parts = [p for p in path.split("/") if p]
                if len(parts) == 2 and parts[0] == "session":
                    if not srv.delete_session(parts[1]):
                        return self._send_json(404, {"error": f"session '{parts[1]}' not found"})
                    return self._send_json(200, {"deleted": True, "id": parts[1]})
                self._send_json(404, {"error": f"not found: {path}"})

            def do_PUT(self) -> None:  # noqa: N802
                if not self._require_auth():
                    return
                self._drain_body()
                self._send_json(405, {"error": "method not allowed"})

        return OpenCodeHandler

    def start(self) -> "OpenCodeServer":
        class _Server(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _Server((self.host, self.requested_port), self._make_handler())
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="omni-opencode-serve")
        self._thread.start()
        return self

    def stop(self) -> None:
        self.hub.close()
        with self._lock:
            sids = list(self.sessions)
        for sid in sids:
            self.delete_session(sid)
        if self._meta_session is not None:
            try:
                self._meta_session.shutdown()
            except Exception:
                pass
            self._meta_session = None
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


def run_server(
    agent_dir: Path,
    cwd: Optional[str] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    profile: str = "opencode",
    model: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    approve: Optional[bool] = True,
    no_extensions: bool = True,
    no_mcp: bool = True,
    ready_cb: Optional[Callable[[OpenCodeServer], None]] = None,
) -> int:
    srv = OpenCodeServer(
        agent_dir=agent_dir, cwd=cwd, host=host, port=port, profile=profile,
        model=model, username=username, password=password, approve=approve,
        no_extensions=no_extensions, no_mcp=no_mcp,
    ).start()
    if ready_cb is not None:
        ready_cb(srv)
    else:
        auth_note = " (Basic Auth enabled)" if srv.password else ""
        print(f"omni serve listening on {srv.url}{auth_note} · profile {profile} · cwd {srv.cwd} · Ctrl+C to stop", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


# ================================================================================================ Attach Client
def _build_auth_header(url: str, username: Optional[str], password: Optional[str]) -> Tuple[str, Optional[str]]:
    parsed = urllib.parse.urlparse(url)
    user = username or parsed.username or os.environ.get("OMNI_SERVER_USERNAME") or "opencode"
    pw = password if password is not None else (parsed.password or os.environ.get("OMNI_SERVER_PASSWORD") or "")
    clean_netloc = parsed.hostname or ""
    if parsed.port:
        clean_netloc = f"{clean_netloc}:{parsed.port}"
    base_url = urllib.parse.urlunparse((parsed.scheme, clean_netloc, parsed.path.rstrip("/"), "", "", ""))
    if pw:
        tok = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
        return base_url, f"Basic {tok}"
    return base_url, None


def _http_json(url: str, method: str = "GET", body: Optional[Dict[str, Any]] = None, auth_header: Optional[str] = None, timeout: float = 120.0) -> Any:
    headers: Dict[str, str] = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth_header:
        headers["Authorization"] = auth_header
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def attach_client(
    url: str,
    prompt: Optional[str] = None,
    session_id: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    agent: Optional[str] = None,
    model: Optional[str] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    out: Any = None,
    inp: Any = None,
) -> int:
    """Connect to a running `omni serve` instance (one-shot with `prompt`, or interactive REPL)."""
    out = out or sys.stdout
    inp = inp or sys.stdin
    base_url, auth_hdr = _build_auth_header(url, username, password)
    if not base_url.startswith(("http://", "https://")):
        print("omni attach: url must start with http:// or https://", file=sys.stderr)
        return 2

    try:
        _http_json(f"{base_url}/health", auth_header=auth_hdr, timeout=10.0)
        if session_id:
            sess = _http_json(f"{base_url}/session/{urllib.parse.quote(session_id)}", auth_header=auth_hdr, timeout=10.0)
        else:
            sess = _http_json(f"{base_url}/session", method="POST", body={}, auth_header=auth_hdr, timeout=15.0)
    except urllib.error.HTTPError as e:
        print(f"omni attach: HTTP {e.code}: {e.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"omni attach: failed to connect to {base_url}: {e}", file=sys.stderr)
        return 1

    sid = sess["id"]
    stop_ev = threading.Event()

    def sse_worker() -> None:
        headers = {"Accept": "text/event-stream"}
        if auth_hdr:
            headers["Authorization"] = auth_hdr
        req = urllib.request.Request(f"{base_url}/event", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=60.0) as resp:
                for raw in resp:
                    if stop_ev.is_set():
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].lstrip())
                    except ValueError:
                        continue
                    if on_event is not None:
                        on_event(ev)
        except Exception:
            pass

    sse_thread = threading.Thread(target=sse_worker, daemon=True, name="omni-attach-sse")
    sse_thread.start()

    try:
        if prompt is not None:
            payload: Dict[str, Any] = {"text": prompt}
            if agent:
                payload["agent"] = agent
            if model:
                payload["model"] = model
            res = _http_json(f"{base_url}/session/{urllib.parse.quote(sid)}/message", method="POST", body=payload, auth_header=auth_hdr, timeout=300.0)
            print(res.get("text") or "", file=out, flush=True)
            return 0

        print(f"Attached to {base_url} · session {sid[:8]} (type /quit to exit, /abort to stop, /new for fresh session)", file=out, flush=True)
        while True:
            try:
                out.write("> ")
                out.flush()
                line = inp.readline()
            except KeyboardInterrupt:
                break
            if not line:
                break
            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                break
            if text == "/abort":
                _http_json(f"{base_url}/session/{urllib.parse.quote(sid)}/abort", method="POST", body={}, auth_header=auth_hdr, timeout=10.0)
                print("Aborted.", file=out, flush=True)
                continue
            if text == "/new":
                sess = _http_json(f"{base_url}/session", method="POST", body={}, auth_header=auth_hdr, timeout=15.0)
                sid = sess["id"]
                print(f"New session: {sid[:8]}", file=out, flush=True)
                continue
            if text == "/sessions":
                items = _http_json(f"{base_url}/session", auth_header=auth_hdr, timeout=10.0)
                for it in items:
                    mark = "*" if it.get("id") == sid else " "
                    print(f"  {mark} {it.get('id', '')[:8]}  {it.get('title', '')}  ({it.get('status', '')})", file=out, flush=True)
                continue
            payload = {"text": text}
            if agent:
                payload["agent"] = agent
            if model:
                payload["model"] = model
            res = _http_json(f"{base_url}/session/{urllib.parse.quote(sid)}/message", method="POST", body=payload, auth_header=auth_hdr, timeout=300.0)
            print(res.get("text") or "", file=out, flush=True)
        return 0
    except urllib.error.HTTPError as e:
        print(f"omni attach: HTTP {e.code}: {e.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    finally:
        stop_ev.set()
        sse_thread.join(timeout=1.0)


# ================================================================================================ CLI
def cli(argv: List[str], agent_dir: Optional[Path] = None, cwd: Optional[str] = None) -> int:
    from . import resources as res
    adir = Path(agent_dir) if agent_dir else res.agent_dir()
    sub = argv[0] if argv else "serve"
    rest = argv[1:] if argv and argv[0] in ("serve", "attach") else argv

    if sub in ("-h", "--help"):
        print(
            "usage:\n"
            "  omni serve [--host H] [--port P] [--profile NAME] [--model M] [--cwd DIR] [--username U] [--password P]\n"
            "  omni attach <url> [-p|--prompt TEXT] [--session ID] [--agent A] [--model M] [--username U] [--password P]"
        )
        return 0

    if sub == "attach":
        url, prompt, sid, user, pw, agent, model = None, None, None, None, None, None, None
        it = iter(rest)
        for a in it:
            try:
                if a in ("-p", "--prompt"):
                    prompt = next(it)
                elif a in ("-s", "--session"):
                    sid = next(it)
                elif a == "--username":
                    user = next(it)
                elif a == "--password":
                    pw = next(it)
                elif a == "--agent":
                    agent = next(it)
                elif a in ("-m", "--model"):
                    model = next(it)
                elif a in ("-h", "--help"):
                    print("usage: omni attach <url> [-p|--prompt TEXT] [--session ID] [--agent A] [--model M]")
                    return 0
                elif a.startswith("-"):
                    print(f"omni attach: unknown option {a}", file=sys.stderr)
                    return 2
                elif url is None:
                    url = a
            except StopIteration:
                print(f"omni attach: {a} needs a value", file=sys.stderr)
                return 2
        if not url:
            print("usage: omni attach <url> [-p|--prompt TEXT] [--session ID]", file=sys.stderr)
            return 2
        return attach_client(url, prompt=prompt, session_id=sid, username=user, password=pw, agent=agent, model=model)

    if sub != "serve" and argv:
        print(f"omni serve: unknown subcommand {sub}", file=sys.stderr)
        return 2

    host, port, profile, model, work_cwd, user, pw = DEFAULT_HOST, DEFAULT_PORT, "opencode", None, cwd, None, None
    it = iter(rest)
    for a in it:
        try:
            if a == "--host":
                host = next(it)
            elif a == "--port":
                port = int(next(it))
            elif a == "--profile":
                profile = next(it)
            elif a in ("-m", "--model"):
                model = next(it)
            elif a == "--cwd":
                work_cwd = next(it)
            elif a == "--username":
                user = next(it)
            elif a == "--password":
                pw = next(it)
            elif a in ("-h", "--help"):
                print("usage: omni serve [--host H] [--port P] [--profile NAME] [--model M] [--cwd DIR]")
                return 0
            else:
                print(f"omni serve: unknown option {a}", file=sys.stderr)
                return 2
        except (StopIteration, ValueError):
            print(f"omni serve: {a} needs a valid value", file=sys.stderr)
            return 2

    return run_server(adir, cwd=work_cwd, host=host, port=port, profile=profile, model=model, username=user, password=pw)
