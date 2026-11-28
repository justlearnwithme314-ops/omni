"""Bidirectional Console Bridge: connect any live CLI/TUI `AgentSession` to browser Studio or custom external GUIs.

Provides:
- Pure-stdlib RFC 6455 WebSocket server (`/ws`) with JSON-RPC 2.0 events & actions
- SSE event stream (`/api/bridge/events`) + HTTP REST endpoints (`/api/bridge/*`)
- Full Antigravity Studio HTML/API surface (`/`, `/api/state`, `/api/studio/*`) attached live to the terminal session
- `CompositeBridgeUI`: mirrors notifications and dialogs to both terminal UI and external connected GUIs
- `PanelRegistry`: lets extensions, tools, or external apps push/update custom HTML/Markdown/JSON GUI panels
- Discovery manifests in `<agent-dir>/bridges/<pid>.json` so external apps & `omni web --attach` find running terminals
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import queue
import secrets
import struct
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_BRIDGE_BODY = 60_000_000


# ================================================================================================ RFC 6455 WebSocket
def ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def ws_encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def _recv_exact(sock: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket connection closed")
        buf.extend(chunk)
    return bytes(buf)


def ws_read_frame(sock: Any) -> Tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, 8))
    if length > 16 * 1024 * 1024:
        raise ValueError("WebSocket frame too large")
    mask_key = _recv_exact(sock, 4) if masked else b""
    payload = bytearray(_recv_exact(sock, length)) if length else bytearray()
    if masked:
        for i in range(length):
            payload[i] ^= mask_key[i % 4]
    return opcode, bytes(payload)


# ================================================================================================ Panel Registry
class PanelRegistry:
    """Thread-safe store for custom external GUI panels (`html` | `markdown` | `json`)."""

    def __init__(self, hub: Any = None):
        self._lock = threading.Lock()
        self._panels: Dict[str, Dict[str, Any]] = {}
        self._action_handlers: List[Callable[[str, Dict[str, Any]], Any]] = []
        self._hub = hub

    def set_hub(self, hub: Any) -> None:
        self._hub = hub

    def register(self, panel: Dict[str, Any]) -> Dict[str, Any]:
        pid = str(panel.get("id") or f"panel-{secrets.token_hex(4)}").strip()
        rec = {
            "id": pid,
            "title": str(panel.get("title") or pid),
            "icon": str(panel.get("icon") or "panel"),
            "slot": str(panel.get("slot") or "right") if panel.get("slot") in ("right", "center", "bottom") else "right",
            "kind": str(panel.get("kind") or "markdown") if panel.get("kind") in ("html", "markdown", "json") else "markdown",
            "content": panel.get("content", ""),
            "source": str(panel.get("source") or "external"),
            "updated_at": time.time(),
        }
        with self._lock:
            self._panels[pid] = rec
        if self._hub is not None:
            self._hub.publish({"type": "panel_update", "panel": rec})
        return dict(rec)

    def unregister(self, panel_id: str) -> bool:
        with self._lock:
            existed = self._panels.pop(panel_id, None) is not None
        if existed and self._hub is not None:
            self._hub.publish({"type": "panel_remove", "id": panel_id})
        return existed

    def get(self, panel_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._panels.get(panel_id)
            return dict(item) if item is not None else None

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._panels.values()]

    def on_action(self, cb: Callable[[str, Dict[str, Any]], Any]) -> None:
        with self._lock:
            self._action_handlers.append(cb)

    def dispatch_action(self, panel_id: str, action: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            handlers = list(self._action_handlers)
        results: List[Any] = []
        for cb in handlers:
            try:
                results.append(cb(panel_id, action))
            except Exception as e:
                results.append({"error": str(e)})
        if self._hub is not None:
            self._hub.publish({"type": "panel_action", "id": panel_id, "action": action})
        return {"ok": True, "id": panel_id, "results": results}


# ================================================================================================ Composite UI
class CompositeBridgeUI:
    """Non-destructively wraps `session.ui` so terminal & external browser/WS clients stay synchronized."""

    def __init__(self, inner_ui: Any, hub: Any):
        self.inner = inner_ui
        self.hub = hub
        self.has_ui = True
        self.width = getattr(inner_ui, "width", 100)
        self.height = getattr(inner_ui, "height", 30)

    def _ask_bridge_or_inner(self, kind: str, title: str, inner_fn: Callable[[], Any], **extra: Any) -> Any:
        inner_interactive = bool(getattr(self.inner, "has_ui", False))
        with self.hub.lock:
            has_clients = bool(self.hub.clients)

        if not has_clients:
            return inner_fn()
        if not inner_interactive:
            return self.hub.ask(kind, title, **extra)

        # Race inner interactive terminal UI vs connected Web/WS bridge clients cleanly.
        done = threading.Event()
        result_box: Dict[str, Any] = {"value": None, "answered": False}
        qid = secrets.token_hex(6)
        entry = {"event": threading.Event(), "answer": None}
        self.hub.pending[qid] = entry
        self.hub.publish({"type": "ask", "id": qid, "kind": kind, "title": title, **extra})

        def _wait_bridge() -> None:
            while not done.is_set():
                if entry["event"].wait(0.05):
                    if not result_box["answered"]:
                        result_box["value"] = entry["answer"]
                        result_box["answered"] = True
                    done.set()
                    return

        def _wait_inner() -> None:
            try:
                val = inner_fn()
                if val is not None and not done.is_set():
                    result_box["value"] = val
                    result_box["answered"] = True
                    done.set()
            except Exception:
                pass

        t_bridge = threading.Thread(target=_wait_bridge, daemon=True)
        t_inner = threading.Thread(target=_wait_inner, daemon=True)
        t_bridge.start()
        t_inner.start()
        done.wait(300.0)
        done.set()
        self.hub.pending.pop(qid, None)
        self.hub.publish({"type": "ask_done", "id": qid})
        return result_box["value"]

    def notify(self, text: str, level: str = "info") -> None:
        self.hub.publish({"type": "notice", "level": level, "message": str(text)})
        if hasattr(self.inner, "notify"):
            self.inner.notify(text, level)

    def select(self, title: str, options: List[str], initial: Optional[int] = None) -> Optional[int]:
        opts = [str(o) for o in options]
        r = self._ask_bridge_or_inner("select", str(title), lambda: self.inner.select(title, opts, initial), options=opts, initial=initial)
        return r if isinstance(r, int) and 0 <= r < len(opts) else None

    def confirm(self, title: str, message: str = "") -> bool:
        r = self._ask_bridge_or_inner("confirm", str(title), lambda: self.inner.confirm(title, message), message=str(message))
        return r is True

    def input(self, title: str, placeholder: str = "", prefill: str = "", secret: bool = False) -> Optional[str]:
        r = self._ask_bridge_or_inner("input", str(title), lambda: self.inner.input(title, placeholder, prefill, secret),
                                      placeholder=placeholder, prefill=prefill, secret=bool(secret))
        return r if isinstance(r, str) else None

    def ext_select(self, title: str = "", options: Optional[List[str]] = None, **kw: Any) -> Optional[str]:
        items = [str(o) for o in options or []]
        idx = self.select(title, items)
        return items[idx] if idx is not None else None

    def ext_confirm(self, title: str = "", message: str = "", **kw: Any) -> bool:
        return self.confirm(title, message)

    def ext_input(self, title: str = "", placeholder: str = "", **kw: Any) -> Optional[str]:
        return self.input(title, placeholder or "")

    def ext_editor(self, title: str = "", prefill: str = "", **kw: Any) -> Optional[str]:
        return self.input(title, "", prefill or "")

    def ext_notify(self, message: str = "", type: str = "info", **kw: Any) -> None:
        self.notify(message, {"warning": "warning", "error": "error"}.get(type, "info"))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


# ================================================================================================ Discovery Manifests
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return k32.GetLastError() == 5
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def list_active_bridges(agent_dir: Path, prune_stale: bool = True) -> List[Dict[str, Any]]:
    bdir = Path(agent_dir) / "bridges"
    if not bdir.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for f in sorted(bdir.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            if prune_stale:
                f.unlink(missing_ok=True)
            continue
        pid = int(data.get("pid") or 0)
        if prune_stale and pid and not _pid_alive(pid):
            f.unlink(missing_ok=True)
            continue
        rows.append(data)
    rows.sort(key=lambda r: float(r.get("started_at") or 0), reverse=True)
    return rows


# ================================================================================================ Bridge Server
class ConsoleBridgeServer:
    """Attaches a live HTTP/SSE/WebSocket Studio + Console Bridge to an existing `AgentSession`."""

    def __init__(self, session: Any, host: str = "127.0.0.1", port: int = 0, token: Optional[str] = None,
                 wrap_ui: bool = True):
        from . import web
        self.session = session
        self.host = host
        self.requested_port = port
        self.token = token or secrets.token_urlsafe(18)
        self.hub = session.ui.hub if isinstance(getattr(session, "ui", None), web.WebUI) else web.Hub()
        self.panels = PanelRegistry(self.hub)
        self.app = web.WebApp(session, self.hub, self.token, panels=self.panels)
        self._orig_ui = getattr(session, "ui", None)
        self._wrapped_ui = False
        if wrap_ui and not isinstance(self._orig_ui, (web.WebUI, CompositeBridgeUI)):
            session.ui = CompositeBridgeUI(self._orig_ui, self.hub)
            self._wrapped_ui = True
        self.server: Optional[http.server.ThreadingHTTPServer] = None
        self.url: str = ""
        self.ws_url: str = ""
        self._manifest_path: Optional[Path] = None
        self._ws_stop = threading.Event()
        self._ws_clients_lock = threading.Lock()
        self._ws_sockets: List[Any] = []
        self._unsub_panel = None

    def start(self) -> "ConsoleBridgeServer":
        if self.server is not None:
            return self
        from . import web
        bridge_ref = self
        base_handler = web.make_handler(self.app, bridge=self)

        class BridgeHandler(base_handler):  # type: ignore[misc,valid-type]
            def do_GET(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                q = parse_qs(u.query)
                if u.path == "/ws" or (self.headers.get("Upgrade") or "").lower() == "websocket":
                    if not self._allowed(q):
                        self._send(403, b"Forbidden", "text/plain; charset=utf-8")
                        return
                    bridge_ref._serve_ws(self)
                    return
                if u.path == "/api/bridge/info":
                    if not self._allowed(q):
                        self._send(403, b"Forbidden", "text/plain; charset=utf-8")
                        return
                    self._json(200, bridge_ref.info())
                    return
                if u.path == "/api/bridge/state":
                    if not self._allowed(q):
                        self._send(403, b"Forbidden", "text/plain; charset=utf-8")
                        return
                    st = {**web.state(bridge_ref.session), "history": web.history(bridge_ref.session),
                          "commands": bridge_ref.app.command_list(), "panels": bridge_ref.panels.list()}
                    self._json(200, st)
                    return
                if u.path == "/api/bridge/events":
                    if not self._allowed(q):
                        self._send(403, b"Forbidden", "text/plain; charset=utf-8")
                        return
                    self._events()
                    return
                super().do_GET()

        self.server = http.server.ThreadingHTTPServer((self.host, self.requested_port), BridgeHandler)
        self.server.daemon_threads = True
        self.server.omni_host = self.host
        self.server.app = self.app
        self.server.token = self.token
        port = self.server.server_address[1]
        shown = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        self.url = f"http://{shown}:{port}/?k={self.token}"
        self.ws_url = f"ws://{shown}:{port}/ws?k={self.token}"
        self.server.url = self.url
        threading.Thread(target=self.server.serve_forever, daemon=True, name="omni-console-bridge").start()
        self._write_manifest()
        return self

    def info(self) -> Dict[str, Any]:
        from .ai import model_key
        s = self.session
        with self.hub.lock:
            sse_count = len(self.hub.clients)
        with self._ws_clients_lock:
            ws_count = len(self._ws_sockets)
        return {
            "status": "running" if self.server else "stopped",
            "pid": os.getpid(),
            "cwd": getattr(s, "cwd", ""),
            "profile": getattr(s, "profile", {}).get("name", ""),
            "model": model_key(s.model) if getattr(s, "model", None) else "",
            "session_id": getattr(getattr(s, "sessions", None), "session_id", ""),
            "url": self.url,
            "ws_url": self.ws_url,
            "sse_clients": sse_count,
            "ws_clients": ws_count,
            "panels": len(self.panels.list()),
        }

    def _write_manifest(self) -> None:
        agent = getattr(self.session, "agent_dir", None)
        if not agent or not self.server:
            return
        bdir = Path(agent) / "bridges"
        bdir.mkdir(parents=True, exist_ok=True)
        path = bdir / f"{os.getpid()}.json"
        data = {
            "pid": os.getpid(),
            "host": self.host,
            "port": self.server.server_address[1],
            "url": self.url,
            "ws_url": self.ws_url,
            "token": self.token,
            "cwd": getattr(self.session, "cwd", ""),
            "profile": getattr(self.session, "profile", {}).get("name", ""),
            "session_id": getattr(getattr(self.session, "sessions", None), "session_id", ""),
            "started_at": time.time(),
        }
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self._manifest_path = path

    def _serve_ws(self, handler: Any) -> None:
        key = handler.headers.get("Sec-WebSocket-Key") or ""
        if not key:
            handler._send(400, b"Missing Sec-WebSocket-Key", "text/plain; charset=utf-8")
            return
        accept = ws_accept_key(key)
        handler.send_response(101, "Switching Protocols")
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept", accept)
        handler.end_headers()
        handler.close_connection = True

        sock = handler.connection
        send_lock = threading.Lock()
        q = self.hub.join()
        with self._ws_clients_lock:
            self._ws_sockets.append(sock)

        def send_json(obj: Any) -> None:
            raw = ws_encode_frame(json.dumps(obj).encode("utf-8"), 0x1)
            with send_lock:
                sock.sendall(raw)

        # Send initial state snapshot
        from . import web
        try:
            send_json({"type": "hello", "info": self.info(), "state": web.state(self.session), "panels": self.panels.list()})
        except Exception:
            pass

        reader_done = threading.Event()

        def writer_loop() -> None:
            while not self._ws_stop.is_set() and not reader_done.is_set():
                try:
                    ev = q.get(timeout=0.5)
                    send_json(ev)
                except queue.Empty:
                    continue
                except OSError:
                    break

        wt = threading.Thread(target=writer_loop, daemon=True, name="omni-ws-writer")
        wt.start()
        try:
            while not self._ws_stop.is_set():
                opcode, payload = ws_read_frame(sock)
                if opcode == 0x8:  # close
                    with send_lock:
                        try:
                            sock.sendall(ws_encode_frame(b"", 0x8))
                        except OSError:
                            pass
                    break
                if opcode == 0x9:  # ping -> pong
                    with send_lock:
                        sock.sendall(ws_encode_frame(payload, 0xA))
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except ValueError:
                    send_json({"type": "rpc_error", "error": "invalid JSON"})
                    continue
                if not isinstance(msg, dict):
                    continue
                reply = self._handle_ws_message(msg)
                if reply is not None:
                    send_json(reply)
        except (EOFError, OSError, ValueError):
            pass
        finally:
            reader_done.set()
            self.hub.leave(q)
            with self._ws_clients_lock:
                if sock in self._ws_sockets:
                    self._ws_sockets.remove(sock)

    def _handle_ws_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        mid = msg.get("id")
        method = str(msg.get("method") or msg.get("type") or "").strip()
        params = msg.get("params") if isinstance(msg.get("params"), dict) else msg
        from . import web_studio
        try:
            if method == "ping":
                res: Any = {"pong": True, "ts": time.time()}
            elif method == "state":
                res = web_studio.studio_overview(self.session, panels=self.panels)
            elif method == "prompt":
                res = self.app.submit(str(params.get("text") or ""), params.get("images"))
            elif method == "command":
                text = str(params.get("command") or params.get("text") or "").strip()
                if text and not text.startswith("/"):
                    text = "/" + text
                res = self.app.submit(text)
            elif method == "abort":
                self.session.abort()
                res = {"ok": True}
            elif method == "answer":
                res = {"ok": self.hub.answer(str(params.get("id") or ""), params.get("value"))}
            elif method == "register_panel":
                res = self.panels.register(dict(params))
            elif method == "unregister_panel":
                res = {"ok": self.panels.unregister(str(params.get("panel_id") or params.get("id") or ""))}
            elif method == "panel_action":
                res = self.panels.dispatch_action(str(params.get("panel_id") or params.get("id") or ""),
                                                  dict(params.get("action") or {}))
            elif method == "toggle_capability":
                res = web_studio.toggle_capability(self.session, str(params.get("capability") or params.get("id") or ""),
                                                   params.get("enabled"), bool(params.get("per_profile", False)))
            elif method == "switch_model":
                res = self.app.choose_model(str(params.get("key") or params.get("model") or ""))
            elif method == "switch_profile":
                res = web_studio.switch_profile(self.session, str(params.get("name") or ""))
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method: {method}"}}
            return {"jsonrpc": "2.0", "id": mid, "result": res} if mid is not None else {"type": "rpc_result", "method": method, "result": res}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}}

    def stop(self) -> None:
        self._ws_stop.set()
        with self._ws_clients_lock:
            socks = list(self._ws_sockets)
        for sock in socks:
            try:
                sock.close()
            except OSError:
                pass
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        if self._manifest_path is not None:
            self._manifest_path.unlink(missing_ok=True)
            self._manifest_path = None
        if self._wrapped_ui:
            self.session.ui = self._orig_ui
            self._wrapped_ui = False


def get_bridge(session: Any) -> Optional[ConsoleBridgeServer]:
    return getattr(session, "_console_bridge", None)


def attach_session(session: Any, *, host: str = "127.0.0.1", port: int = 0, open_browser: bool = False) -> ConsoleBridgeServer:
    existing = get_bridge(session)
    if existing is not None and existing.server is not None:
        if open_browser and existing.url:
            try:
                webbrowser.open(existing.url)
            except Exception:
                pass
        return existing
    bridge = ConsoleBridgeServer(session, host=host, port=port).start()
    session._console_bridge = bridge
    if open_browser and bridge.url:
        try:
            webbrowser.open(bridge.url)
        except Exception:
            pass
    return bridge
