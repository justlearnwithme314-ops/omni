"""`omni web`: the agent in a browser tab (Hermes' dashboard, OpenClaw's control UI).

    omni web [--port N] [--profile NAME] [--model PATTERN] [--no-open]

Starts a small web server on this machine only (127.0.0.1) and opens a chat page: streamed answers, tool calls
with their results folded away, slash commands (`/model`, `/capabilities`, `/board` ... type `/` for the list),
pickers and confirmations as dialogs, an interrupt button, and the same sessions, profiles, memory and tools as the
terminal. The header has a session list (switch to an earlier conversation of this folder, or start a new one) and
a model picker listing the models you are signed in to. Images can be pasted or dropped into the message box
(at most 6 per message, 8 MB each) for models that accept them. The page address carries a random access key; without it every request is refused, so other programs
and other users of the machine cannot drive your agent. It is one page with no external scripts or fonts.

It is meant for one person on their own machine. To reach it from elsewhere, forward the port through SSH or a
VPN rather than binding it to a public address; `--host` exists for that case and prints a warning.
"""
from __future__ import annotations

import http.server
import json
import queue
import secrets
import threading
import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

MAX_BODY = 60_000_000          # room for a few images
MAX_IMAGES, MAX_IMAGE_BYTES = 6, 8_000_000
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
ASK_TIMEOUT = 300.0


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


class Hub:
    """Fans session events out to every open page, and carries dialog questions to the page and answers back."""

    def __init__(self) -> None:
        self.clients: List["queue.Queue[Dict[str, Any]]"] = []
        self.lock = threading.Lock()
        self.pending: Dict[str, Dict[str, Any]] = {}

    def publish(self, ev: Dict[str, Any]) -> None:
        with self.lock:
            for q in self.clients:
                q.put(ev)

    def join(self) -> "queue.Queue[Dict[str, Any]]":
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        with self.lock:
            self.clients.append(q)
        return q

    def leave(self, q: "queue.Queue[Dict[str, Any]]") -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def ask(self, kind: str, title: str, **extra: Any) -> Any:
        """Show a dialog in the page and wait for the answer; None when nobody answers (no page open, timeout)."""
        with self.lock:
            if not self.clients:
                return None
        qid = secrets.token_hex(6)
        entry = {"event": threading.Event(), "answer": None}
        self.pending[qid] = entry
        self.publish({"type": "ask", "id": qid, "kind": kind, "title": title, **extra})
        entry["event"].wait(ASK_TIMEOUT)
        self.pending.pop(qid, None)
        self.publish({"type": "ask_done", "id": qid})
        return entry["answer"]

    def answer(self, qid: str, value: Any) -> bool:
        entry = self.pending.get(qid)
        if entry is None:
            return False
        entry["answer"] = value
        entry["event"].set()
        return True


class WebPort:
    """What slash commands talk to (the terminal app's counterpart): notices, lists, pickers, confirmations."""

    def __init__(self, hub: Hub):
        self.hub = hub

    def notify(self, text: str, level: str = "info") -> None:
        self.hub.publish({"type": "notice", "level": level, "message": str(text)})

    def show(self, title: str, lines: List[str]) -> None:
        self.hub.publish({"type": "panel", "title": str(title), "text": "\n".join(str(x) for x in lines)})

    def select(self, title: str, options: List[str], initial: Optional[int] = None) -> Optional[int]:
        r = self.hub.ask("select", str(title), options=[str(o) for o in options], initial=initial)
        return r if isinstance(r, int) and 0 <= r < len(options) else None

    def confirm(self, title: str, message: str = "") -> bool:
        return self.hub.ask("confirm", str(title), message=str(message)) is True

    def input(self, title: str, placeholder: str = "", prefill: str = "", secret: bool = False) -> Optional[str]:
        r = self.hub.ask("input", str(title), placeholder=placeholder, prefill=prefill, secret=bool(secret))
        return r if isinstance(r, str) else None

    def reset_transcript(self) -> None:
        self.hub.publish({"type": "reset"})

    def set_editor_text(self, text: str) -> None:
        self.hub.publish({"type": "editor", "text": str(text)})

    def copy(self, text: str) -> None:
        self.hub.publish({"type": "copy", "text": str(text)})

    def __getattr__(self, name: str) -> Callable[..., None]:      # apply_theme, quit, screen_dump: nothing to do in a page
        return lambda *a, **k: None


class WebUI:
    """The session's UI object: permission questions and extension dialogs go to the page."""
    has_ui = True
    width, height = 100, 30

    def __init__(self, hub: Hub):
        self.hub = hub
        self.port = WebPort(hub)

    def select(self, title: str, options: List[str], initial: Optional[int] = None) -> Optional[int]:
        return self.port.select(title, options, initial)

    def confirm(self, title: str, message: str = "") -> bool:
        return self.port.confirm(title, message)

    def input(self, title: str, placeholder: str = "", prefill: str = "", secret: bool = False) -> Optional[str]:
        return self.port.input(title, placeholder, prefill, secret)

    def notify(self, text: str, level: str = "info") -> None:
        self.port.notify(text, level)

    def confirm_trust(self, cwd: str) -> Optional[bool]:
        return None

    # what the agent loop, capabilities and extensions call
    def ext_select(self, title: str = "", options: Optional[List[str]] = None, opts: Any = None, **_: Any) -> Optional[str]:
        items = [str(o) for o in options or []]
        i = self.port.select(title, items)
        return items[i] if i is not None else None

    def ext_confirm(self, title: str = "", message: str = "", opts: Any = None, **_: Any) -> bool:
        return self.port.confirm(title, message)

    def ext_input(self, title: str = "", placeholder: str = "", opts: Any = None, **_: Any) -> Optional[str]:
        return self.port.input(title, placeholder or "")

    def ext_editor(self, title: str = "", prefill: str = "", **_: Any) -> Optional[str]:
        return self.port.input(title, "", prefill or "")

    def ext_notify(self, message: str = "", type: str = "info", **_: Any) -> None:
        self.port.notify(message, {"warning": "warning", "error": "error"}.get(type, "info"))

    def ext_pasteToEditor(self, text: str = "", **_: Any) -> None:
        self.port.set_editor_text(text)

    def __getattr__(self, name: str) -> Callable[..., None]:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **k: None


def clean_images(images: Any) -> List[Dict[str, Any]]:
    """Images from the page as the session takes them; raises ValueError with a message for the user."""
    import base64
    import binascii
    if not images:
        return []
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        raise ValueError(f"at most {MAX_IMAGES} images per message")
    out = []
    for img in images:
        if not isinstance(img, dict) or img.get("mimeType") not in IMAGE_TYPES or not isinstance(img.get("data"), str):
            raise ValueError("images must be PNG, JPEG, GIF or WebP")
        try:
            size = len(base64.b64decode(img["data"], validate=True))
        except (binascii.Error, ValueError):
            raise ValueError("an image could not be read") from None
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"an image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB")
        out.append({"type": "image", "data": img["data"], "mimeType": img["mimeType"]})
    return out


def history(session: Any) -> List[Dict[str, Any]]:
    """The current branch as the page shows it."""
    rows: List[Dict[str, Any]] = []
    for e in session.sessions.get_branch():
        if e.get("type") != "message":
            continue
        m = e["message"]
        role = m.get("role")
        if role == "user":
            c = m.get("content")
            pics = sum(1 for b in c if isinstance(b, dict) and b.get("type") == "image") if isinstance(c, list) else 0
            rows.append({"type": "user", "text": _text(c), "images": pics})
        elif role == "assistant":
            text = _text(m.get("content"))
            if text:
                rows.append({"type": "assistant", "text": text})
            for b in m.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "toolCall":
                    rows.append({"type": "tool_start", "id": b.get("id"), "name": b.get("name"), "args": b.get("arguments") or {}})
            if m.get("stopReason") == "error":
                rows.append({"type": "notice", "level": "error", "message": m.get("errorMessage") or "error"})
        elif role == "toolResult":
            rows.append({"type": "tool_end", "id": m.get("toolCallId"), "name": m.get("toolName"), "ok": not m.get("isError"),
                         "text": _text(m.get("content"))[:20_000]})
    return rows


def state(session: Any) -> Dict[str, Any]:
    from .ai import model_key
    u = session.context_usage()
    return {"model": model_key(session.model) if session.model else "", "profile": session.profile.get("name", ""),
            "cwd": session.cwd, "busy": bool(session.is_streaming), "name": session.sessions.session_name() or "",
            "context": {"tokens": u.get("tokens"), "window": u.get("contextWindow"), "percent": u.get("percent")},
            "thinking": session.thinking_level}


def translate(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A session event -> the smaller event the page understands (None: not shown)."""
    t = ev.get("type")
    if t == "message_update":
        d = ev.get("assistantMessageEvent") or {}
        if d.get("type") == "text_delta":
            return {"type": "delta", "text": d.get("delta", "")}
        if d.get("type") == "thinking_delta":
            return {"type": "thinking", "text": d.get("delta", "")}
        return None
    if t == "message_end":
        m = ev.get("message") or {}
        if m.get("role") == "assistant":
            return {"type": "message_end", "error": m.get("errorMessage") if m.get("stopReason") == "error" else None}
        return None
    if t == "tool_execution_start":
        return {"type": "tool_start", "id": ev.get("toolCallId"), "name": ev.get("toolName"), "args": ev.get("args") or {}}
    if t == "tool_execution_end":
        return {"type": "tool_end", "id": ev.get("toolCallId"), "name": ev.get("toolName"), "ok": not ev.get("isError"),
                "text": _text((ev.get("result") or {}).get("content"))[:20_000]}
    if t == "agent_end":
        return {"type": "done"}
    if t == "notice":
        return {"type": "notice", "level": ev.get("level", "info"), "message": str(ev.get("message", ""))}
    if t in ("auto_retry_start", "queue_update", "session_info_changed", "model_select"):
        return {"type": "state"}
    return None


class WebApp:
    def __init__(self, session: Any, hub: Hub, token: str, panels: Any = None):
        from .commands import Commands
        from .console_bridge import PanelRegistry
        self.session, self.hub, self.token = session, hub, token
        self.panels = panels if panels is not None else PanelRegistry(hub)
        self.commands = Commands(session, WebPort(hub))
        self.worker_lock = threading.Lock()
        session.subscribe(self._on_event)

    def _on_event(self, ev: Dict[str, Any]) -> None:
        out = translate(ev)
        if out is not None:
            self.hub.publish(out)

    def submit(self, text: str, images: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        text = text.strip()
        try:
            images = clean_images(images)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if not text and not images:
            return {"ok": False, "error": "empty message"}
        s = self.session
        if images and (text.startswith("/") or s.is_streaming):
            return {"ok": False, "error": "images can only be sent with a new message, not with a command or while the agent works"}
        if images and s.model and "image" not in (s.model.get("input") or ["text"]):
            return {"ok": False, "error": f"{s.model.get('id')} does not accept images; pick another model"}
        if text.startswith("/"):
            name, _, args = text[1:].partition(" ")

            def run_command() -> None:
                try:
                    if not self.commands.run(name, args.strip()):
                        self._prompt(text)          # an extension command, prompt template or skill
                except Exception as e:
                    self.hub.publish({"type": "notice", "level": "error", "message": f"/{name} failed: {type(e).__name__}: {e}"})
                self.hub.publish({"type": "state"})
            threading.Thread(target=run_command, daemon=True, name="omni-web-command").start()
            return {"ok": True, "kind": "command"}
        if s.is_streaming:
            s.steer(text)
            self.hub.publish({"type": "user", "text": text, "steer": True})
            return {"ok": True, "kind": "steer"}
        threading.Thread(target=self._prompt, args=(text, images), daemon=True, name="omni-web-prompt").start()
        return {"ok": True, "kind": "prompt"}

    def _prompt(self, text: str, images: Optional[List[Dict[str, Any]]] = None) -> None:
        with self.worker_lock:
            self.hub.publish({"type": "user", "text": text, "images": len(images or [])})
            try:
                self.session.prompt(text, images=images or None)
            except Exception as e:
                self.hub.publish({"type": "notice", "level": "error", "message": f"{type(e).__name__}: {e}"})
            self.hub.publish({"type": "done"})
            self.hub.publish({"type": "state"})

    def sessions(self) -> List[Dict[str, Any]]:
        from .session import SessionManager
        current = str(self.session.sessions.file or "")
        rows = SessionManager.list_sessions(self.session.sessions.session_dir)[:100]
        return [{"path": r["path"], "name": r.get("name") or "", "first": r.get("firstMessage") or "", "messages": r.get("messageCount", 0),
                 "mtime": r.get("mtime"), "current": r["path"] == current}
                for r in rows if r.get("messageCount") or r["path"] == current]     # skip conversations that never started

    def switch_session(self, action: str, path: str = "") -> Dict[str, Any]:
        s = self.session
        deadline = time.time() + 3                 # "done" reaches the page a moment before the turn has settled
        while s.is_streaming and time.time() < deadline:
            time.sleep(0.05)
        if s.is_streaming:
            return {"ok": False, "error": "the agent is working; stop it first"}
        if action == "new":
            ok = s.new_session()
        elif action == "resume":
            known = {r["path"] for r in self.sessions()}
            if path not in known:                  # only this folder's own sessions, never an arbitrary file
                return {"ok": False, "error": "no such session in this folder"}
            ok = s.resume(path)
        else:
            return {"ok": False, "error": "action must be new or resume"}
        if ok:
            self.hub.publish({"type": "reset"})
        return {"ok": bool(ok)}

    def models(self, refresh: bool = False, provider: Optional[str] = None) -> Dict[str, Any]:
        from .ai import model_key
        s, signed = self.session, {}
        if refresh and hasattr(s, "refresh_models"):
            s.refresh_models(providers=[provider] if provider else None, force=True)
        rows = []
        for m in s.registry.all():
            prov = m["provider"]
            if prov not in signed:
                try:
                    signed[prov] = bool(s.auth.get_api_key(prov))
                except Exception:
                    signed[prov] = False
            if signed[prov]:
                rows.append({"key": model_key(m), "name": m.get("name") or m["id"], "provider": prov,
                             "images": "image" in (m.get("input") or ["text"]), "reasoning": bool(m.get("reasoning"))})
        return {"current": model_key(s.model) if s.model else "", "models": rows}

    def choose_model(self, key: str) -> Dict[str, Any]:
        provider, _, mid = str(key).partition("/")
        m = self.session.registry.find(provider, mid)
        if m is None or not self.session.auth.get_api_key(provider):
            return {"ok": False, "error": f"unknown model, or not signed in: {key}"}
        self.session.set_model(m)
        self.hub.publish({"type": "state"})
        return {"ok": True}

    def command_list(self) -> List[Dict[str, str]]:
        try:
            return [{"name": c["name"], "description": c.get("description") or ""} for c in self.commands.all_commands()]
        except Exception:
            return []


def make_handler(app: WebApp, bridge: Any = None) -> type:
    from . import web_studio as studio

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a: Any) -> None:
            pass

        def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: Any) -> None:
            self._send(status, json.dumps(obj).encode("utf-8"))

        def _allowed(self, query: Dict[str, List[str]]) -> bool:
            given = self.headers.get("X-Omni-Key") or (query.get("k") or [""])[0]
            # the Host check stops a web page elsewhere from reaching this server through a rebound DNS name
            host = (self.headers.get("Host") or "").split(":")[0]
            return secrets.compare_digest(given, app.token) and host in ("127.0.0.1", "localhost", "[::1]", app_host(self))

        def _drain_body(self) -> None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if 0 < n <= MAX_BODY:
                    self.rfile.read(n)
            except Exception:
                pass

        def do_GET(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/health":
                return self._json(200, {"status": "ok", "app": "omni-web"})
            if not self._allowed(q):
                return self._send(403, b"Forbidden: open the address printed by `omni web`, including its key.", "text/plain; charset=utf-8")
            if u.path == "/":
                return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if u.path == "/api/state":
                return self._json(200, {**state(app.session), "history": history(app.session), "commands": app.command_list()})
            if u.path == "/api/events":
                return self._events()
            if u.path == "/api/sessions":
                return self._json(200, {"sessions": app.sessions()})
            if u.path == "/api/models":
                ref = (q.get("refresh") or [""])[0] in ("1", "true", "yes")
                prov = (q.get("provider") or [None])[0]
                return self._json(200, app.models(refresh=ref, provider=prov))
            if u.path == "/api/bridge/panels":
                return self._json(200, {"panels": app.panels.list()})
            try:
                if u.path == "/api/studio/overview":
                    return self._json(200, studio.studio_overview(app.session, app.panels, bridge))
                if u.path == "/api/studio/files":
                    return self._json(200, studio.list_workspace_files(app.session.cwd, (q.get("path") or [""])[0]))
                if u.path == "/api/studio/file":
                    return self._json(200, studio.read_workspace_file(app.session.cwd, (q.get("path") or [""])[0]))
                if u.path == "/api/studio/diff":
                    return self._json(200, studio.git_diff_summary(app.session.cwd))
                if u.path == "/api/studio/tree":
                    return self._json(200, studio.session_tree(app.session))
                if u.path == "/api/studio/telemetry":
                    return self._json(200, studio.telemetry_snapshot(app.session, app.panels))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            self._json(404, {"error": "not found"})

        def _events(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            q = app.hub.join()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15)
                        if ev.get("type") == "state":
                            ev = {"type": "state", **state(app.session)}
                        data = f"data: {json.dumps(ev)}\n\n".encode("utf-8")
                    except queue.Empty:
                        data = b": ping\n\n"
                    self.wfile.write(data)
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                app.hub.leave(q)
                self.close_connection = True

        def do_DELETE(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            if not self._allowed(parse_qs(u.query)):
                return self._json(403, {"error": "forbidden"})
            if u.path.startswith("/api/bridge/panels/"):
                pid = u.path[len("/api/bridge/panels/"):]
                return self._json(200, {"ok": app.panels.unregister(pid)})
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            if not self._allowed(parse_qs(u.query)):
                self._drain_body()
                return self._json(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._json(413, {"error": "too large"})
                data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if not isinstance(data, dict):
                    raise ValueError("body must be an object")
            except (ValueError, UnicodeDecodeError) as e:
                return self._json(400, {"error": f"bad JSON: {e}"})
            if u.path in ("/api/prompt", "/api/bridge/prompt"):
                r = app.submit(str(data.get("text") or ""), data.get("images"))
                return self._json(200 if r["ok"] else 400, r)
            if u.path == "/api/bridge/command":
                cmd_txt = str(data.get("command") or data.get("text") or "").strip()
                if cmd_txt and not cmd_txt.startswith("/"):
                    cmd_txt = "/" + cmd_txt
                r = app.submit(cmd_txt)
                return self._json(200 if r["ok"] else 400, r)
            if u.path == "/api/session":
                r = app.switch_session(str(data.get("action") or ""), str(data.get("path") or ""))
                return self._json(200 if r["ok"] else 400, r)
            if u.path == "/api/model":
                r = app.choose_model(str(data.get("key") or ""))
                return self._json(200 if r["ok"] else 400, r)
            if u.path in ("/api/abort", "/api/bridge/abort"):
                app.session.abort()
                return self._json(200, {"ok": True})
            if u.path in ("/api/answer", "/api/bridge/answer"):
                return self._json(200, {"ok": app.hub.answer(str(data.get("id") or ""), data.get("value"))})
            if u.path == "/api/bridge/panels":
                return self._json(200, {"ok": True, "panel": app.panels.register(data)})
            if u.path == "/api/bridge/panels/action":
                return self._json(200, app.panels.dispatch_action(str(data.get("id") or ""), data.get("action") or {}))
            try:
                if u.path == "/api/studio/capability":
                    r = studio.toggle_capability(app.session, str(data.get("id") or ""), data.get("enabled"),
                                                 bool(data.get("per_profile", False)))
                    app.hub.publish({"type": "state"})
                    return self._json(200, r)
                if u.path == "/api/studio/profile":
                    r = studio.switch_profile(app.session, str(data.get("name") or ""))
                    app.hub.publish({"type": "state"})
                    return self._json(200, r)
                if u.path == "/api/studio/compose":
                    r = studio.compose_custom_profile(app.session, data)
                    app.hub.publish({"type": "state"})
                    return self._json(200, r)
                if u.path == "/api/studio/thinking":
                    r = studio.set_thinking(app.session, str(data.get("level") or ""))
                    app.hub.publish({"type": "state"})
                    return self._json(200, r)
                if u.path == "/api/studio/fork":
                    r = studio.fork_session_entry(app.session, str(data.get("entry_id") or ""),
                                                  mode=str(data.get("mode") or "fork"))
                    app.hub.publish({"type": "reset"})
                    return self._json(200 if r.get("ok") else 400, r)
                if u.path == "/api/studio/install":
                    r = studio.install_from_studio(app.session, str(data.get("spec") or ""),
                                                   kind=str(data.get("kind") or "auto"), local=bool(data.get("local", False)))
                    app.hub.publish({"type": "state"})
                    return self._json(200, r)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)})
            self._json(404, {"error": "not found"})

    def app_host(handler: Any) -> str:
        return getattr(handler.server, "omni_host", "127.0.0.1")

    return Handler


def serve(session: Any, host: str = "127.0.0.1", port: int = 0, token: Optional[str] = None) -> Any:
    """Start the server for an already started session whose `ui` is a WebUI. Returns the server (`.url`, `.app`)."""
    hub = session.ui.hub if isinstance(getattr(session, "ui", None), WebUI) else Hub()
    token = token or secrets.token_urlsafe(18)
    app = WebApp(session, hub, token)
    server = http.server.ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    server.omni_host = host
    server.app = app
    server.token = token
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    server.url = f"http://{shown}:{server.server_address[1]}/?k={token}"
    threading.Thread(target=server.serve_forever, daemon=True, name="omni-web").start()
    return server


def cli(argv: List[str], make_session: Callable[..., Any]) -> int:
    """`make_session(profile, model, ui)` returns a started session."""
    host, port, profile, model, open_browser = "127.0.0.1", 8787, None, None, True
    attach_target: Optional[str] = None
    it = iter(argv)
    for a in it:
        try:
            if a == "--port":
                port = int(next(it))
            elif a == "--host":
                host = next(it)
            elif a == "--profile":
                profile = next(it)
            elif a == "--model":
                model = next(it)
            elif a == "--no-open":
                open_browser = False
            elif a == "--attach":
                attach_target = next(it)
            elif a == "--attach-latest":
                attach_target = "latest"
            elif a in ("-h", "--help"):
                print("usage: omni web [--port N] [--profile NAME] [--model PATTERN] [--no-open] [--host ADDRESS] [--attach PID|URL|latest]")
                return 0
            else:
                print(f"omni web: unknown option {a}")
                return 2
        except (StopIteration, ValueError):
            print(f"omni web: {a} needs a value")
            return 2
    if attach_target is not None:
        from . import resources as res
        from .console_bridge import list_active_bridges
        url = ""
        if attach_target.startswith(("http://", "https://")):
            url = attach_target
        else:
            rows = list_active_bridges(res.agent_dir())
            if attach_target == "latest" and rows:
                url = str(rows[0].get("url") or "")
            elif attach_target.isdigit():
                hit = next((r for r in rows if str(r.get("pid")) == attach_target), None)
                url = str(hit.get("url") or "") if hit else ""
            elif rows:
                url = str(rows[0].get("url") or "")
        if not url:
            print("No matching active console bridge found. Start one inside a session with `/web` or `/bridge start`.")
            return 1
        print(f"\n  Attached to Console Bridge: {url}\n", flush=True)
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return 0
    ui = WebUI(Hub())
    session = make_session(profile, model, ui)
    try:
        server = serve(session, host, port)
    except OSError as e:
        print(f"omni web: could not listen on {host}:{port}: {e}")
        return 1
    print(f"\n  Omni Studio is running at {server.url}\n  (the address includes your access key; do not share it)  ·  Ctrl+C to stop\n", flush=True)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("  Warning: listening beyond this machine over plain HTTP. Prefer an SSH tunnel or VPN.\n")
    if open_browser:
        try:
            webbrowser.open(server.url)
        except Exception:
            pass
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    server.shutdown()
    server.server_close()
    try:
        session.shutdown()
    except Exception:
        pass
    return 0


from .web_studio import STUDIO_PAGE as PAGE  # noqa: E402

