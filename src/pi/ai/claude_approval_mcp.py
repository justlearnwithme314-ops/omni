"""A tiny MCP server (stdio) that connects Claude Code to the Omni session that started it.

Claude Code starts it with `--mcp-config`. It talks to Omni over an HTTP endpoint on 127.0.0.1 with a random token
(OMNI_APPROVAL_URL / OMNI_APPROVAL_TOKEN) and offers:

  approve   Claude Code's permission questions (`--permission-prompt-tool mcp__omni__approve`), answered by the user in
            Omni: {"behavior": "allow", "updatedInput": {...}} or {"behavior": "deny", "message": "..."}. If Omni cannot
            be reached the answer is deny.
  <tools>   the active profile's own Omni tools (todo, memory, web search, ...), listed by Omni (/tools) and run inside
            Omni (/call) with its gates and hooks; Claude Code sees them as mcp__omni__<name>.

Standard library only; run as `python claude_approval_mcp.py`.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List

PROTOCOL = "2025-06-18"
TOOL = {
    "name": "approve",
    "description": "Ask the Omni user whether Claude Code may use a tool.",
    "inputSchema": {"type": "object", "properties": {
        "tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
        "required": ["tool_name"]},
}


def ask_omni(args: Dict[str, Any]) -> Dict[str, Any]:
    url, token = os.environ.get("OMNI_APPROVAL_URL"), os.environ.get("OMNI_APPROVAL_TOKEN", "")
    tool_input = args.get("input") if isinstance(args.get("input"), dict) else {}
    if not url:
        return {"behavior": "deny", "message": "Omni is not listening for approvals."}
    req = urllib.request.Request(url, data=json.dumps({"tool_name": args.get("tool_name"), "input": tool_input,
                                                       "tool_use_id": args.get("tool_use_id")}).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=60 * 60) as r:          # the user may take a while to answer
            answer = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"behavior": "deny", "message": f"Could not reach Omni to ask the user: {e}"}
    if answer.get("behavior") == "allow":
        return {"behavior": "allow", "updatedInput": tool_input}
    return {"behavior": "deny", "message": str(answer.get("message") or "The user denied this in Omni.")}


def _post(path: str, body: Dict[str, Any], timeout: float) -> Any:
    url, token = os.environ.get("OMNI_APPROVAL_URL"), os.environ.get("OMNI_APPROVAL_TOKEN", "")
    if not url:
        raise OSError("Omni is not listening")
    base = url.rsplit("/", 1)[0]
    req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def omni_tools() -> List[Dict[str, Any]]:
    """The Omni tools offered to Claude Code (name, description, inputSchema); none when Omni cannot be reached."""
    try:
        tools = _post("/tools", {}, 30).get("tools") or []
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        return []
    return [t for t in tools if isinstance(t, dict) and t.get("name") and t.get("name") != "approve"]


def call_omni_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    try:
        r = _post("/call", {"name": name, "arguments": arguments}, 60 * 60)     # tools (and their approvals) may take long
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"content": [{"type": "text", "text": f"Could not reach Omni to run {name}: {e}"}], "isError": True}
    content = [b for b in (r.get("content") or []) if isinstance(b, dict) and b.get("type") in ("text", "image")]
    return {"content": content or [{"type": "text", "text": "(no output)"}], "isError": bool(r.get("isError"))}


CONTROL_TOOLS = [
    {"name": "omni_status", "description": "Omni settings for this chat: model, thinking, permission mode, profile, folders.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "omni_command", "description": "Run an Omni slash command in this chat, with its arguments (e.g. '/model opus', "
     "'/thinking high', '/claude-permissions acceptEdits', '/add-dir D:/x', '/group_models list'). Shown to the user.",
     "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "omni_task", "description": "Run an Omni subagent on any Omni model (id, role or group:<name>), e.g. a cheap "
     "model for bulk reading. Returns its final report.",
     "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}, "model": {"type": "string", "description": "role (smol, slow...), provider/model, or group:<name> from /group_models; cheap models save tokens"},
                     "read_only": {"type": "boolean"}, "description": {"type": "string"}}, "required": ["prompt"]}},
]


def control_tools() -> List[Dict[str, Any]]:
    return CONTROL_TOOLS if os.environ.get("OMNI_CONTROL") == "1" else []


def call_control(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    try:
        r = _post("/control", {"action": name[5:], **arguments}, 60 * 60)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"content": [{"type": "text", "text": f"Could not reach Omni: {e}"}], "isError": True}
    if not isinstance(r, dict) or "text" not in r:        # an Omni started before this tool existed
        return {"content": [{"type": "text", "text": "This Omni is too old for this tool; restart Omni."}], "isError": True}
    return {"content": [{"type": "text", "text": str(r.get("text") or "(done)")}], "isError": bool(r.get("isError"))}


def handle(msg: Dict[str, Any]) -> Any:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                                   # notifications (initialized, cancelled ...) need no answer
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result: Any = {"protocolVersion": version, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "omni", "version": "1.1"}}
    elif method == "tools/list":
        ot = omni_tools()
        ct = [t for t in control_tools() if not (t["name"] == "omni_task" and any(o.get("name") == "task" for o in ot))]
        result = {"tools": [TOOL] + ct + ot}
    elif method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") == "approve":
            answer = ask_omni(params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
        elif params.get("name") in ("omni_status", "omni_command", "omni_task") and control_tools():
            result = call_control(str(params["name"]), params.get("arguments") if isinstance(params.get("arguments"), dict) else {})
        elif params.get("name"):
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            result = call_omni_tool(str(params["name"]), args)
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "missing tool name"}}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    import threading
    wlock = threading.Lock()

    def answer(msg: Dict[str, Any]) -> None:
        reply = handle(msg)
        if reply is not None:
            with wlock:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("method") == "tools/call":           # a long tool must not hold up a permission question
            threading.Thread(target=answer, args=(msg,), daemon=True).start()
        else:
            answer(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
