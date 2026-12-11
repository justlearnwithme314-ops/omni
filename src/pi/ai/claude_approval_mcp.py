"""A tiny MCP server (stdio) that Claude Code consults for permission questions (`--permission-prompt-tool`).

Claude Code starts it with `--mcp-config`; its one tool, `approve`, forwards each question to the Omni session that
started Claude Code (an HTTP endpoint on 127.0.0.1 with a random token, from OMNI_APPROVAL_URL / OMNI_APPROVAL_TOKEN)
and returns Omni's answer: {"behavior": "allow", "updatedInput": {...}} or {"behavior": "deny", "message": "..."}.
If Omni cannot be reached the answer is deny. Standard library only; run as `python claude_approval_mcp.py`.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict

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


def handle(msg: Dict[str, Any]) -> Any:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                                   # notifications (initialized, cancelled ...) need no answer
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result: Any = {"protocolVersion": version, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "omni-approval", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != "approve":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        answer = ask_omni(params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
