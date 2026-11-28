"""`console-bridge`: connect any running Omni terminal session to browser Studio or custom external GUIs."""
from __future__ import annotations

import json
import webbrowser
from typing import Any, Dict

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        from .. import console_bridge as cb
        action = str(p.get("action") or "register").lower()
        bridge = cb.get_bridge(session)
        if bridge is None:
            bridge = cb.attach_session(session)
        if action in ("register", "update"):
            panel = bridge.panels.register({
                "id": p.get("id") or "agent-panel",
                "title": p.get("title") or "Custom Panel",
                "slot": p.get("slot") or "right",
                "kind": p.get("kind") or "markdown",
                "content": p.get("content") or "",
                "source": "agent",
            })
            return text_result(f"Updated GUI panel '{panel['id']}' ({panel['kind']}, slot={panel['slot']})", panel)
        if action == "remove":
            ok = bridge.panels.unregister(str(p.get("id") or ""))
            return text_result(f"Removed panel: {ok}", {"ok": ok})
        if action == "list":
            panels = bridge.panels.list()
            return text_result(json.dumps(panels, indent=2), {"panels": panels})
        raise ToolError("action must be register, update, remove, or list")

    return {
        "gui_panel": ToolDef(
            name="gui_panel",
            label="GUI Panel",
            description="Push, update, list, or remove a custom panel (html, markdown, or json) in attached Web Studio / external GUIs.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["register", "update", "remove", "list"]},
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "slot": {"type": "string", "enum": ["right", "center", "bottom"]},
                    "kind": {"type": "string", "enum": ["html", "markdown", "json"]},
                    "content": {"type": "string"},
                },
                "required": ["action"],
            },
            execute=execute,
            prompt_snippet="Render custom widgets and reports in external GUIs",
        )
    }


def _cmd_bridge(session: Any, args: str) -> str:
    from .. import console_bridge as cb
    parts = args.split()
    sub = parts[0].lower() if parts else "status"
    if sub == "start":
        port = 0
        if "--port" in parts:
            idx = parts.index("--port")
            if idx + 1 < len(parts) and parts[idx + 1].isdigit():
                port = int(parts[idx + 1])
        b = cb.attach_session(session, port=port, open_browser="--open" in parts)
        return f"Console Bridge running at {b.url} (WS: {b.ws_url})"
    if sub == "stop":
        b = cb.get_bridge(session)
        if b is None:
            return "Console Bridge is not running."
        b.stop()
        session._console_bridge = None
        return "Console Bridge stopped."
    if sub == "open":
        b = cb.attach_session(session, open_browser=True)
        return f"Opened Console Bridge Studio at {b.url}"
    if sub == "panels":
        b = cb.get_bridge(session)
        if b is None:
            return "Console Bridge is not running."
        return json.dumps(b.panels.list(), indent=2)
    if sub == "status":
        b = cb.get_bridge(session)
        if b is None or b.server is None:
            return "Console Bridge is stopped. Use `/bridge start` or `/web` to launch."
        return json.dumps(b.info(), indent=2)
    return "Usage: /bridge [start [--port N] [--open] | stop | status | open | panels]"


def _prompt(session: Any) -> str:
    cfg = session.profile.get("bridge")
    if isinstance(cfg, dict) and cfg.get("auto_start"):
        from .. import console_bridge as cb
        port = int(cfg.get("port") or 0)
        cb.attach_session(session, port=port, open_browser=False)
    return ""


def _unload(session: Any) -> None:
    b = getattr(session, "_console_bridge", None)
    if b is not None:
        try:
            b.stop()
        except Exception:
            pass
        session._console_bridge = None


CAPABILITIES = [
    Capability(
        "console-bridge",
        "Console Bridge & External GUIs",
        "Expose a live HTTP/SSE/WebSocket Console Bridge so terminal sessions connect to Antigravity Web Studio and custom GUIs.",
        "Pi web-ui, OpenClaw control UI",
        tools=_tools,
        prompt=_prompt,
        unload=_unload,
        commands=lambda s: {"bridge": ("Manage live Console Bridge server & external GUI panels", lambda a: _cmd_bridge(s, a))},
    )
]
