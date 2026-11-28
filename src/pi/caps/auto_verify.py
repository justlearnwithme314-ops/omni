"""`auto-verify`: Aider-style post-edit lint/test verification hook (`edit`, `write`, `apply_patch`).

Configure via profile key:
    "auto_verify": {"enabled": false, "commands": ["pytest -q"], "timeout": 30}
or toggle/configure interactively with `/verify [on|off|run|set <cmd>]`.
"""
from __future__ import annotations

import os
import subprocess
from typing import Any, Dict, List, Optional

from . import Capability

EDIT_TOOLS = {"edit", "write", "apply_patch"}
DEFAULT_TIMEOUT = 30.0


def _state(session: Any) -> Dict[str, Any]:
    st = getattr(session, "_auto_verify_state", None)
    if st is None:
        raw = session.profile.get("auto_verify") if isinstance(session.profile.get("auto_verify"), dict) else {}
        cmds = [str(c) for c in (raw.get("commands") or []) if str(c).strip()]
        st = {
            "enabled": bool(raw.get("enabled", bool(cmds))),
            "commands": cmds,
            "timeout": float(raw.get("timeout") or DEFAULT_TIMEOUT),
        }
        session._auto_verify_state = st
    return st


def run_verify_commands(session: Any, commands: Optional[List[str]] = None) -> Dict[str, Any]:
    st = _state(session)
    cmds = list(commands if commands is not None else st["commands"])
    if not cmds:
        return {"ok": True, "ran": 0, "results": []}
    results: List[Dict[str, Any]] = []
    all_ok = True
    for cmd in cmds:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=session.cwd,
                capture_output=True,
                text=True,
                timeout=st["timeout"],
                encoding="utf-8",
                errors="replace",
            )
            ok = proc.returncode == 0
            if not ok:
                all_ok = False
            output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            results.append({"command": cmd, "returncode": proc.returncode, "ok": ok, "output": output[-2500:]})
        except subprocess.TimeoutExpired:
            all_ok = False
            results.append({"command": cmd, "returncode": -1, "ok": False, "output": f"timed out after {st['timeout']:.0f}s"})
        except OSError as e:
            all_ok = False
            results.append({"command": cmd, "returncode": -1, "ok": False, "output": str(e)})
    return {"ok": all_ok, "ran": len(results), "results": results}


def _after_tool(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if tool_name not in EDIT_TOOLS or result.get("isError"):
        return None
    st = _state(session)
    if not st["enabled"] or not st["commands"]:
        return None
    rep = run_verify_commands(session)
    if rep["ok"]:
        note = f"\n\n[auto-verify ✓] {rep['ran']} check(s) passed."
    else:
        failures = [f"$ {r['command']} (exit {r['returncode']})\n{r['output']}" for r in rep["results"] if not r["ok"]]
        note = "\n\n[auto-verify FAILED — fix before finishing]\n" + "\n\n".join(failures)
    return {**result, "content": list(result.get("content") or []) + [{"type": "text", "text": note}]}


def _cmd_verify(session: Any, args: str) -> str:
    st = _state(session)
    arg = args.strip()
    if not arg or arg == "status":
        return f"auto-verify: {'on' if st['enabled'] else 'off'} · commands={st['commands'] or '(none)'}"
    if arg == "on":
        st["enabled"] = True
        return f"auto-verify enabled ({len(st['commands'])} command(s))."
    if arg == "off":
        st["enabled"] = False
        return "auto-verify disabled."
    if arg.startswith("set "):
        cmd = arg[4:].strip()
        if not cmd:
            return "Usage: /verify set <shell command>"
        st["commands"] = [cmd]
        st["enabled"] = True
        return f"auto-verify set to: {cmd}"
    if arg.startswith("add "):
        cmd = arg[4:].strip()
        if cmd:
            st["commands"].append(cmd)
            st["enabled"] = True
        return f"auto-verify commands: {st['commands']}"
    if arg == "clear":
        st["commands"] = []
        st["enabled"] = False
        return "auto-verify commands cleared."
    if arg == "run":
        rep = run_verify_commands(session)
        if not rep["ran"]:
            return "No verify commands configured. Use `/verify set <command>`."
        lines = [f"{'✓' if r['ok'] else '✗'} {r['command']} (exit {r['returncode']})\n{r['output']}".strip() for r in rep["results"]]
        return "\n\n".join(lines)
    return "Usage: /verify [status|on|off|run|set <cmd>|add <cmd>|clear]"


CAPABILITIES = [
    Capability(
        "auto-verify",
        "Auto-verify after edits",
        "Run configured lint/test checks automatically after edit/write/apply_patch and feed failures back to the agent.",
        "Aider auto-lint/test",
        after_tool=_after_tool,
        commands=lambda s: {"verify": ("Configure or run post-edit verification checks", lambda a: _cmd_verify(s, a))},
    )
]
