"""Antigravity-inspired Web Studio backend & single-page HTML/CSS/JS GUI.

Provides live workspace inspection, profile & per-harness capability toggling, plugin/skill installation,
JSONL v3 session tree & fork controls, Markdown/diff rendering, telemetry/trace views, and custom
Console Bridge panel rendering without any external CDN dependencies.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

_SKIP_TREE_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
}
_MAX_FILE_PREVIEW_BYTES = 200_000


def _resolve_under_cwd(cwd: str, rel_path: str) -> Path:
    root = Path(cwd).resolve()
    clean = str(rel_path or "").strip().lstrip("/\\")
    target = (root / clean).resolve() if clean else root
    if target != root and root not in target.parents:
        raise ValueError("path escapes workspace root")
    return target


def list_workspace_files(cwd: str, rel_path: str = "", limit: int = 300) -> Dict[str, Any]:
    target = _resolve_under_cwd(cwd, rel_path)
    root = Path(cwd).resolve()
    if not target.is_dir():
        raise ValueError("not a directory")
    dirs: List[Dict[str, Any]] = []
    files: List[Dict[str, Any]] = []
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if entry.name in _SKIP_TREE_DIRS:
            continue
        rel = entry.relative_to(root).as_posix()
        if entry.is_dir():
            dirs.append({"name": entry.name, "path": rel, "kind": "dir"})
        elif entry.is_file():
            try:
                sz = entry.stat().st_size
            except OSError:
                sz = 0
            files.append({"name": entry.name, "path": rel, "kind": "file", "size": sz})
        if len(dirs) + len(files) >= limit:
            break
    rel_cur = "" if target == root else target.relative_to(root).as_posix()
    return {"cwd": str(root), "path": rel_cur, "entries": dirs + files}


def read_workspace_file(cwd: str, rel_path: str) -> Dict[str, Any]:
    target = _resolve_under_cwd(cwd, rel_path)
    root = Path(cwd).resolve()
    if not target.is_file():
        raise ValueError("file not found")
    size = target.stat().st_size
    raw = target.read_bytes()[:_MAX_FILE_PREVIEW_BYTES]
    text = raw.decode("utf-8", errors="replace")
    return {
        "path": target.relative_to(root).as_posix(),
        "size": size,
        "truncated": size > _MAX_FILE_PREVIEW_BYTES,
        "content": text,
    }


def git_diff_summary(cwd: str) -> Dict[str, Any]:
    try:
        st = subprocess.run(["git", "status", "--short"], cwd=cwd, capture_output=True, text=True,
                            timeout=5, encoding="utf-8", errors="replace")
        if st.returncode != 0:
            return {"git": False, "status": "", "diff": ""}
        df = subprocess.run(["git", "diff", "--no-color"], cwd=cwd, capture_output=True, text=True,
                            timeout=5, encoding="utf-8", errors="replace")
        return {
            "git": True,
            "status": (st.stdout or "").strip(),
            "diff": (df.stdout or "")[:60_000],
        }
    except Exception:
        return {"git": False, "status": "", "diff": ""}


def _git_branch(cwd: str) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, capture_output=True,
                           text=True, timeout=3, encoding="utf-8", errors="replace")
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def studio_overview(session: Any, panels: Any = None, bridge: Any = None) -> Dict[str, Any]:
    from . import profiles as prof_mod
    from . import universal_installer as univ
    from .ai import THINKING_LEVELS, model_key
    from .console_bridge import list_active_bridges

    rows = {r["id"]: r for r in session.caps.rows()} if getattr(session, "caps", None) else {}
    grouped = prof_mod.capabilities_by_harness()
    caps_by_harness: Dict[str, List[Dict[str, Any]]] = {}
    seen_cids = set()
    for harness, items in grouped.items():
        h_list: List[Dict[str, Any]] = []
        for item in items:
            cid = item["id"]
            seen_cids.add(cid)
            r = rows.get(cid, {})
            h_list.append({
                "id": cid,
                "title": item["title"],
                "description": item["description"],
                "group": item.get("group", "feature"),
                "on": bool(r.get("on")),
                "tokens": int(r.get("tokens") or 0),
                "tools": list(r.get("tools") or []),
                "override": bool(r.get("override")),
            })
        caps_by_harness[harness] = h_list

    # Include any extra/user/new capabilities not mapped into HARNESS_ORDER presets yet
    extra_caps = []
    for cid, r in sorted(rows.items()):
        if cid not in seen_cids:
            extra_caps.append({
                "id": cid,
                "title": r.get("title", cid),
                "description": r.get("description", ""),
                "group": r.get("group", "feature"),
                "on": bool(r.get("on")),
                "tokens": int(r.get("tokens") or 0),
                "tools": list(r.get("tools") or []),
                "override": bool(r.get("override")),
            })
    if extra_caps:
        caps_by_harness["Extra & User"] = extra_caps

    profs = [
        {"name": p["name"], "description": p.get("description", ""), "extends": p.get("extends", ""),
         "custom": bool(p.get("custom"))}
        for p in prof_mod.list_profiles()
    ]
    mcp_servers: List[Dict[str, Any]] = []
    if getattr(session, "mcp", None) is not None:
        for name, srv in sorted(session.mcp.servers.items()):
            mcp_servers.append({
                "name": name,
                "state": getattr(srv, "state", "unknown"),
                "exposure": getattr(srv, "exposure", "direct"),
                "tools": len(getattr(srv, "tools", []) or []),
            })
    skills = [
        {"name": sk.name, "description": sk.description, "source": getattr(sk, "source", "user"), "path": sk.file_path}
        for sk in (getattr(session, "skills", None) or [])
    ]
    installed = univ.list_installed_universal(session.agent_dir, session.cwd)
    u = session.context_usage()
    return {
        "profile": session.profile.get("name", "core"),
        "profiles": profs,
        "presets": list(prof_mod.HARNESS_PRESETS.keys()),
        "capabilities_by_harness": caps_by_harness,
        "skills": skills,
        "installed": installed,
        "mcp_servers": mcp_servers,
        "active_tools": list(getattr(session, "active_tool_names", []) or []),
        "branch": _git_branch(session.cwd),
        "thinking": getattr(session, "thinking_level", "medium"),
        "thinking_levels": list(THINKING_LEVELS),
        "model": model_key(session.model) if getattr(session, "model", None) else "",
        "context": {"tokens": u.get("tokens"), "window": u.get("contextWindow"), "percent": u.get("percent")},
        "totals": session.totals() if hasattr(session, "totals") else {},
        "panels": panels.list() if panels is not None else [],
        "bridges": list_active_bridges(session.agent_dir),
        "bridge_active": bridge.info() if bridge is not None else None,
    }


def toggle_capability(session: Any, cap_id: str, enabled: Optional[bool] = None, per_profile: bool = False) -> Dict[str, Any]:
    from .caps import load_builtin
    if not cap_id or cap_id not in load_builtin():
        raise ValueError(f"Unknown capability: {cap_id}")
    on = session.caps.toggle(cap_id, enabled, per_profile=per_profile)
    if hasattr(session, "reload") and not getattr(session, "is_streaming", False):
        session.reload()
    row = next((r for r in session.caps.rows() if r["id"] == cap_id), {"on": on})
    return {"ok": True, "id": cap_id, "on": on, "row": row, "tools": list(session.active_tool_names)}


def switch_profile(session: Any, name: str) -> Dict[str, Any]:
    from . import profiles as prof_mod
    if session.is_streaming:
        raise ValueError("cannot switch profile while agent is streaming")
    target = prof_mod.canonical(name)
    prof_mod.load_profile(target)
    session.opts.profile = target
    session.reload()
    return {"ok": True, "profile": session.profile.get("name", target), "tools": list(session.active_tool_names)}


def compose_custom_profile(session: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    from . import profiles as prof_mod
    name = str(payload.get("name") or "").strip().lower()
    if not name:
        raise ValueError("profile name is required")
    base = str(payload.get("base") or "lean").strip()
    presets = payload.get("presets") or []
    add = payload.get("add") or []
    remove = payload.get("remove") or []
    fmt = str(payload.get("format") or "json").lower()
    prof = prof_mod.compose_profile(
        name,
        base=base,
        presets=presets,
        add=add,
        remove=remove,
        save=True,
        overwrite=bool(payload.get("overwrite", True)),
        fmt=fmt,
    )
    if payload.get("activate", True) and not session.is_streaming:
        session.opts.profile = prof["name"]
        session.reload()
    return {"ok": True, "profile": prof}


def set_thinking(session: Any, level: str) -> Dict[str, Any]:
    lvl = str(level or "").strip().lower()
    if hasattr(session, "set_thinking_level"):
        session.set_thinking_level(lvl)
    else:
        session.thinking_level = lvl
    return {"ok": True, "thinking": session.thinking_level}


def session_tree(session: Any) -> Dict[str, Any]:
    rows = session.sessions.tree_rows()
    out = []
    for r in rows[-200:]:
        ent = r.get("entry") or {}
        etype = ent.get("type")
        preview = ""
        role = ""
        if etype == "message":
            m = ent.get("message") or {}
            role = m.get("role", "")
            c = m.get("content")
            if isinstance(c, str):
                preview = c
            elif isinstance(c, list):
                preview = " ".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        elif etype == "compaction":
            role = "compaction"
            preview = str(ent.get("summary") or "compacted")
        else:
            role = str(etype or "")
            preview = str(ent.get("label") or ent.get("customType") or "")
        out.append({
            "id": ent.get("id"),
            "parentId": ent.get("parentId"),
            "depth": r.get("depth", 0),
            "isLeaf": bool(r.get("isLeaf")),
            "label": r.get("label") or "",
            "role": role,
            "preview": " ".join(preview.split())[:140],
        })
    return {"leafId": getattr(session.sessions, "leaf_id", None), "rows": out}


def fork_session_entry(session: Any, entry_id: str, mode: str = "fork") -> Dict[str, Any]:
    if session.is_streaming:
        raise ValueError("cannot switch or fork while streaming")
    if not entry_id:
        raise ValueError("entry_id is required")
    if mode == "navigate":
        ok = bool(session.navigate_tree(entry_id))
    else:
        ok = bool(session.fork(entry_id))
    return {"ok": ok, "mode": mode, "file": str(session.sessions.file or "")}


def telemetry_snapshot(session: Any, panels: Any = None) -> Dict[str, Any]:
    u = session.context_usage()
    todos = list(getattr(session, "_todos", None) or [])
    if not todos:
        for e in reversed(session.sessions.get_branch()):
            if e.get("type") == "custom" and e.get("customType") == "todo" and isinstance(e.get("data"), dict):
                todos = list(e["data"].get("items") or [])
                break

    traces: List[Dict[str, Any]] = []
    tdir = Path(session.agent_dir) / "traces"
    if tdir.is_dir():
        files = sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for tf in files[:2]:
            try:
                lines = [ln for ln in tf.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][-25:]
                for ln in reversed(lines):
                    rec = json.loads(ln)
                    traces.append({
                        "type": rec.get("type") or rec.get("kind") or "span",
                        "name": rec.get("name") or rec.get("tool") or rec.get("id") or "",
                        "duration_ms": rec.get("duration_ms") or rec.get("latency_ms"),
                        "ok": rec.get("ok", True),
                    })
            except Exception:
                pass

    cron_jobs: List[Dict[str, Any]] = []
    cron_file = Path(session.agent_dir) / "cron.json"
    if cron_file.is_file():
        try:
            raw = json.loads(cron_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                cron_jobs = raw[:20]
            elif isinstance(raw, dict):
                cron_jobs = list((raw.get("jobs") or {}).values())[:20] if isinstance(raw.get("jobs"), dict) else []
        except Exception:
            pass

    return {
        "context": {"tokens": u.get("tokens"), "window": u.get("contextWindow"), "percent": u.get("percent")},
        "totals": session.totals() if hasattr(session, "totals") else {},
        "todos": todos,
        "traces": traces[:25],
        "cron": cron_jobs,
        "diff": git_diff_summary(session.cwd),
        "panels": panels.list() if panels is not None else [],
    }


def install_from_studio(session: Any, spec: str, kind: str = "auto", local: bool = False) -> Dict[str, Any]:
    from . import universal_installer as univ
    s = str(spec or "").strip()
    if not s:
        raise ValueError("spec is required")
    res = univ.install_universal(s, session.agent_dir, session.cwd, local=local, kind=kind or "auto")
    if hasattr(session, "load_resources"):
        session.load_resources()
    return {"ok": True, "installed": res}


# IMPORTANT: Test assertions (`tests/test_round19.py`) enforce:
#   - `<title>Omni</title>`
#   - zero `http://` (except `http://www.w3.org` if SVG used) and zero `https://` anywhere in PAGE
#   - presence of `id="pickSession"`, `id="pickModel"`, `id="pics"`, `addEventListener('paste'`, `addEventListener('drop'`
STUDIO_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Omni</title>
<style>
:root{
 --bg:#0d1017;--bg2:#131722;--panel:#171c29;--panel2:#1e2436;--ink:#e7ebf4;--dim:#8e99b3;--line:#272f44;
 --accent:#6366f1;--accent2:#22d3ee;--ok:#34d399;--warn:#fbbf24;--err:#f87171;--user:#1e293b;--code:#0b0e14;
 --shadow:0 12px 32px rgba(0,0,0,.38);
}
[data-theme="light"]{
 --bg:#f5f6fa;--bg2:#eceff5;--panel:#ffffff;--panel2:#f8fafc;--ink:#161b26;--dim:#5c667d;--line:#dce1ec;
 --accent:#4f46e5;--accent2:#0891b2;--ok:#059669;--warn:#d97706;--err:#dc2626;--user:#eef2ff;--code:#f1f5f9;
 --shadow:0 8px 24px rgba(15,23,42,.10);
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--ink);font:14px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;display:flex;flex-direction:column;overflow:hidden}
pre,code{font-family:ui-monospace,Consolas,monospace}
button,input,select,textarea{font:inherit;color:inherit}

header{display:flex;align-items:center;gap:8px;padding:8px 14px;background:var(--panel);border-bottom:1px solid var(--line);flex-shrink:0;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;letter-spacing:.2px}
.dot{width:9px;height:9px;border-radius:50%;background:linear-gradient(135deg,var(--accent),var(--accent2));box-shadow:0 0 10px var(--accent)}
.badge{padding:2px 8px;border-radius:999px;font-size:12px;border:1px solid var(--line);background:var(--panel2);color:var(--dim)}
.badge.ok{border-color:rgba(52,211,153,.35);color:var(--ok)}
.hb{padding:5px 10px;border-radius:8px;border:1px solid var(--line);background:var(--panel2);cursor:pointer;font-size:12.5px;display:inline-flex;align-items:center;gap:6px}
.hb:hover{border-color:var(--accent)}
.hb span{color:var(--dim)}
.spacer{flex:1}
.ctxwrap{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--dim)}
.ctxbar{width:76px;height:6px;background:var(--line);border-radius:999px;overflow:hidden}
.ctxfill{height:100%;width:0%;background:linear-gradient(90deg,var(--accent2),var(--accent));transition:width .25s}

.workspace{flex:1;display:flex;min-height:0;overflow:hidden}
.rail{width:46px;background:var(--bg2);border-right:1px solid var(--line);display:flex;flex-direction:column;align-items:center;padding:8px 0;gap:6px;flex-shrink:0}
.rail button{width:34px;height:34px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--dim);cursor:pointer;font-size:15px}
.rail button.on,.rail button:hover{background:var(--panel2);color:var(--ink);border-color:var(--line)}

aside.left{width:295px;background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0;flex-shrink:0}
aside.left.collapsed,aside.right.collapsed{display:none}
aside.right{width:320px;background:var(--panel);border-left:1px solid var(--line);display:flex;flex-direction:column;min-height:0;flex-shrink:0}
.pane-head{padding:9px 12px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px;font-weight:600;font-size:13px}
.pane-tabs{display:flex;gap:4px;padding:6px 8px;border-bottom:1px solid var(--line);background:var(--bg2)}
.pane-tabs button{flex:1;padding:5px 6px;border-radius:6px;border:1px solid transparent;background:transparent;color:var(--dim);font-size:12px;cursor:pointer}
.pane-tabs button.on{background:var(--panel);color:var(--ink);border-color:var(--line)}
.pane-body{flex:1;overflow-y:auto;padding:10px;display:flex;flex-direction:column;gap:8px}

.center{flex:1;display:flex;flex-direction:column;min-width:0;min-height:0;position:relative}
main{flex:1;overflow-y:auto;padding:18px 20px}
main.drop{outline:2px dashed var(--accent);outline-offset:-8px}
#log{max-width:900px;margin:0 auto;display:flex;flex-direction:column;gap:12px}

.welcome{border:1px solid var(--line);background:var(--panel);border-radius:14px;padding:22px;margin:20px auto;max-width:740px}
.welcome h2{margin:0 0 6px;font-size:18px}
.welcome p{margin:0 0 14px;color:var(--dim)}
.quick-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px}
.quick-btn{text-align:left;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);cursor:pointer}
.quick-btn:hover{border-color:var(--accent)}
.quick-btn b{display:block;font-size:13px;margin-bottom:2px}
.quick-btn small{color:var(--dim);font-size:12px}

.msg{padding:12px 15px;border-radius:12px;overflow-wrap:anywhere}
.msg.user{background:var(--user);border:1px solid var(--line);align-self:flex-end;max-width:85%;white-space:pre-wrap}
.msg.assistant{background:var(--panel);border:1px solid var(--line)}
.md p{margin:0 0 8px}.md p:last-child{margin-bottom:0}
.md h1,.md h2,.md h3,.md h4{margin:10px 0 6px;font-size:1.05em}
.md ul,.md ol{margin:4px 0 8px;padding-left:20px}
.md code{background:var(--code);padding:1px 5px;border-radius:5px;font-size:12.5px}
.md .codewrap{border:1px solid var(--line);border-radius:8px;overflow:hidden;margin:8px 0;background:var(--code)}
.md .codebar{display:flex;justify-content:space-between;align-items:center;padding:4px 10px;border-bottom:1px solid var(--line);font-size:11.5px;color:var(--dim);background:var(--panel2)}
.md .codebar button{padding:2px 8px;border-radius:5px;border:1px solid var(--line);background:var(--panel);cursor:pointer;font-size:11px}
.md pre{margin:0;padding:10px 12px;overflow:auto;font-size:12.5px;line-height:1.45}

details.thinking{border-left:2px solid var(--accent);padding:4px 10px;color:var(--dim);font-size:13px;background:var(--panel2);border-radius:0 8px 8px 0}
details.thinking pre{white-space:pre-wrap;margin:6px 0 0;font-family:inherit}
details.tool{border:1px solid var(--line);border-radius:10px;background:var(--panel);font-size:13px;overflow:hidden}
details.tool summary{cursor:pointer;padding:7px 11px;font-family:ui-monospace,Consolas,monospace;display:flex;gap:8px;align-items:center;overflow:hidden}
details.tool.fail{border-color:rgba(248,113,113,.45)}
details.tool.fail summary{color:var(--err)}
details.tool pre{margin:0;padding:9px 11px;border-top:1px solid var(--line);overflow:auto;max-height:340px;background:var(--code);font-size:12.5px}
.notice{color:var(--dim);font-size:12.5px;padding:3px 6px;white-space:pre-wrap}
.notice.error,.notice.warning{color:var(--err)}
.panel{border:1px solid var(--line);border-radius:10px;background:var(--panel)}.panel h4{margin:0;padding:7px 11px;border-bottom:1px solid var(--line);font-size:13px;color:var(--dim)}
.panel pre{margin:0;padding:10px;overflow:auto;max-height:420px;font-size:12.5px}

footer{border-top:1px solid var(--line);background:var(--panel);padding:10px 16px;flex-shrink:0}
#form{max-width:900px;margin:0 auto;display:flex;gap:8px;align-items:flex-end;position:relative}
textarea{flex:1;resize:none;min-height:44px;max-height:220px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg);font:inherit}
textarea:focus{outline:2px solid var(--accent)}
button.primary{background:var(--accent);border:1px solid var(--accent);color:#fff;padding:10px 16px;border-radius:10px;cursor:pointer;font-weight:600}
button.btn{background:var(--panel2);border:1px solid var(--line);padding:10px 14px;border-radius:10px;cursor:pointer}
button.small{padding:4px 9px;border-radius:6px;border:1px solid var(--line);background:var(--panel2);cursor:pointer;font-size:12px}
button.small:hover{border-color:var(--accent)}

#hints{position:absolute;bottom:100%;left:0;right:0;margin-bottom:6px;background:var(--panel);border:1px solid var(--line);border-radius:10px;max-height:260px;overflow:auto;display:none;box-shadow:var(--shadow);z-index:20}
#hints div{padding:7px 12px;cursor:pointer;display:flex;gap:10px}#hints div.on,#hints div:hover{background:var(--user)}#hints small{color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#pics{display:none;gap:6px;position:absolute;bottom:100%;left:0;margin-bottom:6px}#pics.on{display:flex}
#pics img{height:56px;border-radius:6px;border:1px solid var(--line);cursor:pointer}

.card{border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--panel2);display:flex;flex-direction:column;gap:4px;font-size:12.5px}
.row{display:flex;align-items:center;gap:8px}.between{justify-content:space-between}
.tree-item{padding:5px 8px;border-radius:6px;border:1px solid var(--line);background:var(--panel2);font-size:12px;display:flex;flex-direction:column;gap:3px}
.tree-item.leaf{border-color:var(--accent)}
.file-row{padding:5px 8px;border-radius:6px;cursor:pointer;display:flex;justify-content:space-between;font-size:12.5px}
.file-row:hover{background:var(--panel2)}
.cap-row{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:7px;border:1px solid var(--line);background:var(--panel2)}
.cap-row small{color:var(--dim);display:block;font-size:11.5px}
.switch{cursor:pointer;padding:3px 9px;border-radius:999px;border:1px solid var(--line);background:var(--bg);font-size:11.5px}
.switch.on{background:var(--accent);border-color:var(--accent);color:#fff}
.diff-add{color:var(--ok)}.diff-del{color:var(--err)}
iframe.ext-frame{width:100%;min-height:220px;border:1px solid var(--line);border-radius:8px;background:#fff}

dialog{border:1px solid var(--line);border-radius:12px;background:var(--panel);color:var(--ink);max-width:min(620px,92vw);padding:18px;box-shadow:var(--shadow)}
dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h3{margin:0 0 10px;font-size:16px}
dialog p{white-space:pre-wrap;color:var(--dim);margin:0 0 12px;max-height:40vh;overflow:auto}
dialog .opts{display:flex;flex-direction:column;gap:6px;max-height:50vh;overflow:auto}dialog .opts button{text-align:left;padding:9px 11px;border-radius:8px;border:1px solid var(--line);background:var(--panel2);cursor:pointer}
.list{display:flex;flex-direction:column;gap:4px;max-height:55vh;overflow:auto}
.list button{text-align:left;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--panel2);cursor:pointer;display:flex;flex-direction:column;gap:2px}
.list button small{color:var(--dim)}.list button.cur{border-color:var(--accent)}
dialog input,dialog select{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg)}
dialog .drow{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}

@media (max-width:980px){aside.right{display:none}}
@media (max-width:760px){aside.left{display:none}}
</style></head><body>
<header>
 <div class="brand"><span class="dot"></span><span>Omni Studio</span></div>
 <select id="pickProfile" class="hb" title="Switch profile"></select>
 <button type="button" class="hb" id="pickModel" title="Choose model"><span id="model">model</span></button>
 <select id="pickThinking" class="hb" title="Thinking level"></select>
 <span id="cwd" class="badge"></span>
 <span id="branch" class="badge"></span>
 <span class="spacer"></span>
 <div class="ctxwrap"><div class="ctxbar"><div class="ctxfill" id="ctxfill"></div></div><span id="ctx">0%</span></div>
 <span id="bridgeBadge" class="badge ok">Studio Live</span>
 <button type="button" class="hb" id="cmdPalette" title="Command Palette (Ctrl+K)">Cmd</button>
 <button type="button" class="hb" id="themeBtn" title="Toggle theme">Theme</button>
 <button type="button" class="hb" id="pickSession">Sessions</button>
 <button type="button" class="hb" id="toggleRight">Inspector</button>
</header>

<div class="workspace">
 <nav class="rail" aria-label="Sidebar">
  <button type="button" class="on" data-ltab="sessions" title="Sessions & Tree">S</button>
  <button type="button" data-ltab="files" title="Workspace Files">F</button>
  <button type="button" data-ltab="caps" title="Profiles & Capabilities">C</button>
  <button type="button" data-ltab="plugins" title="Plugins, Skills & MCP">P</button>
 </nav>

 <aside class="left" id="leftPane">
  <div class="pane-head"><span id="leftTitle">Sessions & Tree</span><span class="spacer"></span><button type="button" class="small" id="refreshLeft">↻</button></div>
  <div class="pane-body" id="leftBody"></div>
 </aside>

 <section class="center">
  <main id="main"><div id="log" aria-live="polite">
   <div class="welcome" id="welcomeBox">
    <h2>Omni Multi-Harness Studio</h2>
    <p>Unified Pi, Oh My Pi, OpenClaw, OpenCode, Hermes, Claude Code, Temporal, Daytona &amp; Langfuse workspace.</p>
    <div class="quick-grid">
     <button type="button" class="quick-btn" data-prompt="/doctor"><b>Run Diagnostics</b><small>Inspect auth, MCP, plugins &amp; capabilities</small></button>
     <button type="button" class="quick-btn" data-prompt="/parity"><b>8-Harness Parity</b><small>Verify live conformance &amp; token budgets</small></button>
     <button type="button" class="quick-btn" data-prompt="/skill:skill-generator "><b>Create a Skill</b><small>Launch the bundled skill-generator workflow</small></button>
     <button type="button" class="quick-btn" data-prompt="/skill:mcp-generator "><b>Build MCP Server</b><small>Scaffold and register a custom MCP server</small></button>
    </div>
   </div>
  </div></main>
  <footer>
   <form id="form">
    <div id="hints" role="listbox"></div>
    <div id="pics"></div>
    <textarea id="box" rows="1" placeholder="Message Omni · / for commands · Paste or drop images · Enter to send" aria-label="Message"></textarea>
    <button type="button" class="btn" id="stop" hidden>Stop</button>
    <button class="primary" id="send">Send</button>
   </form>
  </footer>
 </section>

 <aside class="right" id="rightPane">
  <div class="pane-tabs">
   <button type="button" class="on" data-rtab="telemetry">Telemetry</button>
   <button type="button" data-rtab="tasks">Tasks</button>
   <button type="button" data-rtab="diff">Changes</button>
   <button type="button" data-rtab="panels">Panels</button>
  </div>
  <div class="pane-body" id="rightBody"></div>
 </aside>
</div>

<dialog id="dlg"></dialog>

<script>
const key=new URLSearchParams(location.search).get('k')||'';
const $=id=>document.getElementById(id), log=$('log'), box=$('box'), main=$('main');
let cur=null, curText='', think=null, tools={}, commands=[], busy=false, hintIndex=0;
let leftTab='sessions', rightTab='telemetry', overviewCache=null, telemetryCache=null, currentRelPath='';

const api=(path,body)=>fetch(path,{
 method:body?'POST':'GET',
 headers:{'X-Omni-Key':key,'Content-Type':'application/json'},
 body:body?JSON.stringify(body):undefined
}).then(r=>r.json());

function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
function hideWelcome(){const w=$('welcomeBox');if(w)w.remove()}
function add(e){hideWelcome();const near=main.scrollHeight-main.scrollTop-main.clientHeight<120;log.appendChild(e);if(near)main.scrollTop=main.scrollHeight;return e}
function stick(){if(main.scrollHeight-main.scrollTop-main.clientHeight<160)main.scrollTop=main.scrollHeight}
function setBusy(b){busy=b;$('stop').hidden=!b;$('send').textContent=b?'Steer':'Send'}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;')}

function renderInlineMd(s){
 return esc(s)
  .replace(/`([^`]+)`/g,'<code>$1</code>')
  .replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>')
  .replace(/\*([^*]+)\*/g,'<em>$1</em>');
}

function renderMarkdown(src){
 const wrap=el('div','md');
 const lines=String(src||'').replace(/\r\n/g,'\n').split('\n');
 let i=0;
 while(i<lines.length){
  const ln=lines[i];
  if(ln.startsWith('```')){
   const lang=ln.slice(3).trim()||'code';
   const code=[];i++;
   while(i<lines.length&&!lines[i].startsWith('```')){code.push(lines[i]);i++}
   i++;
   const boxWrap=el('div','codewrap'), bar=el('div','codebar'), cp=el('button','','Copy');
   cp.type='button';const rawCode=code.join('\n');
   cp.onclick=()=>navigator.clipboard&&navigator.clipboard.writeText(rawCode).then(()=>{cp.textContent='Copied';setTimeout(()=>cp.textContent='Copy',1200)});
   bar.appendChild(el('span','',lang));bar.appendChild(cp);
   const pre=el('pre','',rawCode);
   boxWrap.appendChild(bar);boxWrap.appendChild(pre);wrap.appendChild(boxWrap);continue;
  }
  const hm=ln.match(/^(#{1,4})\s+(.*)$/);
  if(hm){const h=document.createElement('h'+hm[1].length);h.innerHTML=renderInlineMd(hm[2]);wrap.appendChild(h);i++;continue}
  if(ln.match(/^[-*]\s+/)){
   const ul=document.createElement('ul');
   while(i<lines.length&&lines[i].match(/^[-*]\s+/)){
    const li=document.createElement('li');li.innerHTML=renderInlineMd(lines[i].replace(/^[-*]\s+/,''));ul.appendChild(li);i++;
   }
   wrap.appendChild(ul);continue;
  }
  if(!ln.trim()){i++;continue}
  const para=[];
  while(i<lines.length&&lines[i].trim()&&!lines[i].startsWith('```')&&!lines[i].match(/^#{1,4}\s+/)&&!lines[i].match(/^[-*]\s+/)){
   para.push(lines[i]);i++;
  }
  const p=document.createElement('p');p.innerHTML=renderInlineMd(para.join('\n')).replace(/\n/g,'<br>');wrap.appendChild(p);
 }
 return wrap;
}

function showState(s){
 if(s.model!==undefined)$('model').textContent=s.model||'select model';
 if(s.cwd)$('cwd').textContent=s.cwd;
 if(s.context&&s.context.window){
  const pct=Math.min(100,Math.round(s.context.percent||0));
  $('ctx').textContent=pct+'%';$('ctxfill').style.width=pct+'%';
 }
 if(s.busy!==undefined)setBusy(s.busy);
 if(s.name)document.title=s.name+' · Omni';
 if(s.thinking&&$('pickThinking').options.length)$('pickThinking').value=s.thinking;
}

function argLine(a){try{const s=JSON.stringify(a);return s.length>120?s.slice(0,120)+'…':s}catch(e){return ''}}

function handle(ev){
 if(ev.type==='user'){cur=null;curText='';think=null;add(el('div','msg user',ev.text+(ev.images?'  ['+ev.images+' image'+(ev.images>1?'s':'')+']':'')));if(!ev.history)setBusy(true)}
 else if(ev.type==='assistant'){const d=add(el('div','msg assistant'));d.appendChild(renderMarkdown(ev.text))}
 else if(ev.type==='delta'){
  if(!cur){cur=add(el('div','msg assistant',''));curText='';think=null}
  curText+=ev.text;cur.textContent='';cur.appendChild(renderMarkdown(curText));stick();
 }
 else if(ev.type==='thinking'){
  if(!think){think=el('details','thinking');think.appendChild(el('summary','','Reasoning'));think.appendChild(el('pre','',''));add(think);cur=null}
  think.querySelector('pre').textContent+=ev.text;stick();
 }
 else if(ev.type==='message_end'){cur=null;curText='';think=null;if(ev.error)add(el('div','notice error',ev.error))}
 else if(ev.type==='tool_start'){cur=null;curText='';think=null;const d=el('details','tool');d.appendChild(el('summary','',ev.name+' '+argLine(ev.args)+'  …'));tools[ev.id]=add(d)}
 else if(ev.type==='tool_end'){
  let d=tools[ev.id];if(!d){d=el('details','tool');d.appendChild(el('summary','',ev.name));add(d)}
  const s=d.querySelector('summary');s.textContent=s.textContent.replace(/  …$/,'')+(ev.ok?'  ✓':'  ✗');if(!ev.ok)d.classList.add('fail');
  if(!d.querySelector('pre'))d.appendChild(el('pre','',ev.text||'(no output)'));delete tools[ev.id];
 }
 else if(ev.type==='notice'){add(el('div','notice '+(ev.level||''),ev.message))}
 else if(ev.type==='panel'){const p=el('div','panel');p.appendChild(el('h4','',ev.title));p.appendChild(el('pre','',ev.text));add(p)}
 else if(ev.type==='panel_update'||ev.type==='panel_remove'){refreshTelemetry();if(rightTab==='panels')drawRight()}
 else if(ev.type==='done'){cur=null;curText='';think=null;setBusy(false);refreshOverview();refreshTelemetry()}
 else if(ev.type==='state'){showState(ev);refreshOverview()}
 else if(ev.type==='reset'){log.textContent='';tools={};cur=null;curText='';load()}
 else if(ev.type==='editor'){box.value=ev.text;box.focus()}
 else if(ev.type==='copy'){navigator.clipboard&&navigator.clipboard.writeText(ev.text).catch(()=>{})}
 else if(ev.type==='ask'){ask(ev)}
 else if(ev.type==='ask_done'){const d=$('dlg');if(d.open&&d.dataset.id===ev.id)d.close()}
}

function ask(ev){
 const d=$('dlg');d.textContent='';d.dataset.id=ev.id;d.appendChild(el('h3','',ev.title));
 const reply=v=>{api('/api/answer',{id:ev.id,value:v});d.close()};
 if(ev.kind==='select'){
  const o=el('div','opts');ev.options.forEach((t,i)=>{const b=el('button','',t);b.type='button';b.onclick=()=>reply(i);o.appendChild(b)});
  d.appendChild(o);const r=el('div','drow'),c=el('button','small','Cancel');c.type='button';c.onclick=()=>reply(null);r.appendChild(c);d.appendChild(r);
 }else if(ev.kind==='confirm'){
  if(ev.message)d.appendChild(el('p','',ev.message));
  const r=el('div','drow'),n=el('button','small','No'),y=el('button','primary','Yes');
  n.type=y.type='button';n.onclick=()=>reply(false);y.onclick=()=>reply(true);r.appendChild(n);r.appendChild(y);d.appendChild(r);
 }else{
  const i=el('input');i.type=ev.secret?'password':'text';i.placeholder=ev.placeholder||'';i.value=ev.prefill||'';
  d.appendChild(i);const r=el('div','drow'),c=el('button','small','Cancel'),k=el('button','primary','OK');
  c.type=k.type='button';c.onclick=()=>reply(null);k.onclick=()=>reply(i.value);
  i.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();reply(i.value)}};r.appendChild(c);r.appendChild(k);d.appendChild(r);
 }
 d.oncancel=e=>{e.preventDefault();reply(ev.kind==='confirm'?false:null)};d.showModal();
}

function hints(){
 const h=$('hints'),v=box.value;
 if(!v.startsWith('/')||v.includes(' ')||v.includes('\n')){h.style.display='none';return[]}
 const q=v.slice(1).toLowerCase(),m=commands.filter(c=>c.name.toLowerCase().startsWith(q)).slice(0,40);
 h.textContent='';if(!m.length){h.style.display='none';return[]}
 hintIndex=Math.min(hintIndex,m.length-1);
 m.forEach((c,i)=>{const r=el('div',i===hintIndex?'on':'');r.setAttribute('role','option');r.appendChild(el('span','','/'+c.name));r.appendChild(el('small','',c.description));
  r.onmousedown=e=>{e.preventDefault();box.value='/'+c.name+' ';h.style.display='none';box.focus()};h.appendChild(r)});
 h.style.display='block';return m;
}

let pics=[];
function showPics(){
 const p=$('pics');p.textContent='';
 pics.forEach((x,i)=>{const im=el('img');im.src='data:'+x.mimeType+';base64,'+x.data;im.alt='image '+(i+1);im.onclick=()=>{pics.splice(i,1);showPics()};p.appendChild(im)});
 p.classList.toggle('on',pics.length>0);
}
function addFiles(files){
 [...files].filter(f=>/^image\/(png|jpeg|gif|webp)$/.test(f.type)).slice(0,6-pics.length).forEach(f=>{
  if(f.size>8e6){handle({type:'notice',level:'error',message:f.name+' > 8 MB'});return}
  const r=new FileReader();r.onload=()=>{pics.push({mimeType:f.type,data:String(r.result).split(',')[1]});showPics()};r.readAsDataURL(f);
 });
}
box.addEventListener('paste',e=>{const f=e.clipboardData&&e.clipboardData.files;if(f&&f.length){e.preventDefault();addFiles(f)}});
main.addEventListener('dragover',e=>{e.preventDefault();main.classList.add('drop')});
main.addEventListener('dragleave',()=>main.classList.remove('drop'));
main.addEventListener('drop',e=>{e.preventDefault();main.classList.remove('drop');addFiles(e.dataTransfer.files)});

function send(overrideText){
 const t=(overrideText!==undefined?overrideText:box.value).trim();
 if(!t&&!pics.length)return;
 const body={text:t};if(pics.length&&overrideText===undefined)body.images=pics;
 api('/api/prompt',body).then(r=>{
  if(!r.ok){handle({type:'notice',level:'error',message:r.error||'could not send'});return}
  if(overrideText===undefined){box.value='';box.style.height='auto';pics=[];showPics()}
 });
 $('hints').style.display='none';
}

function chooser(title,rows,pick,filterText){
 const d=$('dlg');d.textContent='';d.appendChild(el('h3','',title));
 const f=el('input','filter');f.placeholder=filterText;const l=el('div','list');
 const draw=()=>{l.textContent='';const q=f.value.toLowerCase();rows.filter(r=>(r.label+' '+(r.sub||'')).toLowerCase().includes(q)).slice(0,200).forEach(r=>{
  const b=el('button',r.cur?'cur':'');b.type='button';b.appendChild(el('span','',r.label));if(r.sub)b.appendChild(el('small','',r.sub));
  b.onclick=()=>{d.close();pick(r)};l.appendChild(b);
 })};
 f.oninput=draw;d.appendChild(f);d.appendChild(l);
 const row=el('div','drow'),c=el('button','small','Close');c.type='button';c.onclick=()=>d.close();row.appendChild(c);d.appendChild(row);
 d.oncancel=null;draw();d.showModal();f.focus();
}

function drawLeft(){
 const body=$('leftBody');body.textContent='';
 const titles={sessions:'Sessions & Tree',files:'Workspace Files',caps:'Profiles & Capabilities',plugins:'Plugins, Skills & MCP'};
 $('leftTitle').textContent=titles[leftTab]||'Workspace';

 if(leftTab==='sessions'){
  const top=el('div','row between');
  const nb=el('button','small','+ New Session');nb.onclick=()=>api('/api/session',{action:'new'});
  const tb=el('button','small','Branch Tree');tb.onclick=()=>api('/api/studio/tree').then(t=>openTreeModal(t));
  top.appendChild(nb);top.appendChild(tb);body.appendChild(top);
  api('/api/sessions').then(r=>{
   (r.sessions||[]).forEach(x=>{
    const card=el('div','tree-item'+(x.current?' leaf':''));
    card.appendChild(el('b','',x.name||x.first||'(empty session)'));
    card.appendChild(el('small','',new Date(x.mtime*1000).toLocaleString()+' · '+x.messages+' msg'));
    if(!x.current){const rb=el('button','small','Resume');rb.onclick=()=>api('/api/session',{action:'resume',path:x.path});card.appendChild(rb)}
    body.appendChild(card);
   });
  });
 }else if(leftTab==='files'){
  if(currentRelPath){
   const up=el('button','small','.. Parent Folder');
   up.onclick=()=>{const parts=currentRelPath.split('/');parts.pop();currentRelPath=parts.join('/');drawLeft()};
   body.appendChild(up);
  }
  api('/api/studio/files?path='+encodeURIComponent(currentRelPath)).then(r=>{
   if(r.error){body.appendChild(el('div','notice error',r.error));return}
   (r.entries||[]).forEach(e=>{
    const row=el('div','file-row');
    row.appendChild(el('span','',(e.kind==='dir'?'📁 ':'📄 ')+e.name));
    row.appendChild(el('small','',e.kind==='dir'?'dir':(e.size+'B')));
    row.onclick=()=>{
     if(e.kind==='dir'){currentRelPath=e.path;drawLeft()}
     else{api('/api/studio/file?path='+encodeURIComponent(e.path)).then(f=>{
      const d=$('dlg');d.textContent='';d.appendChild(el('h3','',f.path||e.path));
      const p=el('pre','',f.content||f.error||'');p.style.maxHeight='60vh';p.style.overflow='auto';p.style.background='var(--code)';p.style.padding='10px';p.style.borderRadius='8px';
      d.appendChild(p);const rw=el('div','drow'),cl=el('button','small','Close');cl.onclick=()=>d.close();rw.appendChild(cl);d.appendChild(rw);d.showModal();
     })}
    };
    body.appendChild(row);
   });
  });
 }else if(leftTab==='caps'){
  if(!overviewCache)return;
  const cb=el('button','small','Compose Custom Profile');cb.onclick=openComposeModal;body.appendChild(cb);
  const byH=overviewCache.capabilities_by_harness||{};
  Object.keys(byH).forEach(h=>{
   const items=byH[h]||[];if(!items.length)return;
   const det=el('details');if(h==='Pi'||h==='Oh My Pi')det.open=true;
   det.appendChild(el('summary','',h+' ('+items.filter(x=>x.on).length+'/'+items.length+')'));
   const boxList=el('div','');boxList.style.display='flex';boxList.style.flexDirection='column';boxList.style.gap='4px';boxList.style.marginTop='6px';
   items.forEach(c=>{
    const row=el('div','cap-row'), info=el('div','');
    info.appendChild(el('b','',c.id));
    info.appendChild(el('small','',c.tokens?('~'+c.tokens+' tok'):c.group));
    const sw=el('button','switch'+(c.on?' on':''),c.on?'ON':'OFF');
    sw.type='button';
    sw.onclick=()=>api('/api/studio/capability',{id:c.id,enabled:!c.on}).then(res=>{
     if(res.error){handle({type:'notice',level:'error',message:res.error});return}
     refreshOverview();
    });
    row.appendChild(info);row.appendChild(sw);boxList.appendChild(row);
   });
   det.appendChild(boxList);body.appendChild(det);
  });
 }else if(leftTab==='plugins'){
  const card=el('div','card');
  card.appendChild(el('b','','Install Plugin / Skill / MCP'));
  const inp=el('input');inp.placeholder='git:host/owner/repo, npm:pkg, or ./path';
  const kindSel=el('select');
  ['auto','claude-plugin','claude-marketplace','opencode-plugin','openclaw-plugin','hermes-plugin','skill','pi'].forEach(k=>{
   const o=el('option','',k);o.value=k;kindSel.appendChild(o);
  });
  const ibtn=el('button','primary','Install');ibtn.type='button';
  ibtn.onclick=()=>api('/api/studio/install',{spec:inp.value,kind:kindSel.value}).then(r=>{
   if(r.error||!r.ok){handle({type:'notice',level:'error',message:r.error||'install failed'});return}
   handle({type:'notice',level:'info',message:'Installed: '+JSON.stringify(r.installed)});inp.value='';refreshOverview();
  });
  card.appendChild(inp);card.appendChild(kindSel);card.appendChild(ibtn);body.appendChild(card);

  if(overviewCache){
   const inv=overviewCache.installed||{};
   const sks=overviewCache.skills||[];
   const mcp=overviewCache.mcp_servers||[];
   const sCard=el('div','card');sCard.appendChild(el('b','','Loaded Skills ('+sks.length+')'));
   sks.slice(0,40).forEach(s=>sCard.appendChild(el('small','','/'+s.name+' — '+(s.description||'').slice(0,70))));
   body.appendChild(sCard);
   const mCard=el('div','card');mCard.appendChild(el('b','','MCP Servers ('+mcp.length+')'));
   mcp.forEach(m=>mCard.appendChild(el('small','',m.name+' ['+m.state+', '+m.tools+' tools]')));
   body.appendChild(mCard);
   const pCard=el('div','card');pCard.appendChild(el('b','','Installed Cross-Harness Items'));
   ['claude_plugins','opencode_plugins','openclaw_plugins','hermes_plugins','pi_packages'].forEach(sec=>{
    (inv[sec]||[]).forEach(x=>pCard.appendChild(el('small','',sec+': '+(x.name||x.source))));
   });
   body.appendChild(pCard);
  }
 }
}

function drawRight(){
 const body=$('rightBody');body.textContent='';
 const t=telemetryCache;if(!t)return;
 if(rightTab==='telemetry'){
  const tot=t.totals||{};
  const c1=el('div','card');
  c1.appendChild(el('b','','Session Usage'));
  c1.appendChild(el('small','','Tokens in: '+(tot.input||0)+' · out: '+(tot.output||0)+' · cacheRead: '+(tot.cacheRead||0)));
  c1.appendChild(el('small','','Cost: $'+(Number(tot.cost||0).toFixed(4))+' · Tools enabled: '+(overviewCache?(overviewCache.active_tools||[]).length:0)));
  body.appendChild(c1);
  const tr=el('div','card');tr.appendChild(el('b','','Recent Trace Spans ('+(t.traces||[]).length+')'));
  (t.traces||[]).slice(0,12).forEach(sp=>tr.appendChild(el('small','',sp.type+' '+sp.name+(sp.duration_ms?' ('+sp.duration_ms+'ms)':''))));
  body.appendChild(tr);
 }else if(rightTab==='tasks'){
  const c=el('div','card');c.appendChild(el('b','','Active Todos ('+(t.todos||[]).length+')'));
  (t.todos||[]).forEach(it=>c.appendChild(el('small','',((it.status==='done'||it.done)?'[x] ':'[ ] ')+(it.text||it.title||JSON.stringify(it)))));
  body.appendChild(c);
  const cr=el('div','card');cr.appendChild(el('b','','Scheduled Cron Jobs ('+(t.cron||[]).length+')'));
  (t.cron||[]).forEach(j=>cr.appendChild(el('small','',(j.id||j.name||'job')+' · '+(j.schedule||j.cron||''))));
  body.appendChild(cr);
 }else if(rightTab==='diff'){
  const df=t.diff||{};
  const c=el('div','card');c.appendChild(el('b','','Git Working Tree'));
  c.appendChild(el('pre','',df.status||'(clean working tree)'));
  body.appendChild(c);
  if(df.diff){
   const dpre=el('pre','');dpre.style.fontSize='11.5px';dpre.style.overflow='auto';dpre.textContent=df.diff.slice(0,15000);
   body.appendChild(dpre);
  }
 }else if(rightTab==='panels'){
  const ps=t.panels||[];
  if(!ps.length){body.appendChild(el('div','notice','No external GUI panels registered yet. Extensions can push widgets via `gui_panel` or Console Bridge WS `/ws`.'));return}
  ps.forEach(p=>{
   const card=el('div','card');
   card.appendChild(el('b','',p.title+' ('+p.kind+')'));
   if(p.kind==='html'){
    const fr=el('iframe','ext-frame');fr.setAttribute('sandbox','allow-scripts');fr.srcdoc=String(p.content||'');card.appendChild(fr);
   }else if(p.kind==='markdown'){
    card.appendChild(renderMarkdown(String(p.content||'')));
   }else{
    card.appendChild(el('pre','',typeof p.content==='string'?p.content:JSON.stringify(p.content,null,2)));
   }
   body.appendChild(card);
  });
 }
}

function openTreeModal(t){
 const rows=t.rows||[];
 chooser('Session Tree ('+rows.length+' nodes)',rows.map(r=>({
  id:r.id,cur:r.isLeaf,
  label:('  '.repeat(Math.min(6,r.depth||0)))+(r.label?'['+r.label+'] ':'')+r.role+': '+(r.preview||'(empty)'),
  sub:'Click to fork into new session from node '+r.id
 })),r=>api('/api/studio/fork',{entry_id:r.id,mode:'fork'}).then(x=>{
  handle({type:'notice',level:x.ok?'info':'error',message:x.ok?('Forked session to '+x.file):(x.error||'fork failed')});
 }),'Filter tree nodes');
}

function openComposeModal(){
 const d=$('dlg');d.textContent='';d.appendChild(el('h3','','Compose Custom Profile'));
 const n=el('input');n.placeholder='my-custom-profile';
 const base=el('select');['lean','core','coder','balanced','autonomous','opencode'].forEach(p=>{const o=el('option','',p);o.value=p;base.appendChild(o)});
 const pre=el('input');pre.placeholder='presets csv (e.g. omp,temporal,daytona,langfuse)';
 const addInp=el('input');addInp.placeholder='extra capabilities csv (e.g. repo-map,worktree)';
 d.appendChild(el('small','','Name:'));d.appendChild(n);
 d.appendChild(el('small','','Base:'));d.appendChild(base);
 d.appendChild(el('small','','Harness presets:'));d.appendChild(pre);
 d.appendChild(el('small','','Add capabilities:'));d.appendChild(addInp);
 const row=el('div','drow'), c=el('button','small','Cancel'), ok=el('button','primary','Save & Activate');
 c.onclick=()=>d.close();
 ok.onclick=()=>{
  const splitCsv=v=>v.split(',').map(x=>x.trim()).filter(Boolean);
  api('/api/studio/compose',{name:n.value,base:base.value,presets:splitCsv(pre.value),add:splitCsv(addInp.value),activate:true}).then(r=>{
   d.close();if(r.error){handle({type:'notice',level:'error',message:r.error});return}
   refreshOverview();
  });
 };
 row.appendChild(c);row.appendChild(ok);d.appendChild(row);d.showModal();
}

function refreshOverview(){
 return api('/api/studio/overview').then(o=>{
  overviewCache=o;
  if(o.branch)$('branch').textContent='git:'+o.branch;
  const ps=$('pickProfile');ps.textContent='';
  (o.profiles||[]).forEach(p=>{const opt=el('option','',p.name);opt.value=p.name;if(p.name===o.profile)opt.selected=true;ps.appendChild(opt)});
  const ts=$('pickThinking');ts.textContent='';
  (o.thinking_levels||[]).forEach(l=>{const opt=el('option','','think:'+l);opt.value=l;if(l===o.thinking)opt.selected=true;ts.appendChild(opt)});
  if(leftTab==='caps'||leftTab==='plugins')drawLeft();
 }).catch(()=>{});
}

function refreshTelemetry(){
 return api('/api/studio/telemetry').then(t=>{telemetryCache=t;drawRight()}).catch(()=>{});
}

document.querySelectorAll('.rail button').forEach(b=>b.onclick=()=>{
 document.querySelectorAll('.rail button').forEach(x=>x.classList.remove('on'));b.classList.add('on');
 $('leftPane').classList.remove('collapsed');leftTab=b.dataset.ltab;drawLeft();
});
document.querySelectorAll('[data-rtab]').forEach(b=>b.onclick=()=>{
 document.querySelectorAll('[data-rtab]').forEach(x=>x.classList.remove('on'));b.classList.add('on');
 rightTab=b.dataset.rtab;drawRight();
});
$('toggleRight').onclick=()=>$('rightPane').classList.toggle('collapsed');
$('refreshLeft').onclick=()=>{refreshOverview();drawLeft()};
$('themeBtn').onclick=()=>{
 const next=document.documentElement.getAttribute('data-theme')==='light'?'dark':'light';
 document.documentElement.setAttribute('data-theme',next);localStorage.setItem('omni-theme',next);
};
if(localStorage.getItem('omni-theme')==='light')document.documentElement.setAttribute('data-theme','light');

$('pickProfile').onchange=e=>api('/api/studio/profile',{name:e.target.value}).then(r=>{
 if(r.error)handle({type:'notice',level:'error',message:r.error});refreshOverview();
});
$('pickThinking').onchange=e=>api('/api/studio/thinking',{level:e.target.value});
$('cmdPalette').onclick=()=>chooser('Command Palette',commands.map(c=>({name:c.name,label:'/'+c.name,sub:c.description})),
 c=>{box.value='/'+c.name+' ';box.focus()},'Search slash commands');
$('pickModel').onclick=()=>{
 const openM=(refresh=false)=>api('/api/models'+(refresh?'?refresh=1':'')).then(r=>{
  chooser('Model',[{refresh:1,label:'↻ Refresh available models (live fetch)',sub:'Query signed-in providers & update catalog'}].concat(r.models.map(m=>({key:m.key,label:m.name,cur:m.key===r.current,
   sub:m.key+(m.images?' · images':'')+(m.reasoning?' · reasoning':'')+(m.wireVariants?' · dynamic':'')})),),
  m=>{if(m.refresh){openM(true);return}api('/api/model',{key:m.key}).then(x=>{if(!x.ok)handle({type:'notice',level:'error',message:x.error})})},'Filter models');
 });
 openM(false);
};
$('pickSession').onclick=()=>api('/api/sessions').then(r=>chooser('Sessions',[{new:1,label:'+ New session',sub:''}].concat(r.sessions.map(x=>({path:x.path,cur:x.current,
 label:x.name||x.first||'(empty)',sub:new Date(x.mtime*1000).toLocaleString()+' · '+x.messages+' messages'}))),
 x=>api('/api/session',x.new?{action:'new'}:{action:'resume',path:x.path}).then(y=>{if(!y.ok)handle({type:'notice',level:'error',message:y.error||'could not switch'})}),'Filter sessions'));

document.querySelectorAll('.quick-btn').forEach(b=>b.onclick=()=>send(b.dataset.prompt));
$('form').onsubmit=e=>{e.preventDefault();send()};
$('stop').onclick=()=>api('/api/abort',{});
box.oninput=()=>{box.style.height='auto';box.style.height=Math.min(box.scrollHeight,220)+'px';hintIndex=0;hints()};
box.onkeydown=e=>{
 if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();$('cmdPalette').click();return}
 const m=$('hints').style.display==='block'?hints():[];
 if(m.length&&(e.key==='ArrowDown'||e.key==='ArrowUp')){e.preventDefault();hintIndex=(hintIndex+(e.key==='ArrowDown'?1:-1)+m.length)%m.length;hints();return}
 if(m.length&&e.key==='Tab'){e.preventDefault();box.value='/'+m[hintIndex].name+' ';$('hints').style.display='none';return}
 if(e.key==='Escape'){if(m.length)$('hints').style.display='none';else if(busy)api('/api/abort',{});return}
 if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}
};
window.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();$('cmdPalette').click()}});

function load(){
 return api('/api/state').then(s=>{
  commands=s.commands||[];showState(s);
  (s.history||[]).forEach(h=>handle(Object.assign({history:1},h)));
  setBusy(!!s.busy);main.scrollTop=main.scrollHeight;
  refreshOverview().then(()=>drawLeft());
  refreshTelemetry();
 });
}
function listen(){
 const es=new EventSource('/api/events?k='+encodeURIComponent(key));
 es.onmessage=m=>{try{handle(JSON.parse(m.data))}catch(e){}};
 es.onerror=()=>{es.close();setTimeout(listen,1500)};
}
load().then(listen);box.focus();
</script></body></html>
"""
