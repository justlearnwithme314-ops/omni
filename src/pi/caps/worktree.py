"""`worktree`: isolated git worktree lifecycle management (Claude Code / Cursor / Codex style)."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability


def _git(cwd: str, *args: str) -> Tuple[int, str, str]:
    p = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


from typing import Tuple  # noqa: E402


def _worktree_base(agent_dir: Path, cwd: str) -> Path:
    rc, top, _err = _git(cwd, "rev-parse", "--show-toplevel")
    anchor = os.path.abspath(top if rc == 0 and top else cwd)
    repo_hash = hashlib.sha1(anchor.encode("utf-8")).hexdigest()[:10]
    return Path(agent_dir) / "worktrees" / repo_hash


def create_worktree(agent_dir: Path, cwd: str, name: Optional[str] = None, branch: Optional[str] = None) -> Dict[str, Any]:
    rc, top, err = _git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top:
        raise ToolError(f"worktree requires a git repository ({err or cwd})")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or f"wt-{os.urandom(3).hex()}")).strip("-") or "wt"
    target = _worktree_base(agent_dir, top) / safe
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise ToolError(f"worktree already exists: {target}")
    br = branch or f"omni/{safe}"
    rc, _out, err = _git(top, "worktree", "add", "-b", br, str(target))
    if rc != 0:
        rc2, _out2, err2 = _git(top, "worktree", "add", str(target), br)
        if rc2 != 0:
            raise ToolError(f"git worktree add failed: {err or err2}")
    return {"name": safe, "branch": br, "path": str(target), "repo": top}


def list_worktrees(cwd: str) -> List[Dict[str, str]]:
    rc, out, err = _git(cwd, "worktree", "list", "--porcelain")
    if rc != 0:
        raise ToolError(f"git worktree list failed: {err}")
    rows: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for ln in out.splitlines():
        if not ln.strip():
            if cur:
                rows.append(cur)
                cur = {}
            continue
        k, _, v = ln.partition(" ")
        cur[k] = v.strip()
    if cur:
        rows.append(cur)
    return rows


def remove_worktree(agent_dir: Path, cwd: str, name_or_path: str, force: bool = True) -> str:
    rc, top, err = _git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top:
        raise ToolError(f"worktree requires a git repository ({err or cwd})")
    cand = Path(name_or_path)
    if not cand.is_absolute():
        cand = _worktree_base(agent_dir, top) / name_or_path
    args = ["worktree", "remove"] + (["--force"] if force else []) + [str(cand)]
    rc, _out, err = _git(top, *args)
    if rc != 0:
        raise ToolError(f"git worktree remove failed: {err}")
    return str(cand)


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        action = str(p.get("action") or "list").lower()
        if action == "create":
            res = create_worktree(session.agent_dir, session.cwd, p.get("name"), p.get("branch"))
            return text_result(f"Created worktree '{res['name']}' on branch {res['branch']} at {res['path']}", res)
        if action == "list":
            rows = list_worktrees(session.cwd)
            txt = "\n".join(f"{r.get('worktree')} [{r.get('branch', r.get('HEAD', ''))}]" for r in rows) or "(none)"
            return text_result(txt, {"worktrees": rows})
        if action == "status":
            target = str(p.get("path") or session.cwd)
            rc, out, err = _git(target, "status", "--short")
            if rc != 0:
                raise ToolError(err or "git status failed")
            return text_result(out or "(clean)", {"path": target})
        if action == "diff":
            target = str(p.get("path") or session.cwd)
            rc, out, err = _git(target, "diff")
            if rc != 0:
                raise ToolError(err or "git diff failed")
            return text_result(out or "(no diff)", {"path": target})
        if action == "remove":
            target = str(p.get("name") or p.get("path") or "").strip()
            if not target:
                raise ToolError("remove requires name or path")
            removed = remove_worktree(session.agent_dir, session.cwd, target, force=bool(p.get("force", True)))
            return text_result(f"Removed worktree {removed}", {"path": removed})
        raise ToolError("action must be create, list, status, diff, or remove")

    return {
        "worktree": ToolDef(
            name="worktree",
            label="Worktree",
            description="Manage isolated git worktrees (create, list, status, diff, remove) for safe parallel edits.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "list", "status", "diff", "remove"]},
                    "name": {"type": "string"},
                    "branch": {"type": "string"},
                    "path": {"type": "string"},
                    "force": {"type": "boolean"},
                },
                "required": ["action"],
            },
            execute=execute,
            prompt_snippet="Create and inspect isolated git worktrees",
        )
    }


def _cmd_worktree(session: Any, args: str) -> str:
    parts = args.split()
    sub = parts[0].lower() if parts else "list"
    if sub == "list":
        rows = list_worktrees(session.cwd)
        return "\n".join(f"{r.get('worktree')} [{r.get('branch', r.get('HEAD', ''))}]" for r in rows) or "(none)"
    if sub == "create":
        r = create_worktree(session.agent_dir, session.cwd, parts[1] if len(parts) > 1 else None)
        return f"Created worktree {r['path']} (branch {r['branch']})"
    if sub == "remove" and len(parts) > 1:
        p = remove_worktree(session.agent_dir, session.cwd, parts[1])
        return f"Removed worktree {p}"
    return "Usage: /worktree [list | create [name] | remove <name>]"


CAPABILITIES = [
    Capability(
        "worktree",
        "Git worktree isolation",
        "Create, inspect, diff, and remove isolated git worktrees for safe parallel edits.",
        "Claude Code worktree, Codex worktree",
        tools=_tools,
        commands=lambda s: {"worktree": ("Manage isolated git worktrees", lambda a: _cmd_worktree(s, a))},
    )
]
