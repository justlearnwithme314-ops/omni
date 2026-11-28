"""Non-interactive modes: print (-p), json (--mode json), rpc (--mode rpc). Same session machinery as the TUI."""
from __future__ import annotations

import json
import queue
import sys
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

from .agent import AgentSession, SessionOptions, text_of
from .ai import THINKING_LEVELS, model_key
from .commands import export_html, last_assistant_text
from .session import now_ms

RPC_COMMANDS = (
    "prompt",
    "steer",
    "follow_up",
    "abort",
    "abort_retry",
    "abort_bash",
    "clear_queue",
    "new_session",
    "get_state",
    "get_messages",
    "set_model",
    "cycle_model",
    "get_available_models",
    "set_thinking_level",
    "cycle_thinking_level",
    "get_available_thinking_levels",
    "set_steering_mode",
    "set_follow_up_mode",
    "compact",
    "set_auto_compaction",
    "set_auto_retry",
    "bash",
    "get_session_stats",
    "export_html",
    "switch_session",
    "fork",
    "clone",
    "get_fork_messages",
    "get_entries",
    "get_tree",
    "get_commands",
    "set_session_name",
    "get_last_assistant_text",
)


class HeadlessUI:
    """ctx.ui for modes without a terminal UI (hasUI = false): dialogs resolve to their 'cancel' value."""
    has_ui = False
    width, height = 100, 30

    def __init__(self, emit=None):
        self.emit = emit

    def __getattr__(self, name: str):
        if name.startswith("ext_"):
            def fn(**kw: Any) -> Any:
                if self.emit and name in ("ext_notify", "ext_setStatus", "ext_setWidget", "ext_setTitle"):
                    self.emit({"type": "extension_ui_request", "method": name[4:], **kw})
                return False if name == "ext_confirm" else None
            return fn
        raise AttributeError(name)


class RpcUI(HeadlessUI):
    """Bidirectional RPC UI bridge correlating `extension_ui_request` with `extension_ui_response` by `id`."""

    has_ui = True
    _DIALOG_METHODS = {"ext_select", "ext_confirm", "ext_input", "ext_editor"}

    def __init__(self, emit: Optional[Callable[[Dict[str, Any]], None]] = None, timeout: float = 300.0):
        super().__init__(emit=emit)
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._pending: Dict[str, Dict[str, Any]] = {}

    def handle_response(self, msg: Dict[str, Any]) -> bool:
        """Correlate an incoming `extension_ui_response` payload by `id`. Returns True if a waiter matched."""
        rid = str(msg.get("id") or "")
        with self._lock:
            slot = self._pending.get(rid)
        if slot is None:
            return False
        slot["response"] = msg
        slot["event"].set()
        return True

    def cancel_all(self) -> None:
        with self._lock:
            slots = list(self._pending.values())
        for slot in slots:
            slot["response"] = {"cancelled": True}
            slot["event"].set()

    def _ask_dialog(self, method: str, **kw: Any) -> Any:
        if self.emit is None:
            return False if method == "confirm" else None
        rid = uuid.uuid4().hex[:12]
        slot: Dict[str, Any] = {"event": threading.Event(), "response": None}
        with self._lock:
            self._pending[rid] = slot
        try:
            self.emit({"type": "extension_ui_request", "id": rid, "method": method, **kw})
            if not slot["event"].wait(self.timeout):
                return False if method == "confirm" else None
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        resp = slot["response"] or {}
        if resp.get("cancelled"):
            return False if method == "confirm" else None
        if method == "confirm":
            return bool(resp.get("confirmed", resp.get("value", False)))
        if method == "select":
            if "value" in resp:
                return resp["value"]
            opts = kw.get("options") or []
            if "index" in resp and isinstance(opts, list):
                try:
                    idx = int(resp["index"])
                    if 0 <= idx < len(opts):
                        return opts[idx]
                except (TypeError, ValueError):
                    pass
            return None
        return resp.get("value")

    def __getattr__(self, name: str):
        if name in self._DIALOG_METHODS:
            method = name[4:]
            return lambda **kw: self._ask_dialog(method, **kw)
        if name.startswith("ext_"):
            def fn(**kw: Any) -> Any:
                if self.emit:
                    self.emit({"type": "extension_ui_request", "id": uuid.uuid4().hex[:12], "method": name[4:], **kw})
                return None
            return fn
        raise AttributeError(name)


_STDOUT_LOCK = threading.Lock()


def _write(obj: Dict[str, Any], stream: Any = None) -> None:
    out = stream if stream is not None else sys.stdout
    line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
    with _STDOUT_LOCK:
        out.write(line)
        out.flush()


def run_print(opts: SessionOptions, messages: List[str], json_mode: bool = False) -> int:
    s = AgentSession(opts, ui=HeadlessUI(_write if json_mode else None))
    s.start()
    if json_mode:
        s.subscribe(lambda ev: _write(ev) if ev.get("type") != "message_update" else _write(
            {"type": "message_update", "assistantMessageEvent": ev.get("assistantMessageEvent")}))
    for d in s.diagnostics:
        print(f"warning: {d}", file=sys.stderr)
    code = 0
    try:
        for m in messages:
            s.prompt(m, source="print")
        if not json_mode:
            last = None
            for e in reversed(s.sessions.get_branch()):
                if e["type"] == "message" and e["message"].get("role") == "assistant":
                    last = e["message"]
                    break
            if last and last.get("stopReason") == "error":
                print(f"Error: {last.get('errorMessage')}", file=sys.stderr)
                code = 1
            else:
                print(last_assistant_text(s))
    finally:
        s.shutdown("quit")
    return code


def run_rpc(opts: SessionOptions, stdin: Any = None, stdout: Any = None) -> int:
    """JSONL commands on stdin, responses + events on stdout (full 31+ command Pi RPC surface)."""
    in_stream = stdin if stdin is not None else sys.stdin
    emit = (lambda obj: _write(obj, stdout)) if stdout is not None else _write
    ui = RpcUI(emit=emit)
    s = AgentSession(opts, ui=ui)
    s.start()

    rpc_state = {"compacting": False, "retrying": False, "retry_aborted": False}

    def on_session_event(ev: Dict[str, Any]) -> None:
        et = ev.get("type")
        if et in ("compaction_start", "auto_compaction_start"):
            rpc_state["compacting"] = True
        elif et == "compaction_end":
            rpc_state["compacting"] = False
        elif et == "auto_retry_start":
            rpc_state["retrying"] = True
            rpc_state["retry_aborted"] = False
        elif et == "auto_retry_end":
            rpc_state["retrying"] = False
        emit(ev)

    s.subscribe(on_session_event)

    def respond(cmd: Dict[str, Any], success: bool = True, data: Any = None, error: Optional[str] = None) -> None:
        r: Dict[str, Any] = {"type": "response", "command": cmd.get("type"), "success": success}
        if cmd.get("id") is not None:
            r["id"] = cmd["id"]
        if data is not None:
            r["data"] = data
        if error:
            r["error"] = error
        emit(r)

    def state() -> Dict[str, Any]:
        return {
            "model": s.model,
            "thinkingLevel": s.thinking_level,
            "isStreaming": s.is_streaming,
            "isCompacting": bool(rpc_state["compacting"]),
            "autoCompactionEnabled": bool((s.settings.get("compaction") or {}).get("enabled", True)),
            "autoRetryEnabled": bool((s.settings.get("retry") or {}).get("enabled", True)),
            "sessionFile": str(s.sessions.file) if s.sessions.file else None,
            "sessionId": s.sessions.session_id,
            "sessionName": s.sessions.session_name(),
            "messageCount": len(s.sessions.entries),
            "pendingMessageCount": len(s.steer_queue) + len(s.follow_queue),
            "steeringMode": s.settings.get("steeringMode"),
            "followUpMode": s.settings.get("followUpMode"),
        }

    def enqueue_message(kind: str, text: str, images: Optional[List[Dict[str, Any]]] = None) -> None:
        if not images:
            (s.follow_up if kind == "followUp" else s.steer)(text)
            return
        expanded = s.expand_input(text)
        content: Any = [{"type": "text", "text": expanded}] + list(images) if expanded else list(images)
        with s._lock:
            target = s.follow_queue if kind == "followUp" else s.steer_queue
            target.append({"role": "user", "content": content, "timestamp": now_ms()})
        s._notify({"type": "queue_update", "steering": len(s.steer_queue), "followUp": len(s.follow_queue)})

    cmd_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()

    def reader_loop() -> None:
        try:
            for line in in_stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    cmd = json.loads(line)
                except json.JSONDecodeError as e:
                    emit({"type": "response", "success": False, "error": f"invalid JSON: {e}"})
                    continue
                if not isinstance(cmd, dict):
                    emit({"type": "response", "success": False, "error": "command must be a JSON object"})
                    continue
                ctype = cmd.get("type")
                if ctype == "extension_ui_response":
                    ui.handle_response(cmd)
                    continue
                if ctype == "abort_bash":
                    s.abort()
                elif ctype == "abort_retry":
                    rpc_state["retry_aborted"] = True
                    if rpc_state["retrying"]:
                        s.abort()
                cmd_queue.put(cmd)
        finally:
            cmd_queue.put(None)

    reader = threading.Thread(target=reader_loop, daemon=True, name="omni-rpc-stdin")
    reader.start()

    while True:
        cmd = cmd_queue.get()
        if cmd is None:
            break
        t = cmd.get("type")
        try:
            if t == "prompt":
                if s.is_streaming:
                    behavior = "followUp" if cmd.get("streamingBehavior") == "followUp" else "steer"
                    enqueue_message(behavior, cmd.get("message", ""), cmd.get("images"))
                    respond(cmd, data={"disposition": "queued"})
                else:
                    threading.Thread(target=s.prompt, args=(cmd.get("message", ""), cmd.get("images"), "rpc"), daemon=True).start()
                    respond(cmd, data={"disposition": "started"})
            elif t == "steer":
                enqueue_message("steer", cmd.get("message", ""), cmd.get("images"))
                respond(cmd, data={"disposition": "queued"})
            elif t == "follow_up":
                enqueue_message("followUp", cmd.get("message", ""), cmd.get("images"))
                respond(cmd, data={"disposition": "queued"})
            elif t == "abort":
                s.abort()
                respond(cmd)
            elif t == "abort_retry":
                rpc_state["retry_aborted"] = True
                was_retrying = bool(rpc_state["retrying"])
                if was_retrying:
                    s.abort()
                rpc_state["retrying"] = False
                respond(cmd, data={"aborted": was_retrying})
            elif t == "abort_bash":
                was_running = s.signal is not None
                s.abort()
                respond(cmd, data={"aborted": was_running})
            elif t == "clear_queue":
                with s._lock:
                    steering = [text_of(m["content"]) for m in s.steer_queue]
                    follow_up = [text_of(m["content"]) for m in s.follow_queue]
                messages = s.dequeue_all()
                respond(cmd, data={"steering": steering, "followUp": follow_up, "messages": messages})
            elif t == "new_session":
                parent = cmd.get("parentSession")
                if parent:
                    ok = s._replace_session("new", lambda: s.sessions.new_session(parent_session=parent))
                else:
                    ok = s.new_session()
                respond(cmd, data={
                    "cancelled": not ok,
                    "sessionId": s.sessions.session_id,
                    "parentSession": s.sessions.header.get("parentSession"),
                })
            elif t == "get_state":
                respond(cmd, data=state())
            elif t == "get_messages":
                respond(cmd, data={"messages": s.sessions.build_context()["messages"]})
            elif t == "set_model":
                m = s.registry.resolve(f"{cmd.get('provider')}/{cmd.get('modelId')}")
                if m:
                    s.set_model(m)
                    respond(cmd, data=m)
                else:
                    respond(cmd, False, error="model not found")
            elif t == "cycle_model":
                m = s.cycle_model(1)
                respond(cmd, data={
                    "model": m,
                    "thinkingLevel": s.thinking_level,
                    "isScoped": bool(s.scoped_models),
                })
            elif t == "get_available_models":
                respond(cmd, data={"models": [m for m in s.registry.all() if s.auth.has_auth(m["provider"])]})
            elif t == "set_thinking_level":
                s.set_thinking_level(cmd.get("level", "medium"))
                respond(cmd)
            elif t == "cycle_thinking_level":
                respond(cmd, data={"level": s.cycle_thinking()})
            elif t == "get_available_thinking_levels":
                respond(cmd, data={"levels": THINKING_LEVELS if s.model and s.model.get("reasoning") else ["off"]})
            elif t in ("set_steering_mode", "set_follow_up_mode"):
                key = "steeringMode" if t == "set_steering_mode" else "followUpMode"
                s.settings.data[key] = cmd.get("mode", "one-at-a-time")
                respond(cmd)
            elif t == "compact":
                rpc_state["compacting"] = True
                try:
                    e = s.compact(cmd.get("customInstructions"))
                finally:
                    rpc_state["compacting"] = False
                respond(cmd, data=e)
            elif t == "set_auto_compaction":
                s.settings.data.setdefault("compaction", {})["enabled"] = bool(cmd.get("enabled"))
                respond(cmd)
            elif t == "set_auto_retry":
                s.settings.data.setdefault("retry", {})["enabled"] = bool(cmd.get("enabled"))
                respond(cmd)
            elif t == "bash":
                respond(cmd, data=s.user_bash(cmd.get("command", ""), bool(cmd.get("excludeFromContext"))))
            elif t == "get_session_stats":
                respond(cmd, data={**s.totals(), "contextUsage": s.context_usage()})
            elif t == "export_html":
                path = cmd.get("outputPath") or f"pi-session-{s.sessions.session_id[:8]}.html"
                export_html(s, path)
                respond(cmd, data={"path": path})
            elif t == "switch_session":
                respond(cmd, data={"cancelled": not s.resume(cmd["sessionPath"])})
            elif t == "fork":
                entry_id = cmd["entryId"]
                entry = s.sessions.get_entry(entry_id)
                fork_text = text_of(entry["message"].get("content")) if entry and entry.get("type") == "message" else ""
                cancelled = not s.fork(entry_id)
                respond(cmd, data={"text": fork_text, "cancelled": cancelled})
            elif t == "clone":
                cancelled = not s.clone()
                respond(cmd, data={
                    "cancelled": cancelled,
                    "sessionId": s.sessions.session_id,
                    "sessionFile": str(s.sessions.file) if s.sessions.file else None,
                })
            elif t == "get_fork_messages":
                msgs = [
                    {
                        "entryId": e["id"],
                        "text": text_of(e["message"].get("content")),
                        "timestamp": e.get("timestamp"),
                    }
                    for e in s.sessions.get_branch()
                    if e.get("type") == "message" and e["message"].get("role") == "user"
                ]
                respond(cmd, data={"messages": msgs})
            elif t == "get_entries":
                entries = list(s.sessions.get_branch()) if cmd.get("branchOnly") else list(s.sessions.entries)
                respond(cmd, data={"entries": entries})
            elif t == "get_tree":
                respond(cmd, data={"tree": s.sessions.tree_rows(), "leafId": s.sessions.leaf_id})
            elif t == "get_commands":
                from .command_sources import CommandSources
                respond(cmd, data={"commands": [
                    {"name": e.name, "description": e.description, "source": e.kind, "qualified": e.qualified,
                     "origin": e.origin, "path": e.path}
                    for e in CommandSources(s, include_builtins=False).entries()]})
            elif t == "set_session_name":
                s.set_session_name(cmd.get("name", ""))
                respond(cmd)
            elif t == "get_last_assistant_text":
                respond(cmd, data={"text": last_assistant_text(s)})
            else:
                respond(cmd, False, error=f"unknown command: {t}")
        except Exception as e:
            respond(cmd, False, error=f"{type(e).__name__}: {e}")
    ui.cancel_all()
    s.wait_for_idle(300)
    reader.join(timeout=1.0)
    s.shutdown("quit")
    return 0
