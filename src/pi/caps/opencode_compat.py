"""`opencode-compat` & `opencode-snapshot`: OpenCode compatibility and git-independent shadow snapshots.

Provides:
- JSONC config loader & hierarchical merge (`~/.config/opencode/{config.json,opencode.json[c]}`,
  `<cwd>/opencode.json[c]`, `<cwd>/.opencode/opencode.json[c]` when trusted)
- Discovery of OpenCode agents, commands, skills, plugins (via `opencode-plugin.mjs` shim), MCP servers,
  and custom Python tools (`.opencode/tools/*.py`)
- Granular last-matching-rule-wins glob permission engine, `external_directory` guard, interactive `ask`
  UI prompts, and consecutive `doom_loop` detector
- Primary/subagent switching (`/agent`) and `@<agent>` mention dispatch in `on_prompt`
- Auto-formatters (`after_tool` for `edit`, `write`, `apply_patch`)
- `apply_patch` (multi-file Codex/OpenCode patch with fuzzy whitespace matching) and `batch` (parallel calls)
- `opencode-snapshot`: git-independent file pre/post snapshots under `<agent-dir>/snapshots/<session-id>/`,
  with `/undo`, `/redo`, `/snapshot [list|save|restore <id>]`, and `/init` (`AGENTS.md` generator)
"""
from __future__ import annotations

import collections
import copy
import difflib
import fnmatch
import glob as glob_mod
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolContext, ToolDef, ToolError, check_abort, file_mutation_lock, resolve_to_cwd, text_result
from . import Capability, register

MAX_BATCH_CALLS = 10
DEFAULT_DOOM_THRESHOLD = 3
DEFAULT_FORMATTER_TIMEOUT = 15.0
MAX_SNAPSHOT_FILE_BYTES = 5 * 1024 * 1024
SKIP_SNAPSHOT_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".hg", ".svn", ".mypy_cache", ".pytest_cache", ".omni", ".pi"}
EDIT_TOOLS = {"edit", "write", "apply_patch"}
FILE_TOOLS = {"read", "write", "edit", "apply_patch", "ls", "find", "grep"}
SHIM_PATH = Path(__file__).resolve().parents[1] / "extensions" / "host" / "shims" / "opencode-plugin.mjs"

BUILTIN_FORMATTERS: Dict[str, Dict[str, Any]] = {
    "ruff": {"command": ["ruff", "format", "$FILE"], "extensions": [".py", ".pyi"]},
    "black": {"command": ["black", "--quiet", "$FILE"], "extensions": [".py", ".pyi"]},
    "prettier": {"command": ["prettier", "--write", "$FILE"],
                 "extensions": [".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".json", ".md", ".css", ".html", ".yaml", ".yml"]},
    "gofmt": {"command": ["gofmt", "-w", "$FILE"], "extensions": [".go"]},
    "rustfmt": {"command": ["rustfmt", "$FILE"], "extensions": [".rs"]},
}

TOOL_ALIASES: Dict[str, Tuple[str, ...]] = {
    "fetch": ("fetch", "webfetch"),
    "webfetch": ("webfetch", "fetch"),
    "web_search": ("web_search", "websearch"),
    "websearch": ("websearch", "web_search"),
    "find": ("find", "glob"),
    "glob": ("glob", "find"),
    "ls": ("ls", "list"),
    "list": ("list", "ls"),
    "apply_patch": ("apply_patch", "edit"),
}

PLAN_ALLOWED_TOOLS = {
    "read", "grep", "find", "ls", "fetch", "web_search", "todo", "ask",
    "exit_plan_mode", "checkpoint", "rewind", "tool_search", "ast_grep", "lsp", "batch",
}


# ================================================================================================ JSONC & Config
def strip_jsonc(text: str) -> str:
    """Strip `//` line comments, `/* */` block comments, and trailing commas cleanly outside quoted strings."""
    if text.startswith("\ufeff"):
        text = text[1:]
    # Pass 1: remove comments while preserving string literals and newlines
    no_comments: List[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            no_comments.append(ch)
            if ch == "\\" and i + 1 < n:
                no_comments.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            no_comments.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                if text[i] == "\n":
                    no_comments.append("\n")
                i += 1
            i += 2
        else:
            no_comments.append(ch)
            i += 1

    # Pass 2: remove trailing commas before `}` or `]` outside quoted strings
    cleaned = "".join(no_comments)
    out: List[str] = []
    i, n = 0, len(cleaned)
    in_str = False
    while i < n:
        ch = cleaned[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(cleaned[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j < n and cleaned[j] in ("}", "]"):
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_jsonc(text: str) -> Any:
    stripped = strip_jsonc(text).strip()
    if not stripped:
        return {}
    return json.loads(stripped)


def opencode_config_dir() -> Path:
    explicit = os.environ.get("OMNI_OPENCODE_CONFIG_DIR") or os.environ.get("OPENCODE_CONFIG_DIR")
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "opencode"
    return Path.home() / ".config" / "opencode"


def _merge_ordered_dict(base: Dict[str, Any], over: Dict[str, Any], ordered_leaf_move: bool = False) -> Dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_ordered_dict(out[k], v, ordered_leaf_move=ordered_leaf_move)
        elif isinstance(v, list) and isinstance(out.get(k), list) and k in ("instructions", "plugin"):
            merged = list(out[k])
            for item in v:
                if item not in merged:
                    merged.append(item)
            out[k] = merged
        else:
            if ordered_leaf_move and k in out:
                out.pop(k)
            out[k] = copy.deepcopy(v)
    return out


def _merge_configs(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if k == "permission" and isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_ordered_dict(out[k], v, ordered_leaf_move=True)
        elif k == "permission" and isinstance(v, str):
            out[k] = {"*": v}
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_ordered_dict(out[k], v, ordered_leaf_move=False)
        elif isinstance(v, list) and isinstance(out.get(k), list) and k in ("instructions", "plugin"):
            merged = list(out[k])
            for item in v:
                if item not in merged:
                    merged.append(item)
            out[k] = merged
        else:
            out[k] = copy.deepcopy(v)
    return out


def _config_candidates(session: Any) -> List[Path]:
    gdir = opencode_config_dir()
    files = [
        gdir / "config.json",
        gdir / "opencode.json",
        gdir / "opencode.jsonc",
    ]
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        files += [
            cwd / "opencode.json",
            cwd / "opencode.jsonc",
            cwd / ".opencode" / "opencode.json",
            cwd / ".opencode" / "opencode.jsonc",
        ]
    env_cfg = os.environ.get("OPENCODE_CONFIG")
    if env_cfg:
        files.append(Path(env_cfg).expanduser())
    return files


def load_opencode_config(session: Any) -> Dict[str, Any]:
    """Load and hierarchically merge OpenCode JSON/JSONC configs."""
    candidates = _config_candidates(session)
    sig: List[Tuple[str, Optional[float]]] = []
    for p in candidates:
        try:
            sig.append((str(p), p.stat().st_mtime if p.is_file() else None))
        except OSError:
            sig.append((str(p), None))
    explicit = session.profile.get("opencode") if isinstance(getattr(session, "profile", None), dict) else None
    runtime_explicit = getattr(session, "_explicit_opencode_config", None)
    cache_key = (str(session.cwd), bool(getattr(session, "trusted", False)), tuple(sig),
                 json.dumps(explicit, sort_keys=True, default=str) if explicit else "",
                 json.dumps(runtime_explicit, sort_keys=True, default=str) if runtime_explicit else "")
    cached = getattr(session, "_opencode_cfg_cache", None)
    if cached and cached[0] == cache_key:
        return cached[1]

    merged: Dict[str, Any] = {}
    for p in candidates:
        if not p.is_file():
            continue
        try:
            data = parse_jsonc(p.read_text(encoding="utf-8"))
        except Exception as e:
            note = f"opencode config {p}: {e}"
            if hasattr(session, "diagnostics") and note not in session.diagnostics:
                session.diagnostics.append(note)
            continue
        if isinstance(data, dict):
            merged = _merge_configs(merged, data)
    for layer in (explicit, runtime_explicit):
        if isinstance(layer, dict):
            merged = _merge_configs(merged, layer)
    if isinstance(merged.get("permission"), str):
        merged["permission"] = {"*": merged["permission"]}
    session._opencode_cfg_cache = (cache_key, merged)
    return merged


def _cache_dir(session: Any) -> Path:
    ws = hashlib.sha1(os.path.abspath(session.cwd).encode("utf-8")).hexdigest()[:12]
    d = Path(session.agent_dir) / "opencode-cache" / ws
    d.mkdir(parents=True, exist_ok=True)
    return d


def _expand_env_braces(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return re.sub(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: "$" + m.group(1), value)


# ================================================================================================ Discovery
def _parse_agent_tools(raw: Any) -> Optional[List[str]]:
    from .task import TOOL_ALIASES as TASK_ALIASES, WORK_TOOLS
    if raw is None:
        return None
    if isinstance(raw, dict):
        disabled = {str(k).strip().lower() for k, v in raw.items() if v is False}
        enabled = [str(k).strip().lower() for k, v in raw.items() if v is True]
        if enabled:
            items = enabled
        else:
            items = [t for t in WORK_TOOLS if t not in disabled]
    elif isinstance(raw, str):
        items = [t.strip().lower() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, list):
        items = [str(t).strip().lower() for t in raw if str(t).strip()]
    else:
        return None
    out: List[str] = []
    for t in items:
        t = TASK_ALIASES.get(t, t)
        if t in WORK_TOOLS and t not in out:
            out.append(t)
    return out or None


def discover_opencode_agents(session: Any) -> Dict[str, Dict[str, Any]]:
    """Discover built-in (`build`, `plan`), markdown, and JSON agents."""
    from .. import resources as res
    agents: Dict[str, Dict[str, Any]] = {
        "build": {
            "name": "build",
            "mode": "primary",
            "description": "Default OpenCode build agent with full tool access.",
            "model": None,
            "temperature": None,
            "steps": None,
            "permission": {},
            "hidden": False,
            "color": "#7aa2f7",
            "tools": None,
            "prompt": "",
            "builtin": True,
        },
        "plan": {
            "name": "plan",
            "mode": "primary",
            "description": "Read-only planning agent; edits and side-effecting commands require approval.",
            "model": None,
            "temperature": None,
            "steps": None,
            "permission": {"edit": "deny", "write": "deny", "apply_patch": "deny"},
            "hidden": False,
            "color": "#e0af68",
            "tools": {t: True for t in sorted(PLAN_ALLOWED_TOOLS)},
            "prompt": "You are in OpenCode PLAN mode. Analyze and plan without modifying files or running destructive commands.",
            "builtin": True,
        },
    }

    dirs: List[Path] = []
    gdir = opencode_config_dir()
    dirs += [gdir / "agents", gdir / "agent"]
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        dirs += [cwd / ".opencode" / "agents", cwd / ".opencode" / "agent"]

    for d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            try:
                fm, body = res.parse_frontmatter(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            name = str(fm.get("name") or f.stem).strip().lower()
            if not name:
                continue
            perm = fm.get("permission")
            if isinstance(perm, str):
                perm = {"*": perm}
            entry = dict(agents.get(name) or {"name": name, "builtin": False})
            entry.update({
                "name": name,
                "mode": str(fm.get("mode") or entry.get("mode") or "all").strip().lower(),
                "model": str(fm.get("model") or "").strip() or entry.get("model"),
                "temperature": float(fm["temperature"]) if fm.get("temperature") not in (None, "") else entry.get("temperature"),
                "steps": int(fm["steps"]) if fm.get("steps") not in (None, "") else entry.get("steps"),
                "permission": _merge_ordered_dict(entry.get("permission") or {}, perm if isinstance(perm, dict) else {}, True),
                "hidden": bool(fm.get("hidden", entry.get("hidden", False))),
                "color": str(fm.get("color") or entry.get("color") or "").strip() or None,
                "description": str(fm.get("description") or entry.get("description") or "").strip(),
                "tools": fm.get("tools") if fm.get("tools") is not None else entry.get("tools"),
                "prompt": body.strip() or entry.get("prompt") or "",
                "path": str(f),
            })
            agents[name] = entry

    cfg = load_opencode_config(session)
    for raw_name, acfg in (cfg.get("agent") or {}).items():
        if not isinstance(acfg, dict):
            continue
        name = str(raw_name).strip().lower()
        if not name:
            continue
        if acfg.get("disable") is True:
            agents.pop(name, None)
            continue
        entry = dict(agents.get(name) or {"name": name, "builtin": False, "permission": {}})
        perm = acfg.get("permission")
        if isinstance(perm, str):
            perm = {"*": perm}
        for k in ("mode", "model", "description", "color", "prompt"):
            if acfg.get(k) is not None:
                entry[k] = str(acfg[k]).strip() if k != "prompt" else str(acfg[k])
        if acfg.get("temperature") is not None:
            entry["temperature"] = float(acfg["temperature"])
        if acfg.get("steps") is not None or acfg.get("maxSteps") is not None:
            entry["steps"] = int(acfg.get("steps") if acfg.get("steps") is not None else acfg["maxSteps"])
        if "hidden" in acfg:
            entry["hidden"] = bool(acfg["hidden"])
        if "tools" in acfg:
            entry["tools"] = acfg["tools"]
        if isinstance(perm, dict):
            entry["permission"] = _merge_ordered_dict(entry.get("permission") or {}, perm, True)
        entry.setdefault("mode", "all")
        agents[name] = entry
    return agents


def _agent_roots(session: Any) -> List[Path]:
    roots: List[Path] = []
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        for sub in ("agents", "agent"):
            if (cwd / ".opencode" / sub).is_dir():
                roots.append(cwd / ".opencode" / sub)
    gdir = opencode_config_dir()
    for sub in ("agents", "agent"):
        if (gdir / sub).is_dir():
            roots.append(gdir / sub)

    cfg = load_opencode_config(session)
    json_agents = cfg.get("agent") or {}
    if isinstance(json_agents, dict) and json_agents:
        synth_dir = _cache_dir(session) / "agents"
        synth_dir.mkdir(parents=True, exist_ok=True)
        for existing in synth_dir.glob("*.md"):
            existing.unlink()
        wrote = False
        for raw_name, acfg in json_agents.items():
            if not isinstance(acfg, dict) or acfg.get("disable"):
                continue
            name = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw_name).strip().lower())
            body = str(acfg.get("prompt") or acfg.get("description") or "").strip()
            if not name or not body:
                continue
            fm_lines = [f"name: {name}"]
            if acfg.get("description"):
                fm_lines.append(f"description: {json.dumps(str(acfg['description']))}")
            if acfg.get("model"):
                fm_lines.append(f"model: {acfg['model']}")
            mapped_tools = _parse_agent_tools(acfg.get("tools"))
            if mapped_tools:
                fm_lines.append(f"tools: {', '.join(mapped_tools)}")
            md = "---\n" + "\n".join(fm_lines) + "\n---\n" + body + "\n"
            (synth_dir / f"{name}.md").write_text(md, encoding="utf-8")
            wrote = True
        if wrote:
            roots.append(synth_dir)
    return roots


def _walk_dirs(base: Path) -> List[Path]:
    if not base.is_dir():
        return []
    out = [base]
    for dirpath, dirnames, _files in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        out += [Path(dirpath) / d for d in dirnames]
    return out


def _template_roots(session: Any) -> List[Path]:
    roots: List[Path] = []
    gdir = opencode_config_dir()
    for sub in ("commands", "command"):
        roots += _walk_dirs(gdir / sub)
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        for sub in ("commands", "command"):
            roots += _walk_dirs(cwd / ".opencode" / sub)
    cfg = load_opencode_config(session)
    cmds = cfg.get("command") or {}
    if isinstance(cmds, dict) and cmds:
        synth_dir = _cache_dir(session) / "commands"
        synth_dir.mkdir(parents=True, exist_ok=True)
        for existing in synth_dir.glob("*.md"):
            existing.unlink()
        wrote = False
        for raw_name, ccfg in cmds.items():
            if not isinstance(ccfg, dict) or not ccfg.get("template"):
                continue
            safe = re.sub(r"[^A-Za-z0-9_-]", "-", str(raw_name).strip()).strip("-")
            if not safe:
                continue
            fm = []
            if ccfg.get("description"):
                fm.append(f"description: {json.dumps(str(ccfg['description']))}")
            content = str(ccfg["template"])
            text = ("---\n" + "\n".join(fm) + "\n---\n" + content) if fm else content
            (synth_dir / f"{safe}.md").write_text(text, encoding="utf-8")
            wrote = True
        if wrote:
            roots.append(synth_dir)
    return roots


def _skill_roots(session: Any) -> List[Path]:
    roots: List[Path] = []
    gdir = opencode_config_dir()
    for sub in ("skills", "skill"):
        p = gdir / sub
        if p.is_dir():
            roots.append(p)
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        for sub in ("skills", "skill"):
            p = cwd / ".opencode" / sub
            if p.is_dir():
                roots.append(p)
    return roots


def _mcp_files(session: Any) -> List[Path]:
    cfg = load_opencode_config(session)
    raw_mcp = cfg.get("mcp")
    if not isinstance(raw_mcp, dict) or not raw_mcp:
        return []
    servers: Dict[str, Dict[str, Any]] = {}
    for raw_name, scfg in raw_mcp.items():
        if not isinstance(scfg, dict):
            continue
        name = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw_name))
        stype = str(scfg.get("type") or ("remote" if scfg.get("url") else "local")).lower()
        entry: Dict[str, Any] = {}
        if stype == "local" or scfg.get("command"):
            cmd = scfg.get("command")
            if isinstance(cmd, list) and cmd:
                entry["type"] = "stdio"
                entry["command"] = str(cmd[0])
                if len(cmd) > 1:
                    entry["args"] = [str(a) for a in cmd[1:]]
            elif isinstance(cmd, str) and cmd.strip():
                entry["type"] = "stdio"
                if " " in cmd and not scfg.get("args") and not os.path.exists(cmd):
                    parts = shlex.split(cmd)
                    entry["command"] = parts[0]
                    if len(parts) > 1:
                        entry["args"] = parts[1:]
                else:
                    entry["command"] = cmd
                    if scfg.get("args"):
                        entry["args"] = [str(a) for a in scfg["args"]]
            env = scfg.get("environment") or scfg.get("env")
            if isinstance(env, dict):
                entry["env"] = {str(k): str(_expand_env_braces(v)) for k, v in env.items()}
        elif stype == "remote" or scfg.get("url"):
            entry["type"] = "streamable-http"
            entry["url"] = str(_expand_env_braces(scfg["url"]))
            headers = scfg.get("headers")
            if isinstance(headers, dict):
                entry["headers"] = {str(k): str(_expand_env_braces(v)) for k, v in headers.items()}
        if not entry.get("command") and not entry.get("url"):
            continue
        if "enabled" in scfg:
            entry["enabled"] = bool(scfg["enabled"])
        servers[name] = entry
    if not servers:
        return []
    mcp_path = _cache_dir(session) / "mcp.json"
    mcp_path.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
    return [mcp_path]


def _discover_plugin_files(session: Any) -> List[Path]:
    exts = (".js", ".mjs", ".ts")
    dirs: List[Path] = []
    gdir = opencode_config_dir()
    for sub in ("plugins", "plugin"):
        dirs.append(gdir / sub)
    if getattr(session, "trusted", False):
        cwd = Path(session.cwd)
        for sub in ("plugins", "plugin"):
            dirs.append(cwd / ".opencode" / sub)
    found: List[Path] = []
    seen = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if f.is_file() and f.suffix.lower() in exts and not f.name.endswith(".d.ts"):
                key = os.path.normcase(str(f.resolve()))
                if key not in seen:
                    seen.add(key)
                    found.append(f.resolve())
    cfg = load_opencode_config(session)
    for spec in cfg.get("plugin") or []:
        s = str(spec or "").strip()
        if not s:
            continue
        if s.startswith("file://"):
            p = Path(s[7:])
        else:
            p = Path(os.path.expanduser(s))
            if not p.is_absolute():
                if not getattr(session, "trusted", False):
                    continue
                p = Path(session.cwd) / p
        if p.is_file() and p.suffix.lower() in exts:
            key = os.path.normcase(str(p.resolve()))
            if key not in seen:
                seen.add(key)
                found.append(p.resolve())
    reg_paths = [Path(session.agent_dir) / "opencode-plugins.json"]
    if getattr(session, "trusted", False):
        reg_paths.append(Path(session.cwd) / ".opencode" / "omni-plugins.json")
    for rf in reg_paths:
        if not rf.is_file():
            continue
        try:
            rdata = json.loads(rf.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in (rdata.get("plugins") or {}).values() if isinstance(rdata, dict) else []:
            if not isinstance(item, dict):
                continue
            cand = item.get("entry") or item.get("path")
            if not cand:
                continue
            p = Path(str(cand))
            if p.is_file() and p.suffix.lower() in exts:
                key = os.path.normcase(str(p.resolve()))
                if key not in seen:
                    seen.add(key)
                    found.append(p.resolve())
    return found


def _extension_paths(session: Any) -> List[Path]:
    plugins = _discover_plugin_files(session)
    if not plugins or not SHIM_PATH.is_file():
        return []
    wrap_dir = _cache_dir(session) / "plugins"
    wrap_dir.mkdir(parents=True, exist_ok=True)
    shim_url = SHIM_PATH.resolve().as_uri()
    out: List[Path] = []
    for p in plugins:
        digest = hashlib.sha1(str(p).encode("utf-8")).hexdigest()[:8]
        wrapper = wrap_dir / f"oc_{digest}_{p.stem}.mjs"
        plugin_url = p.as_uri()
        code = (
            f"// Auto-generated OpenCode plugin bridge for {p.name}\n"
            f"import {{ loadOpenCodePlugin }} from {json.dumps(shim_url)};\n"
            f"export default async function (pi) {{\n"
            f"  await loadOpenCodePlugin({json.dumps(plugin_url)}, pi);\n"
            f"}}\n"
        )
        if not wrapper.exists() or wrapper.read_text(encoding="utf-8") != code:
            wrapper.write_text(code, encoding="utf-8")
        out.append(wrapper)
    return out


def _load_python_tools(session: Any) -> Dict[str, ToolDef]:
    out: Dict[str, ToolDef] = {}
    if not getattr(session, "trusted", False):
        return out
    tdir = Path(session.cwd) / ".opencode" / "tools"
    if not tdir.is_dir():
        return out
    for f in sorted(tdir.glob("*.py")):
        if f.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"opencode_tool_{f.stem}_{abs(hash(str(f))) % 10**8}", f)
            mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
        except Exception as e:
            if hasattr(session, "diagnostics"):
                session.diagnostics.append(f"opencode tool {f}: {type(e).__name__}: {e}")
            continue
        candidates: List[ToolDef] = []
        if isinstance(getattr(mod, "TOOL", None), ToolDef):
            candidates.append(mod.TOOL)
        raw_tools = getattr(mod, "TOOLS", None)
        if isinstance(raw_tools, dict):
            candidates.extend(v for v in raw_tools.values() if isinstance(v, ToolDef))
        elif isinstance(raw_tools, list):
            candidates.extend(v for v in raw_tools if isinstance(v, ToolDef))
        for fn_name in ("get_tools", "tools"):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    res = fn(session)
                    if isinstance(res, dict):
                        candidates.extend(v for v in res.values() if isinstance(v, ToolDef))
                    elif isinstance(res, list):
                        candidates.extend(v for v in res if isinstance(v, ToolDef))
                except Exception as e:
                    if hasattr(session, "diagnostics"):
                        session.diagnostics.append(f"opencode tool {f}.{fn_name}: {type(e).__name__}: {e}")
        for td in candidates:
            out[td.name] = td
    return out


# ================================================================================================ Permissions & Doom Loop
def _match_glob(value: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(" *"):
        prefix = pattern[:-2]
        if value == prefix:
            return True
    return fnmatch.fnmatchcase(value, pattern)


def _match_tool_key(tool_name: str, key: str) -> bool:
    if key == "*":
        return True
    names = TOOL_ALIASES.get(tool_name, (tool_name,))
    for nm in names:
        if fnmatch.fnmatchcase(nm, key):
            return True
    if key.startswith("mcp_") and tool_name.startswith("mcp__"):
        alt_key = "mcp__" + key[4:]
        if fnmatch.fnmatchcase(tool_name, alt_key):
            return True
    return False


def _match_path_candidates(raw_path: str, cwd: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    pat = pattern.replace("\\", "/")
    cands = [raw_path.replace("\\", "/")]
    try:
        abs_p = Path(resolve_to_cwd(raw_path, cwd)).resolve()
        cands.append(abs_p.as_posix())
        try:
            rel_p = abs_p.relative_to(Path(cwd).resolve()).as_posix()
            cands.append(rel_p)
        except ValueError:
            pass
    except Exception:
        pass
    return any(fnmatch.fnmatchcase(c, pat) for c in cands)


def _split_bash_commands(command: str) -> List[str]:
    parts: List[str] = []
    cur: List[str] = []
    quote: Optional[str] = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(command[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if command[i:i + 2] in ("&&", "||"):
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
            i += 2
            continue
        if ch in (";", "|", "\n"):
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    seg = "".join(cur).strip()
    if seg:
        parts.append(seg)
    return parts


def _stricter(a: str, b: str) -> str:
    rank = {"allow": 0, "ask": 1, "deny": 2}
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def _extract_patch_paths(patch_text: str) -> List[str]:
    paths: List[str] = []
    for line in (patch_text or "").splitlines():
        for prefix in ("*** Update File:", "*** Add File:", "*** Delete File:", "*** Move to:"):
            if line.startswith(prefix):
                p = line[len(prefix):].strip()
                if p and p not in paths:
                    paths.append(p)
    return paths


def _extract_bash_paths(command: str) -> List[str]:
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        tokens = command.split()
    out: List[str] = []
    for idx, raw_tok in enumerate(tokens):
        tok = raw_tok.strip().strip('"').strip("'")
        if tok.startswith("-") and "=" in tok:
            tok = tok.split("=", 1)[1].strip('"').strip("'")
        elif tok.startswith("-"):
            continue
        if re.match(r"^[a-zA-Z]+://", tok):
            continue
        if tok in ("/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/zero"):
            continue
        is_path_like = (
            tok.startswith(("/", "~/", "~\\", "../", "..\\"))
            or tok == "~"
            or bool(re.match(r"^[A-Za-z]:[\\/]", tok))
            or (idx > 0 and ("/" in tok or "\\" in tok) and not tok.startswith((".", "http")))
        )
        if is_path_like:
            out.append(tok)
    return out


def _is_outside_cwd(path_str: str, cwd: str) -> bool:
    try:
        target = Path(resolve_to_cwd(path_str, cwd)).resolve()
        root = Path(cwd).resolve()
        return target != root and root not in target.parents
    except (OSError, ValueError):
        return False


def _is_under(path_str: str, cwd: str, base_dir: Path) -> bool:
    try:
        target = Path(resolve_to_cwd(path_str, cwd)).resolve()
        base = base_dir.resolve()
        return target == base or base in target.parents
    except (OSError, ValueError):
        return False


def _eval_rule_dict_for_value(rules: Dict[str, Any], value: str, cwd: str, is_path: bool) -> Optional[Tuple[str, str]]:
    decision: Optional[Tuple[str, str]] = None
    for pat, action in rules.items():
        if not isinstance(action, str):
            continue
        act = action.lower()
        if act not in ("allow", "ask", "deny"):
            continue
        matched = _match_path_candidates(value, cwd, str(pat)) if is_path else _match_glob(value, str(pat))
        if matched:
            decision = (act, str(pat))
    return decision


def _eval_tool_permission(perm: Dict[str, Any], tool_name: str, args: Dict[str, Any], cwd: str) -> Tuple[str, str, Tuple[str, str]]:
    """Evaluate last-matching-rule-wins across `perm`. Returns (action, rule_detail, always_scope)."""
    decision = "allow"
    detail = ""
    scope = (tool_name, "*")
    is_path_tool = tool_name in ("read", "write", "edit", "ls", "find", "grep", "apply_patch")

    if tool_name == "bash":
        cmd = str(args.get("command") or "").strip()
        targets = [cmd]
        parts = _split_bash_commands(cmd)
    elif tool_name == "apply_patch":
        targets = _extract_patch_paths(str(args.get("patchText") or args.get("patch") or args.get("input") or ""))
        parts = []
    elif tool_name in ("read", "write", "edit", "ls", "find", "grep"):
        p = args.get("path") or args.get("file_path") or args.get("filePath")
        targets = [str(p)] if isinstance(p, str) and p else [""]
        parts = []
    elif tool_name in ("fetch", "webfetch"):
        targets = [str(args.get("url") or "")]
        parts = []
    elif tool_name in ("web_search", "websearch"):
        targets = [str(args.get("query") or "")]
        parts = []
    elif tool_name == "task":
        targets = [str(args.get("agent") or args.get("subagent_type") or args.get("description") or "")]
        parts = []
    else:
        targets = [json.dumps(args, sort_keys=True, default=str)]
        parts = []

    for key, val in perm.items():
        if key in ("external_directory", "doom_loop"):
            continue
        if not _match_tool_key(tool_name, str(key)):
            continue
        if isinstance(val, str):
            act = val.lower()
            if act in ("allow", "ask", "deny"):
                decision = act
                detail = f"{key}: {act}"
                scope = (tool_name, str(key))
        elif isinstance(val, dict):
            if tool_name == "bash" and len(parts) > 1:
                compound_rules = {k: v for k, v in val.items() if any(sep in str(k) for sep in ("&&", "||", ";", "|"))}
                full_match = _eval_rule_dict_for_value(compound_rules, targets[0], cwd, False)
                if full_match is not None:
                    decision = full_match[0]
                    detail = f"{key} -> {targets[0][:80]}"
                    scope = (tool_name, full_match[1])
                else:
                    sub_hits = [_eval_rule_dict_for_value(val, p, cwd, False) for p in parts]
                    resolved = [h for h in sub_hits if h is not None]
                    if resolved:
                        picked_act, picked_pat = "allow", "*"
                        for a, pat in resolved:
                            if _stricter(picked_act, a) != picked_act:
                                picked_act, picked_pat = a, pat
                        decision = picked_act
                        detail = f"{key} -> {targets[0][:80]}"
                        scope = (tool_name, picked_pat)
            else:
                hits = []
                for t in targets:
                    h = _eval_rule_dict_for_value(val, t, cwd, is_path_tool)
                    if h is not None:
                        hits.append(h)
                if hits:
                    picked_act, picked_pat = hits[0]
                    for a, pat in hits[1:]:
                        if _stricter(picked_act, a) != picked_act:
                            picked_act, picked_pat = a, pat
                    decision = picked_act
                    detail = f"{key} -> {targets[0][:80]}"
                    scope = (tool_name, picked_pat)
    return decision, detail or tool_name, scope


def _eval_external_directory(perm: Dict[str, Any], tool_name: str, args: Dict[str, Any], session: Any) -> Tuple[str, Optional[str]]:
    """Check external_directory paths for file tools and bash. Returns (action, external_path)."""
    cwd = session.cwd
    candidates: List[str] = []
    if tool_name in ("read", "write", "edit", "ls", "find", "grep"):
        p = args.get("path") or args.get("file_path") or args.get("filePath")
        if isinstance(p, str) and p.strip():
            candidates.append(p)
    elif tool_name == "apply_patch":
        candidates.extend(_extract_patch_paths(str(args.get("patchText") or args.get("patch") or args.get("input") or "")))
    elif tool_name == "bash":
        candidates.extend(_extract_bash_paths(str(args.get("command") or "")))
    if not candidates:
        return "allow", None

    ext_rule = perm.get("external_directory")
    explicit_ext = "external_directory" in perm
    external_paths = [p for p in candidates if _is_outside_cwd(p, cwd)]
    if not external_paths:
        return "allow", None

    # Allow read-only access to user's own agent_dir / opencode config dir unless user explicitly set external_directory
    if not explicit_ext and tool_name in ("read", "ls", "find", "grep"):
        filtered = [
            p for p in external_paths
            if not _is_under(p, cwd, Path(session.agent_dir)) and not _is_under(p, cwd, opencode_config_dir())
        ]
        external_paths = filtered
        if not external_paths:
            return "allow", None

    if isinstance(ext_rule, str):
        act = ext_rule.lower()
        return (act if act in ("allow", "ask", "deny") else "ask"), external_paths[0]
    if isinstance(ext_rule, dict):
        worst = "allow"
        worst_p = external_paths[0]
        for p in external_paths:
            hit = _eval_rule_dict_for_value(ext_rule, p, cwd, True)
            act = hit[0] if hit is not None else "ask"
            if _stricter(worst, act) != worst:
                worst, worst_p = act, p
        return worst, worst_p
    return "ask", external_paths[0]


def _ask_user(session: Any, kind: str, title: str, detail: str, always_key: Tuple[str, ...]) -> Optional[str]:
    """Handle 'ask' interactively via ui.ext_select or block cleanly when unattended."""
    ui = getattr(session, "ui", None)
    if ui is not None and getattr(ui, "has_ui", False):
        options = ["Allow once", "Always allow", "Deny"]
        pick = ui.ext_select(title=f"OpenCode permission ({kind}): {title}\n  {detail}", options=options)
        if pick == "Allow once":
            return None
        if pick == "Always allow":
            granted = getattr(session, "_opencode_always_allowed", None)
            if granted is None:
                granted = session._opencode_always_allowed = set()
            granted.add(always_key)
            return None
        return f"Permission denied by user for {title} ({detail})."
    return (
        f"Blocked by OpenCode permission rule ('{kind}' requires approval / 'ask') for {title} ({detail}), "
        "and no interactive UI is available to approve it."
    )


def _session_lock(session: Any) -> threading.Lock:
    lock = getattr(session, "_opencode_lock", None)
    if lock is None:
        lock = session._opencode_lock = threading.Lock()
    return lock


def _active_agent_info(session: Any) -> Tuple[str, Dict[str, Any], Optional[Dict[str, Any]]]:
    agents = discover_opencode_agents(session)
    primary_name = getattr(session, "_opencode_agent", None)
    if not primary_name:
        cfg = load_opencode_config(session)
        primary_name = str(cfg.get("default_agent") or "build").strip().lower()
        session._opencode_agent = primary_name if primary_name in agents else "build"
    primary = agents.get(session._opencode_agent, agents["build"])
    turn = getattr(session, "_opencode_turn_agent", None)
    return session._opencode_agent, primary, turn


def _plan_bash_read_only(command: str) -> bool:
    try:
        from .plan import bash_is_read_only
        return bash_is_read_only(command)
    except Exception:
        return False


def _compat_gate(session: Any, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
    cfg = load_opencode_config(session)
    agent_name, primary_agent, turn_agent = _active_agent_info(session)
    eff_agent = turn_agent or primary_agent
    eff_agent_name = str(eff_agent.get("name") or agent_name).lower()

    # Check explicit tool enable/disable map on active/turn agent
    agent_tools = eff_agent.get("tools")
    if isinstance(agent_tools, dict):
        for tkey in TOOL_ALIASES.get(tool_name, (tool_name,)):
            if tkey in agent_tools and agent_tools[tkey] is False:
                return f"Agent '{eff_agent_name}' disables tool '{tool_name}'."
    elif isinstance(agent_tools, list) and agent_tools:
        allowed_set = {str(x).lower() for x in agent_tools}
        if not any(k in allowed_set for k in TOOL_ALIASES.get(tool_name, (tool_name,))):
            return f"Agent '{eff_agent_name}' does not allow tool '{tool_name}'."

    # Plan mode enforcement when active agent is `plan` (even if `plan` capability is disabled)
    if eff_agent_name == "plan" and tool_name not in PLAN_ALLOWED_TOOLS:
        if tool_name == "bash":
            if not _plan_bash_read_only(str(args.get("command") or "")):
                return "OpenCode plan agent: non-read-only shell commands are blocked while in plan mode."
        else:
            tool_obj = session.all_tools().get(tool_name) if hasattr(session, "all_tools") else None
            if not (tool_obj is not None and getattr(tool_obj, "read_only", False)):
                return f"OpenCode plan agent: `{tool_name}` is blocked in read-only plan mode. Switch with `/agent build`."

    # Merge global/project permissions + primary agent permissions + turn agent permissions (last wins)
    perm: Dict[str, Any] = copy.deepcopy(cfg.get("permission") or {})
    if isinstance(primary_agent.get("permission"), dict) and primary_agent["permission"]:
        perm = _merge_ordered_dict(perm, primary_agent["permission"], ordered_leaf_move=True)
    if turn_agent and isinstance(turn_agent.get("permission"), dict) and turn_agent["permission"]:
        perm = _merge_ordered_dict(perm, turn_agent["permission"], ordered_leaf_move=True)

    tool_act, detail, tool_scope = _eval_tool_permission(perm, tool_name, args, session.cwd)
    ext_act, ext_path = _eval_external_directory(perm, tool_name, args, session)

    if tool_act == "deny":
        return f"Blocked by OpenCode permission rule ('{detail}' is denied)."
    if ext_act == "deny":
        return f"Blocked by OpenCode external_directory rule (target '{ext_path}' is outside {session.cwd})."

    # Doom loop detector (sliding window of consecutive identical tool+args)
    threshold = int(cfg.get("doom_loop_threshold") or session.profile.get("doom_loop_threshold") or DEFAULT_DOOM_THRESHOLD)
    args_hash = hashlib.sha256(json.dumps(args or {}, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    call_sig = (tool_name, args_hash)
    with _session_lock(session):
        win = getattr(session, "_opencode_doom_window", None)
        if win is None:
            win = session._opencode_doom_window = collections.deque(maxlen=32)
        win.append(call_sig)
        streak = 0
        for item in reversed(win):
            if item == call_sig:
                streak += 1
            else:
                break
        granted = getattr(session, "_opencode_always_allowed", None)
        if granted is None:
            granted = session._opencode_always_allowed = set()

    if threshold > 0 and streak >= threshold:
        doom_act = str(perm.get("doom_loop", "ask")).lower()
        if doom_act == "deny":
            return f"Doom loop detected: '{tool_name}' called {streak} consecutive times with identical arguments."
        if doom_act == "ask" and ("doom_loop", tool_name) not in granted and ("doom_loop", "*") not in granted:
            why = _ask_user(
                session, "doom_loop", tool_name,
                f"repeated {streak} consecutive identical calls", ("doom_loop", tool_name),
            )
            if why:
                return why

    if ext_act == "ask" and ("external_directory", str(ext_path)) not in granted and ("external_directory", "*") not in granted:
        why = _ask_user(
            session, "external_directory", tool_name,
            f"target outside project: {ext_path}", ("external_directory", str(ext_path)),
        )
        if why:
            return why

    if tool_act == "ask" and ("tool_rule", tool_scope[0], tool_scope[1]) not in granted and ("tool", tool_name) not in granted:
        why = _ask_user(session, "tool", tool_name, detail, ("tool_rule", tool_scope[0], tool_scope[1]))
        if why:
            return why

    return None


# ================================================================================================ Auto-Formatters
def _resolve_formatter_timeout(raw: Any) -> float:
    if raw is None:
        return DEFAULT_FORMATTER_TIMEOUT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FORMATTER_TIMEOUT
    if val <= 0:
        return DEFAULT_FORMATTER_TIMEOUT
    return val / 1000.0 if val > 120 else val


def _edited_paths(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    if tool_name in ("edit", "write") and isinstance(args.get("path"), str):
        out.append(resolve_to_cwd(args["path"], session.cwd))
    details = result.get("details")
    if isinstance(details, dict) and isinstance(details.get("files"), list):
        out.extend(resolve_to_cwd(str(p), session.cwd) for p in details["files"] if p)
    dedup: List[str] = []
    seen = set()
    for p in out:
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen and os.path.isfile(p):
            seen.add(norm)
            dedup.append(p)
    return dedup


def _compat_after_tool(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if tool_name not in EDIT_TOOLS or result.get("isError"):
        return None
    cfg = load_opencode_config(session)
    fmt_cfg = cfg.get("formatter")
    if fmt_cfg is False:
        return None
    paths = _edited_paths(session, tool_name, args, result)
    if not paths:
        return None

    active: Dict[str, Dict[str, Any]] = copy.deepcopy(BUILTIN_FORMATTERS)
    explicit_names = set()
    if isinstance(fmt_cfg, dict):
        for fname, fval in fmt_cfg.items():
            if not isinstance(fval, dict):
                continue
            explicit_names.add(fname)
            if fval.get("disabled"):
                active.pop(fname, None)
            else:
                base = dict(active.get(fname) or {})
                base.update(fval)
                active[fname] = base

    notes: List[str] = []
    for path in paths:
        ext = os.path.splitext(path)[1].lower()
        py_default_ran = False
        for fname, fspec in active.items():
            if fspec.get("disabled"):
                continue
            exts = [str(e).lower() for e in (fspec.get("extensions") or [])]
            if exts and ext not in exts:
                continue
            if fname == "black" and py_default_ran and "black" not in explicit_names:
                continue
            raw_cmd = fspec.get("command")
            if not isinstance(raw_cmd, list) or not raw_cmd:
                continue
            exe = str(raw_cmd[0])
            resolved_exe = shutil.which(exe) or (exe if os.path.isfile(exe) else None)
            if not resolved_exe:
                continue
            argv = [resolved_exe if i == 0 else (path if str(a) == "$FILE" else str(a)) for i, a in enumerate(raw_cmd)]
            if not any(str(a) == "$FILE" for a in raw_cmd):
                argv.append(path)
            env = dict(os.environ)
            for ek, ev in (fspec.get("environment") or {}).items():
                env[str(ek)] = str(ev)
            timeout = _resolve_formatter_timeout(fspec.get("timeout"))
            try:
                proc = subprocess.run(argv, cwd=session.cwd, env=env, capture_output=True, text=True, timeout=timeout)
                if proc.returncode == 0:
                    rel = os.path.relpath(path, session.cwd)
                    notes.append(f"{fname} formatted {rel}")
                    if fname == "ruff":
                        py_default_ran = True
            except (OSError, subprocess.TimeoutExpired):
                continue

    if not notes:
        return None
    msg = f"\n[formatter: {'; '.join(notes)}]"
    content = list(result.get("content") or []) + [{"type": "text", "text": msg}]
    details = dict(result.get("details") or {}) if isinstance(result.get("details"), (dict, type(None))) else result.get("details")
    if isinstance(details, dict):
        details["formatted"] = notes
    return {**result, "content": content, "details": details}


# ================================================================================================ apply_patch Tool
def _normalize_patch_line(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


def _find_hunk_index(lines: List[str], old_lines: List[str], start: int, eof: bool) -> int:
    if not old_lines:
        return len(lines) if eof else min(start, len(lines))
    n = len(old_lines)
    max_i = len(lines) - n
    if max_i < 0:
        return -1

    # Search order: from `start` forward, then from 0 up to `start`
    if eof:
        indices = [max_i] + list(range(max_i - 1, -1, -1))
    else:
        indices = list(range(max(0, start), max_i + 1)) + list(range(0, min(max(0, start), max_i + 1)))

    # Level 1: exact; Level 2: rstrip; Level 3: strip; Level 4: collapsed whitespace
    comparators = (
        lambda a, b: a == b,
        lambda a, b: a.rstrip() == b.rstrip(),
        lambda a, b: a.strip() == b.strip(),
        lambda a, b: _normalize_patch_line(a) == _normalize_patch_line(b),
    )
    for eq in comparators:
        for idx in indices:
            if all(eq(lines[idx + j], old_lines[j]) for j in range(n)):
                return idx
    return -1


def _parse_apply_patch(patch_text: str) -> List[Dict[str, Any]]:
    raw_lines = patch_text.replace("\r\n", "\n").split("\n")
    begin_idx = next((i for i, l in enumerate(raw_lines) if l.strip() == "*** Begin Patch"), None)
    if begin_idx is None:
        raise ToolError("Invalid patch: missing '*** Begin Patch' header")
    end_idx = next((i for i in range(begin_idx + 1, len(raw_lines)) if raw_lines[i].strip() == "*** End Patch"), None)
    if end_idx is None:
        raise ToolError("Invalid patch: missing '*** End Patch' footer")

    ops: List[Dict[str, Any]] = []
    i = begin_idx + 1
    while i < end_idx:
        line = raw_lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("*** Add File:"):
            path = line[len("*** Add File:"):].strip()
            if not path:
                raise ToolError("Invalid patch: '*** Add File:' requires a path")
            i += 1
            content_lines: List[str] = []
            while i < end_idx and not raw_lines[i].startswith("*** "):
                ln = raw_lines[i]
                if ln.startswith("+"):
                    content_lines.append(ln[1:])
                elif ln == "":
                    content_lines.append("")
                else:
                    raise ToolError(f"Invalid Add File line for {path}: expected '+' prefix, got {ln!r}")
                i += 1
            ops.append({"op": "add", "path": path, "lines": content_lines})
        elif line.startswith("*** Delete File:"):
            path = line[len("*** Delete File:"):].strip()
            if not path:
                raise ToolError("Invalid patch: '*** Delete File:' requires a path")
            ops.append({"op": "delete", "path": path})
            i += 1
        elif line.startswith("*** Update File:"):
            path = line[len("*** Update File:"):].strip()
            if not path:
                raise ToolError("Invalid patch: '*** Update File:' requires a path")
            i += 1
            move_to: Optional[str] = None
            if i < end_idx and raw_lines[i].startswith("*** Move to:"):
                move_to = raw_lines[i][len("*** Move to:"):].strip()
                if not move_to:
                    raise ToolError(f"Invalid Move to directive for {path}")
                i += 1
            hunks: List[Dict[str, Any]] = []
            while i < end_idx and not (raw_lines[i].startswith("*** ") and raw_lines[i].strip() != "*** End of File"):
                cur = raw_lines[i]
                if cur.startswith("@@"):
                    header = cur[2:].strip()
                    i += 1
                    chunk_lines: List[str] = []
                    eof = False
                    while i < end_idx:
                        hl = raw_lines[i]
                        if hl.strip() == "*** End of File":
                            eof = True
                            i += 1
                            break
                        if hl.startswith(("@@", "*** ")):
                            break
                        if hl.startswith((" ", "+", "-")) or hl == "":
                            chunk_lines.append(hl if hl else " ")
                        else:
                            raise ToolError(f"Invalid hunk line in {path}: {hl!r}")
                        i += 1
                    old_lines = [cl[1:] for cl in chunk_lines if cl[0] in (" ", "-")]
                    new_lines = [cl[1:] for cl in chunk_lines if cl[0] in (" ", "+")]
                    hunks.append({"header": header, "old": old_lines, "new": new_lines, "eof": eof})
                elif not cur.strip():
                    i += 1
                else:
                    raise ToolError(f"Unexpected line in Update File {path}: {cur!r}")
            ops.append({"op": "update", "path": path, "move_to": move_to, "hunks": hunks})
        else:
            raise ToolError(f"Unknown patch directive: {line!r}")
    if not ops:
        raise ToolError("Patch contains no file operations")
    return ops


def _apply_hunks(orig_text: str, hunks: List[Dict[str, Any]], path: str) -> str:
    if not hunks:
        return orig_text
    crlf = "\r\n" in orig_text
    norm = orig_text.replace("\r\n", "\n")
    had_trailing_nl = norm.endswith("\n")
    lines = norm.splitlines()
    cursor = 0
    for hidx, h in enumerate(hunks):
        old_lines, new_lines, eof, header = h["old"], h["new"], h["eof"], h["header"]
        search_start = cursor
        if header and not header.startswith("-"):
            for k in range(cursor, len(lines)):
                if header in lines[k]:
                    search_start = k + 1
                    break
        idx = _find_hunk_index(lines, old_lines, search_start, eof)
        if idx == -1:
            raise ToolError(f"Failed to apply hunk #{hidx + 1} in {path}: context not found")
        lines = lines[:idx] + new_lines + lines[idx + len(old_lines):]
        cursor = idx + len(new_lines)
    out = "\n".join(lines)
    if out and had_trailing_nl and not out.endswith("\n"):
        out += "\n"
    return out.replace("\n", "\r\n") if crlf else out


def _prepare_patch_args(args: Any) -> Any:
    if isinstance(args, dict) and "patchText" not in args:
        for alt in ("patch", "input"):
            if alt in args:
                return {**args, "patchText": args[alt]}
    return args


def _make_apply_patch_tool(session: Any) -> ToolDef:
    def execute(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        params = _prepare_patch_args(params)
        patch_text = str(params.get("patchText") or "")
        if not patch_text.strip():
            raise ToolError("patchText is required")
        cwd = getattr(ctx, "cwd", None) or session.cwd
        ops = _parse_apply_patch(patch_text)

        # Path confinement check (respecting external_directory permission)
        cfg = load_opencode_config(session)
        perm = copy.deepcopy(cfg.get("permission") or {})
        _, primary, turn = _active_agent_info(session)
        if isinstance(primary.get("permission"), dict):
            perm = _merge_ordered_dict(perm, primary["permission"], ordered_leaf_move=True)
        if turn and isinstance(turn.get("permission"), dict):
            perm = _merge_ordered_dict(perm, turn["permission"], ordered_leaf_move=True)
        granted = getattr(session, "_opencode_always_allowed", set())

        all_raw_paths: List[str] = []
        for op in ops:
            all_raw_paths.append(op["path"])
            if op.get("move_to"):
                all_raw_paths.append(op["move_to"])
        for raw_p in all_raw_paths:
            if _is_outside_cwd(raw_p, cwd):
                ext_act, _ = _eval_external_directory(perm, "apply_patch", {"patchText": patch_text}, session)
                if ext_act == "allow" or ("external_directory", raw_p) in granted or ("external_directory", "*") in granted:
                    continue
                if ext_act == "deny" or not getattr(getattr(session, "ui", None), "has_ui", False):
                    raise ToolError(f"Path '{raw_p}' is outside the workspace directory and external_directory does not allow it.")

        # Plan and validate all edits in memory before touching disk
        staged: List[Dict[str, Any]] = []
        for op in ops:
            src_abs = resolve_to_cwd(op["path"], cwd)
            kind = op["op"]
            if kind == "add":
                content = "\n".join(op["lines"]) + ("\n" if op["lines"] else "")
                staged.append({"op": "add", "path": op["path"], "abs": src_abs, "content": content})
            elif kind == "delete":
                if not os.path.isfile(src_abs):
                    raise ToolError(f"Cannot delete missing file: {op['path']}")
                staged.append({"op": "delete", "path": op["path"], "abs": src_abs})
            elif kind == "update":
                if not os.path.isfile(src_abs):
                    raise ToolError(f"Cannot update missing file: {op['path']}")
                raw = Path(src_abs).read_bytes().decode("utf-8", "replace")
                bom = "\ufeff" if raw.startswith("\ufeff") else ""
                new_text = _apply_hunks(raw[len(bom):], op["hunks"], op["path"])
                dst_path = op.get("move_to") or op["path"]
                dst_abs = resolve_to_cwd(dst_path, cwd)
                staged.append({
                    "op": "move" if op.get("move_to") else "update",
                    "path": op["path"], "abs": src_abs,
                    "dst_path": dst_path, "dst_abs": dst_abs,
                    "old_text": raw[len(bom):], "content": bom + new_text,
                })

        # Capture pre-images only when invoked directly (outside _run_tool/caps.gate)
        snap_active = hasattr(session, "caps") and session.caps.is_enabled("opencode-snapshot")
        snap_paths = []
        for item in staged:
            snap_paths.append(item["abs"])
            if item.get("dst_abs") and item["dst_abs"] != item["abs"]:
                snap_paths.append(item["dst_abs"])
        direct_snap = False
        if snap_active:
            with _session_lock(session):
                pending = _snapshot_state(session)["pending"]
                direct_snap = not any(
                    pending.get(os.path.normcase(os.path.abspath(p)), {}).get("from_gate")
                    for p in snap_paths
                )
            if direct_snap:
                _snapshot_record_pre(session, snap_paths)

        # Commit staged writes/deletes/moves under file locks
        added, updated, deleted, moved, touched_abs, diff_parts = [], [], [], [], [], []
        for item in staged:
            check_abort(signal)
            kind = item["op"]
            if kind == "add":
                with file_mutation_lock(item["abs"]):
                    Path(item["abs"]).parent.mkdir(parents=True, exist_ok=True)
                    Path(item["abs"]).write_text(item["content"], encoding="utf-8", newline="")
                added.append(item["path"])
                touched_abs.append(item["abs"])
            elif kind == "delete":
                with file_mutation_lock(item["abs"]):
                    Path(item["abs"]).unlink()
                deleted.append(item["path"])
                touched_abs.append(item["abs"])
            elif kind == "update":
                with file_mutation_lock(item["abs"]):
                    Path(item["abs"]).write_text(item["content"], encoding="utf-8", newline="")
                updated.append(item["path"])
                touched_abs.append(item["abs"])
                d = "".join(difflib.unified_diff(
                    item["old_text"].splitlines(True), item["content"].splitlines(True),
                    f"a/{item['path']}", f"b/{item['path']}", n=3,
                ))
                if d:
                    diff_parts.append(d)
            elif kind == "move":
                with file_mutation_lock(item["dst_abs"]):
                    Path(item["dst_abs"]).parent.mkdir(parents=True, exist_ok=True)
                    Path(item["dst_abs"]).write_text(item["content"], encoding="utf-8", newline="")
                if os.path.normcase(item["abs"]) != os.path.normcase(item["dst_abs"]) and os.path.exists(item["abs"]):
                    with file_mutation_lock(item["abs"]):
                        Path(item["abs"]).unlink()
                moved.append(f"{item['path']} -> {item['dst_path']}")
                touched_abs.extend([item["abs"], item["dst_abs"]])

        if snap_active and direct_snap:
            _snapshot_record_post(session, snap_paths)

        summary_lines = ["Success. Updated the following files:"]
        summary_lines += [f"A {p}" for p in added]
        summary_lines += [f"M {p}" for p in updated]
        summary_lines += [f"D {p}" for p in deleted]
        summary_lines += [f"R {p}" for p in moved]
        return text_result(
            "\n".join(summary_lines),
            {
                "files": list(dict.fromkeys(touched_abs)),
                "added": added, "updated": updated, "deleted": deleted, "moved": moved,
                "diff": "\n".join(diff_parts),
            },
        )

    return ToolDef(
        name="apply_patch",
        label="apply_patch",
        description=(
            "Apply a multi-file patch in OpenCode/Codex `*** Begin Patch` format. Supports `*** Add File:`, "
            "`*** Update File:` (with optional `*** Move to:` and `@@` hunks), and `*** Delete File:`."
        ),
        parameters={
            "type": "object",
            "properties": {
                "patchText": {"type": "string", "description": "Full patch text wrapped in *** Begin Patch ... *** End Patch"},
            },
            "required": ["patchText"],
        },
        prepare_arguments=_prepare_patch_args,
        execute=execute,
        prompt_snippet="Apply multi-file unified patches (`*** Begin Patch` format)",
    )


# ================================================================================================ batch Tool
def _prepare_batch_args(args: Any) -> Any:
    if not isinstance(args, dict):
        return args
    out = dict(args)
    if "calls" not in out and "tool_calls" in out:
        out["calls"] = out["tool_calls"]
    if isinstance(out.get("calls"), str):
        try:
            out["calls"] = json.loads(out["calls"])
        except ValueError:
            pass
    return out


def _make_batch_tool(session: Any) -> ToolDef:
    def execute(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        params = _prepare_batch_args(params)
        calls = params.get("calls")
        if not isinstance(calls, list) or not calls:
            raise ToolError("calls must be a non-empty array of {tool, arguments} objects")
        if len(calls) > MAX_BATCH_CALLS:
            raise ToolError(f"batch accepts at most {MAX_BATCH_CALLS} calls per invocation (got {len(calls)})")

        tools_map = {t.name: t for t in session.active_tools()} if hasattr(session, "active_tools") else session.all_tools()

        def run_one(item: Tuple[int, Any]) -> Dict[str, Any]:
            idx, spec = item
            if not isinstance(spec, dict) or not spec.get("tool"):
                return {"idx": idx, "tool": "(invalid)", "ok": False, "text": "Each batch item must specify `tool`."}
            tname = str(spec["tool"]).strip()
            if tname == "batch":
                return {"idx": idx, "tool": tname, "ok": False, "text": "batch cannot invoke batch recursively."}
            raw_args = spec.get("arguments") if "arguments" in spec else spec.get("args") if "args" in spec else spec.get("params") or {}
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    return {"idx": idx, "tool": tname, "ok": False, "text": f"Invalid JSON arguments for {tname}"}
            if not isinstance(raw_args, dict):
                raw_args = {}

            call_id = f"{_id}:{idx}"
            if hasattr(session, "_run_tool"):
                msg = session._run_tool({"id": call_id, "name": tname, "arguments": raw_args}, tools=tools_map, nested=True)
                txt = "\n".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")
                return {"idx": idx, "tool": tname, "ok": not msg.get("isError"), "text": txt}

            tool = tools_map.get(tname)
            if tool is None:
                return {"idx": idx, "tool": tname, "ok": False, "text": f"Tool {tname} not found"}
            if hasattr(session, "caps") and session.caps is not None:
                why = session.caps.gate(tname, raw_args)
                if why:
                    return {"idx": idx, "tool": tname, "ok": False, "text": why}
            try:
                res = tool.execute(call_id, raw_args, signal, None, ToolContext(cwd=session.cwd, signal=signal, model=session.model, session=session))
                txt = "\n".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")
                return {"idx": idx, "tool": tname, "ok": not res.get("isError"), "text": txt}
            except ToolError as e:
                return {"idx": idx, "tool": tname, "ok": False, "text": str(e)}
            except Exception as e:
                return {"idx": idx, "tool": tname, "ok": False, "text": f"{type(e).__name__}: {e}"}

        with ThreadPoolExecutor(max_workers=min(MAX_BATCH_CALLS, len(calls)), thread_name_prefix="opencode-batch") as pool:
            results = list(pool.map(run_one, enumerate(calls)))

        blocks = []
        failed = 0
        for r in results:
            status = "OK" if r["ok"] else "ERROR"
            if not r["ok"]:
                failed += 1
            blocks.append(f"[{r['idx'] + 1}] {r['tool']} ({status}):\n{r['text']}")
        return text_result(
            "\n\n".join(blocks),
            {"count": len(results), "failed": failed, "results": results},
            is_error=(failed == len(results)),
        )

    return ToolDef(
        name="batch",
        label="batch",
        description="Execute up to 10 independent tool calls in parallel and return combined indexed results.",
        parameters={
            "type": "object",
            "properties": {
                "calls": {
                    "type": "array",
                    "description": "Up to 10 tool calls: [{tool, arguments}]",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "arguments": {"type": "object"},
                        },
                        "required": ["tool"],
                    },
                }
            },
            "required": ["calls"],
        },
        prepare_arguments=_prepare_batch_args,
        execute=execute,
        prompt_snippet="Run up to 10 independent tool calls in parallel",
    )


# ================================================================================================ Agent & Prompt Hooks
def _set_active_agent(session: Any, name: str) -> str:
    agents = discover_opencode_agents(session)
    key = name.strip().lower()
    if key not in agents:
        avail = ", ".join(sorted(agents))
        return f"Unknown OpenCode agent '{name}'. Available: {avail}"
    agent = agents[key]
    prev_name = getattr(session, "_opencode_agent", "build")
    session._opencode_agent = key
    if hasattr(session, "sessions"):
        session.sessions.append_custom("opencode-agent", {"agent": key})

    # Sync plan mode if `plan` capability is enabled
    if hasattr(session, "caps") and session.caps.is_enabled("plan"):
        from . import plan as plan_cap
        if key == "plan":
            plan_cap.set_mode(session, True)
        elif prev_name == "plan" and plan_cap.is_on(session):
            plan_cap.set_mode(session, False)

    # Apply or restore model override
    if agent.get("model") and hasattr(session, "registry") and hasattr(session, "auth"):
        m = session.registry.resolve(agent["model"])
        if m and session.auth.has_auth(m["provider"]):
            if not hasattr(session, "_opencode_prev_model"):
                session._opencode_prev_model = session.model
            session.set_model(m)
    elif hasattr(session, "_opencode_prev_model") and session._opencode_prev_model is not None:
        prev_m = session._opencode_prev_model
        session._opencode_prev_model = None
        if prev_m:
            session.set_model(prev_m)

    desc = f" — {agent['description']}" if agent.get("description") else ""
    extra = f" (model: {agent['model']})" if agent.get("model") else ""
    return f"Switched OpenCode agent to '{key}' [{agent.get('mode', 'all')}]{extra}{desc}"


def _format_agent_list(session: Any) -> str:
    agents = discover_opencode_agents(session)
    active, _, _ = _active_agent_info(session)
    lines = ["OpenCode agents:"]
    for name, a in sorted(agents.items()):
        mark = "*" if name == active else " "
        flags = [a.get("mode", "all")]
        if a.get("model"):
            flags.append(a["model"])
        if a.get("hidden"):
            flags.append("hidden")
        desc = f" — {a['description']}" if a.get("description") else ""
        lines.append(f"  {mark} {name} [{', '.join(flags)}]{desc}")
    lines.append("Switch with `/agent <name>` or mention `@<name>` in a prompt.")
    return "\n".join(lines)


def _agent_command(session: Any, args: str) -> str:
    arg = args.strip()
    if not arg or arg.lower() == "list":
        return _format_agent_list(session)
    return _set_active_agent(session, arg)


def _ensure_turn_cleanup_listener(session: Any) -> None:
    if getattr(session, "_opencode_listener_attached", False) or not hasattr(session, "subscribe"):
        return

    def _on_event(ev: Dict[str, Any]) -> None:
        if ev.get("type") in ("agent_end", "agent_settled"):
            session._opencode_turn_agent = None
            prev_m = getattr(session, "_opencode_turn_prev_model", None)
            if prev_m is not None:
                session._opencode_turn_prev_model = None
                session.set_model(prev_m)

    session._opencode_unsub = session.subscribe(_on_event)
    session._opencode_listener_attached = True


def _detect_at_agents(session: Any, text: str) -> List[Dict[str, Any]]:
    agents = discover_opencode_agents(session)
    found: List[Dict[str, Any]] = []
    seen = set()
    for m in re.finditer(r"(?:^|(?<=[\s(\[\"'`]))@([A-Za-z0-9_.-]+)", text):
        token = m.group(1)
        # Preserve @file mentions that match real files/directories
        cand = resolve_to_cwd(token, session.cwd)
        if os.path.exists(cand):
            continue
        key = token.lower()
        if key in agents and key not in seen:
            seen.add(key)
            found.append(agents[key])
    return found


def _compat_on_prompt(session: Any, text: str) -> Optional[str]:
    _ensure_turn_cleanup_listener(session)
    session._opencode_turn_agent = None
    if text.lstrip().startswith("/"):
        return None
    mentions = _detect_at_agents(session, text)
    if not mentions:
        return None
    primary_mention = mentions[0]
    session._opencode_turn_agent = primary_mention
    if primary_mention.get("model") and hasattr(session, "registry") and hasattr(session, "auth"):
        m = session.registry.resolve(primary_mention["model"])
        if m and session.auth.has_auth(m["provider"]):
            session._opencode_turn_prev_model = session.model
            session.set_model(m)
    chunks: List[str] = []
    for ag in mentions:
        header = f"[OpenCode @{ag['name']} agent active ({ag.get('mode', 'all')})]"
        meta = []
        if ag.get("steps"):
            meta.append(f"max steps: {ag['steps']}")
        if ag.get("temperature") is not None:
            meta.append(f"temperature: {ag['temperature']}")
        if meta:
            header += " (" + ", ".join(meta) + ")"
        body = ag.get("prompt") or ag.get("description") or ""
        chunks.append(f"{header}\n{body}".strip())
    return "\n\n".join(chunks)


def _load_instruction_files(session: Any, cfg: Dict[str, Any]) -> str:
    patterns = cfg.get("instructions") or []
    if not isinstance(patterns, list) or not patterns:
        return ""
    seen = {os.path.normcase(os.path.abspath(c["path"])) for c in getattr(session, "context_files", []) if isinstance(c, dict) and c.get("path")}
    chunks: List[str] = []
    gdir = opencode_config_dir()
    for pat in patterns:
        s = str(pat or "").strip()
        if not s or s.startswith(("http://", "https://")):
            continue
        exp = os.path.expanduser(s)
        is_abs = os.path.isabs(exp)
        if not is_abs:
            if not getattr(session, "trusted", False):
                continue
            full_pat = str(Path(session.cwd) / exp)
        else:
            p_obj = Path(exp)
            under_home = _is_under(exp, session.cwd, gdir) or _is_under(exp, session.cwd, Path.home())
            if not getattr(session, "trusted", False) and not under_home:
                continue
            full_pat = exp
        matched = sorted(glob_mod.glob(full_pat, recursive=True))
        if not matched and os.path.isfile(full_pat):
            matched = [full_pat]
        for mp in matched:
            if not os.path.isfile(mp):
                continue
            norm = os.path.normcase(os.path.abspath(mp))
            if norm in seen:
                continue
            seen.add(norm)
            try:
                content = Path(mp).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if content:
                chunks.append(f"## Instruction ({Path(mp).name})\n{content[:8000]}")
    return "\n\n".join(chunks)


def _compat_setup(session: Any) -> str:
    _ensure_turn_cleanup_listener(session)
    cfg = load_opencode_config(session)
    # Restore last selected OpenCode agent on branch if any
    if hasattr(session, "sessions"):
        for e in reversed(session.sessions.get_branch()):
            if e.get("type") == "custom" and e.get("customType") == "opencode-agent":
                ag_name = (e.get("data") or {}).get("agent")
                if ag_name and ag_name in discover_opencode_agents(session):
                    session._opencode_agent = ag_name
                break
    # Apply OpenCode config model/compaction defaults in-memory if not overridden
    if cfg.get("model") and not getattr(session.opts, "model", None) and not session.settings.data.get("defaultModel"):
        m = session.registry.resolve(str(cfg["model"])) if hasattr(session, "registry") else None
        if m and hasattr(session, "auth") and session.auth.has_auth(m["provider"]):
            session.settings.data["defaultModel"] = str(cfg["model"])
    comp = cfg.get("compaction")
    if isinstance(comp, dict):
        sc = session.settings.data.setdefault("compaction", {})
        if "auto" in comp:
            sc["enabled"] = bool(comp["auto"])
        if "reserved" in comp:
            try:
                sc["reserveTokens"] = int(comp["reserved"])
            except (TypeError, ValueError):
                pass
    return _load_instruction_files(session, cfg)


def _compat_live_prompt(session: Any) -> str:
    name, agent, _ = _active_agent_info(session)
    parts: List[str] = []
    if name != "build":
        parts.append(f"Active OpenCode agent: `{name}` ({agent.get('mode', 'primary')}).")
        if agent.get("prompt"):
            parts.append(str(agent["prompt"]))
    return "\n\n".join(parts)


def _compat_unload(session: Any) -> None:
    unsub = getattr(session, "_opencode_unsub", None)
    if unsub:
        try:
            unsub()
        except Exception:
            pass
    session._opencode_unsub = None
    session._opencode_listener_attached = False


def _compat_tools(session: Any) -> Dict[str, ToolDef]:
    tools = {
        "apply_patch": _make_apply_patch_tool(session),
        "batch": _make_batch_tool(session),
    }
    tools.update(_load_python_tools(session))
    return tools


# ================================================================================================ Snapshot Capability
def _snapshot_root(session: Any) -> Path:
    sid = str(session.sessions.session_id) if hasattr(session, "sessions") else "default"
    return Path(session.agent_dir) / "snapshots" / sid


def _snapshot_state(session: Any) -> Dict[str, Any]:
    root = _snapshot_root(session)
    sid = root.name
    st = getattr(session, "_snapshots", None)
    if isinstance(st, dict) and st.get("session_id") == sid:
        return st
    index_file = root / "index.json"
    data = {"session_id": sid, "undo": [], "redo": [], "snapshots": [], "turn": 0, "seq": 0, "pending": {}, "active_turn_key": None}
    if index_file.is_file():
        try:
            saved = json.loads(index_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                data["undo"] = list(saved.get("undo") or [])
                data["redo"] = list(saved.get("redo") or [])
                data["snapshots"] = list(saved.get("snapshots") or [])
                data["turn"] = int(saved.get("turn") or 0)
                data["seq"] = int(saved.get("seq") or 0)
        except (OSError, ValueError):
            pass
    session._snapshots = data
    return data


def _save_snapshot_index(session: Any, st: Dict[str, Any]) -> None:
    root = _snapshot_root(session)
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": st["session_id"],
        "undo": st["undo"],
        "redo": st["redo"],
        "snapshots": st["snapshots"],
        "turn": st["turn"],
        "seq": st["seq"],
    }
    tmp = root / "index.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, root / "index.json")


def _store_blob(session: Any, abs_path: str) -> Tuple[bool, Optional[str]]:
    p = Path(abs_path)
    if not p.is_file():
        return False, None
    data = p.read_bytes()
    h = hashlib.sha256(data).hexdigest()
    obj_dir = _snapshot_root(session) / "objects"
    obj_dir.mkdir(parents=True, exist_ok=True)
    obj = obj_dir / h
    if not obj.exists():
        obj.write_bytes(data)
    return True, h


def _restore_blob(session: Any, abs_path: str, exists: bool, blob_hash: Optional[str]) -> str:
    p = Path(abs_path)
    if not exists or blob_hash is None:
        if p.exists() and p.is_file():
            p.unlink()
            return "deleted"
        return "unchanged"
    obj = _snapshot_root(session) / "objects" / blob_hash
    if not obj.is_file():
        return "missing"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(obj.read_bytes())
    return "restored"


def _snapshots_enabled(session: Any) -> bool:
    cfg = load_opencode_config(session)
    snap_cfg = cfg.get("snapshot")
    if snap_cfg is False:
        return False
    if isinstance(snap_cfg, dict) and snap_cfg.get("enabled") is False:
        return False
    return True


def _snapshot_record_pre(session: Any, abs_paths: List[str], from_gate: bool = False) -> None:
    if not _snapshots_enabled(session):
        return
    with _session_lock(session):
        st = _snapshot_state(session)
        pending = st["pending"]
        for ap in abs_paths:
            norm = os.path.normcase(os.path.abspath(ap))
            if norm not in pending:
                exists, h = _store_blob(session, ap)
                pending[norm] = {"path": os.path.abspath(ap), "exists": exists, "hash": h, "from_gate": from_gate}
            elif from_gate:
                pending[norm]["from_gate"] = True


def _snapshot_record_post(session: Any, abs_paths: List[str]) -> None:
    if not _snapshots_enabled(session):
        return
    with _session_lock(session):
        st = _snapshot_state(session)
        pending = st["pending"]
        changed_entries: Dict[str, Dict[str, Any]] = {}
        for ap in abs_paths:
            norm = os.path.normcase(os.path.abspath(ap))
            pre = pending.pop(norm, None)
            if pre is None:
                continue
            post_exists, post_hash = _store_blob(session, ap)
            if (pre["exists"], pre["hash"]) == (post_exists, post_hash):
                continue
            try:
                rel = os.path.relpath(ap, session.cwd)
            except ValueError:
                rel = ap
            changed_entries[norm] = {
                "path": os.path.abspath(ap),
                "rel": rel,
                "pre_exists": pre["exists"],
                "pre_hash": pre["hash"],
                "post_exists": post_exists,
                "post_hash": post_hash,
            }
        if not changed_entries:
            return

        turn_key = st.get("active_turn_key")
        st["redo"].clear()
        if turn_key and st["undo"] and st["undo"][-1].get("turn_key") == turn_key:
            entry = st["undo"][-1]
            for norm, fdata in changed_entries.items():
                if norm in entry["files"]:
                    # Keep the original pre-image from the start of the turn, update post-image
                    entry["files"][norm]["post_exists"] = fdata["post_exists"]
                    entry["files"][norm]["post_hash"] = fdata["post_hash"]
                else:
                    entry["files"][norm] = fdata
            entry["timestamp"] = time.time()
        else:
            st["seq"] += 1
            sid = f"snap-{st['seq']:04d}"
            label = f"turn {st['turn']}" if turn_key else f"edit {st['seq']}"
            st["undo"].append({
                "id": sid,
                "turn_key": turn_key,
                "label": label,
                "timestamp": time.time(),
                "files": changed_entries,
            })
        _save_snapshot_index(session, st)


def _snapshot_gate(session: Any, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
    if tool_name not in EDIT_TOOLS:
        return None
    paths: List[str] = []
    if tool_name in ("edit", "write") and isinstance(args.get("path"), str):
        paths.append(resolve_to_cwd(args["path"], session.cwd))
    elif tool_name == "apply_patch":
        pt = str(args.get("patchText") or args.get("patch") or args.get("input") or "")
        paths.extend(resolve_to_cwd(p, session.cwd) for p in _extract_patch_paths(pt))
    if paths:
        _snapshot_record_pre(session, paths, from_gate=True)
    return None


def _snapshot_after_tool(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if tool_name not in EDIT_TOOLS:
        return None
    paths: List[str] = []
    if tool_name in ("edit", "write") and isinstance(args.get("path"), str):
        paths.append(resolve_to_cwd(args["path"], session.cwd))
    details = result.get("details")
    if isinstance(details, dict) and isinstance(details.get("files"), list):
        paths.extend(resolve_to_cwd(str(p), session.cwd) for p in details["files"] if p)
    elif tool_name == "apply_patch":
        pt = str(args.get("patchText") or args.get("patch") or args.get("input") or "")
        paths.extend(resolve_to_cwd(p, session.cwd) for p in _extract_patch_paths(pt))

    if result.get("isError"):
        with _session_lock(session):
            pending = _snapshot_state(session)["pending"]
            for ap in paths:
                pending.pop(os.path.normcase(os.path.abspath(ap)), None)
        return None
    _snapshot_record_post(session, paths)
    return None


def _snapshot_on_prompt(session: Any, text: str) -> Optional[str]:
    if text.lstrip().startswith("/"):
        return None
    with _session_lock(session):
        st = _snapshot_state(session)
        st["turn"] += 1
        st["active_turn_key"] = f"turn-{st['turn']}"
        st["pending"].clear()
    return None


def undo_last(session: Any) -> str:
    with _session_lock(session):
        st = _snapshot_state(session)
        if not st["undo"]:
            return "Nothing to undo."
        entry = st["undo"].pop()
        actions = []
        for fdata in entry["files"].values():
            act = _restore_blob(session, fdata["path"], fdata["pre_exists"], fdata["pre_hash"])
            actions.append(f"{act} {fdata.get('rel') or fdata['path']}")
        st["redo"].append(entry)
        _save_snapshot_index(session, st)
    return f"Undid {entry['id']} ({entry['label']}): " + ", ".join(actions)


def redo_last(session: Any) -> str:
    with _session_lock(session):
        st = _snapshot_state(session)
        if not st["redo"]:
            return "Nothing to redo."
        entry = st["redo"].pop()
        actions = []
        for fdata in entry["files"].values():
            act = _restore_blob(session, fdata["path"], fdata["post_exists"], fdata["post_hash"])
            actions.append(f"{act} {fdata.get('rel') or fdata['path']}")
        st["undo"].append(entry)
        _save_snapshot_index(session, st)
    return f"Redid {entry['id']} ({entry['label']}): " + ", ".join(actions)


def _walk_workspace_files(cwd: str) -> List[Path]:
    root = Path(cwd).resolve()
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_SNAPSHOT_DIRS)
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            try:
                if p.stat().st_size <= MAX_SNAPSHOT_FILE_BYTES:
                    files.append(p)
            except OSError:
                continue
    return files


def save_snapshot(session: Any, label: str = "") -> Dict[str, Any]:
    with _session_lock(session):
        st = _snapshot_state(session)
        st["seq"] += 1
        sid = f"snap-{st['seq']:04d}"
        files_map: Dict[str, Dict[str, Any]] = {}
        for p in _walk_workspace_files(session.cwd):
            ap = str(p.resolve())
            exists, h = _store_blob(session, ap)
            if exists:
                rel = os.path.relpath(ap, session.cwd)
                files_map[os.path.normcase(ap)] = {"path": ap, "rel": rel, "hash": h}
        snap = {"id": sid, "label": label or f"manual {st['seq']}", "timestamp": time.time(), "files": files_map}
        st["snapshots"].append(snap)
        _save_snapshot_index(session, st)
        return snap


def restore_snapshot(session: Any, snap_id: str) -> str:
    with _session_lock(session):
        st = _snapshot_state(session)
        snap = next((s for s in st["snapshots"] if s["id"] == snap_id), None)
        if snap is not None:
            # Record undo entry for workspace before restoring
            cur_files = {os.path.normcase(str(p.resolve())): str(p.resolve()) for p in _walk_workspace_files(session.cwd)}
            undo_files: Dict[str, Dict[str, Any]] = {}
            all_keys = set(cur_files) | set(snap["files"])
            for k in all_keys:
                target_abs = snap["files"][k]["path"] if k in snap["files"] else cur_files[k]
                pre_exists, pre_hash = _store_blob(session, target_abs)
                if k in snap["files"]:
                    post_exists, post_hash = True, snap["files"][k]["hash"]
                    _restore_blob(session, target_abs, True, post_hash)
                else:
                    post_exists, post_hash = False, None
                    _restore_blob(session, target_abs, False, None)
                if (pre_exists, pre_hash) != (post_exists, post_hash):
                    try:
                        rel = os.path.relpath(target_abs, session.cwd)
                    except ValueError:
                        rel = target_abs
                    undo_files[k] = {
                        "path": target_abs, "rel": rel,
                        "pre_exists": pre_exists, "pre_hash": pre_hash,
                        "post_exists": post_exists, "post_hash": post_hash,
                    }
            if undo_files:
                st["seq"] += 1
                st["undo"].append({
                    "id": f"snap-{st['seq']:04d}", "turn_key": None,
                    "label": f"restore {snap_id}", "timestamp": time.time(), "files": undo_files,
                })
                st["redo"].clear()
                _save_snapshot_index(session, st)
            return f"Restored snapshot {snap_id} ({len(snap['files'])} file(s))."

        turn_entry = next((e for e in st["undo"] + st["redo"] if e["id"] == snap_id), None)
        if turn_entry is not None:
            actions = []
            for fdata in turn_entry["files"].values():
                act = _restore_blob(session, fdata["path"], fdata["pre_exists"], fdata["pre_hash"])
                actions.append(f"{act} {fdata.get('rel') or fdata['path']}")
            return f"Restored pre-image of {snap_id}: " + ", ".join(actions)
        return f"Snapshot '{snap_id}' not found."


def _snapshot_command(session: Any, args: str) -> str:
    parts = args.strip().split(None, 1)
    sub = parts[0].lower() if parts else "list"
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub == "list":
        st = _snapshot_state(session)
        lines = [f"Snapshot store: {_snapshot_root(session)}"]
        if st["snapshots"]:
            lines.append("Named snapshots:")
            for s in st["snapshots"]:
                lines.append(f"  {s['id']}  {s['label']}  ({len(s['files'])} files)")
        if st["undo"]:
            lines.append("Undo stack:")
            for e in st["undo"][-10:]:
                lines.append(f"  {e['id']}  {e['label']}  ({len(e['files'])} changed file(s))")
        if st["redo"]:
            lines.append(f"Redo stack: {len(st['redo'])} entry(s)")
        if not st["snapshots"] and not st["undo"] and not st["redo"]:
            lines.append("  (no snapshots recorded yet)")
        return "\n".join(lines)
    if sub == "save":
        snap = save_snapshot(session, rest)
        return f"Saved snapshot {snap['id']} ({snap['label']}, {len(snap['files'])} file(s))."
    if sub == "restore":
        if not rest:
            return "Usage: /snapshot restore <id>"
        return restore_snapshot(session, rest)
    return "Usage: /snapshot [list|save [label]|restore <id>]"


def _analyze_and_write_agents_md(session: Any) -> str:
    """Analyze workspace layout/manifests and draft or update `AGENTS.md`."""
    root = Path(session.cwd).resolve()
    top_dirs = sorted(p.name + "/" for p in root.iterdir() if p.is_dir() and p.name not in SKIP_SNAPSHOT_DIRS)
    top_files = sorted(p.name for p in root.iterdir() if p.is_file())
    ext_counts: Dict[str, int] = {}
    sample_files: List[str] = []
    for p in _walk_workspace_files(session.cwd):
        rel = p.relative_to(root).as_posix()
        sample_files.append(rel)
        ext = p.suffix.lower() or "(no ext)"
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
    top_exts = sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]

    cmds: List[str] = []
    if (root / "pyproject.toml").is_file() or (root / "setup.py").is_file():
        cmds.append("- Python project detected (`pyproject.toml` / `setup.py`)")
    if (root / "tests").is_dir():
        if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
            cmds.append("- Run tests: `pytest` or `python -m unittest discover -s tests`")
        else:
            cmds.append("- Run tests: `python -m unittest discover -s tests`")
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            for sk, sv in (pkg.get("scripts") or {}).items():
                cmds.append(f"- `npm run {sk}`: `{sv}`")
        except (OSError, ValueError):
            cmds.append("- Node.js project detected (`package.json`)")
    if (root / "Cargo.toml").is_file():
        cmds.append("- Rust project: `cargo build` / `cargo test`")
    if (root / "go.mod").is_file():
        cmds.append("- Go project: `go test ./...`")
    if (root / "Makefile").is_file():
        cmds.append("- Makefile present: check `Makefile` targets")
    if not cmds:
        cmds.append("- Inspect project files before running build or test commands.")

    section = "\n".join([
        "<!-- opencode:init:start -->",
        f"# AGENTS.md — {root.name}",
        "",
        "## Project Layout",
        f"- Directories: {', '.join(top_dirs) or '(none)'}",
        f"- Root files: {', '.join(top_files[:15]) or '(none)'}",
        f"- File types: {', '.join(f'{e} ({c})' for e, c in top_exts) or '(empty)'}",
        f"- Total indexed files: {len(sample_files)}",
        "",
        "## Build & Test Commands",
        *cmds,
        "",
        "## Agent Guidelines",
        "- Prefer targeted reads/searches before editing files.",
        "- Keep edits scoped and verify with the project's test suite after changes.",
        "<!-- opencode:init:end -->",
    ])

    agents_md = root / "AGENTS.md"
    _snapshot_record_pre(session, [str(agents_md)])
    action = "Created"
    if agents_md.is_file():
        existing = agents_md.read_text(encoding="utf-8", errors="replace")
        action = "Updated"
        pat = re.compile(r"<!-- opencode:init:start -->.*?<!-- opencode:init:end -->", re.S)
        if pat.search(existing):
            new_text = pat.sub(section, existing)
        else:
            new_text = existing.rstrip() + "\n\n" + section + "\n"
    else:
        new_text = section + "\n"
    agents_md.write_text(new_text, encoding="utf-8")
    _snapshot_record_post(session, [str(agents_md)])

    # Refresh session context files so the model sees AGENTS.md right away
    try:
        from .. import resources as res
        if not getattr(session.opts, "no_context_files", False):
            session.context_files = res.load_context_files(session.cwd, session.agent_dir)
    except Exception:
        pass
    return f"{action} {agents_md} ({len(sample_files)} files analyzed)."


def _snapshot_commands(session: Any) -> Dict[str, Any]:
    return {
        "undo": ("Revert the last turn's file edits using shadow snapshots", lambda _a: undo_last(session)),
        "redo": ("Re-apply the last undone snapshot", lambda _a: redo_last(session)),
        "snapshot": ("Manage shadow snapshots: list | save [label] | restore <id>", lambda a: _snapshot_command(session, a)),
        "init": ("Analyze the project layout and draft or update AGENTS.md", lambda _a: _analyze_and_write_agents_md(session)),
    }


def _compat_commands(session: Any) -> Dict[str, Any]:
    return {
        "agent": ("Switch or list OpenCode primary/subagent personas [build|plan|<name>|list]", lambda a: _agent_command(session, a)),
    }


CAPABILITIES = [
    Capability(
        "opencode-compat",
        "OpenCode compatibility",
        "OpenCode JSONC configs, glob permissions, doom-loop guard, apply_patch, batch, agents, commands, plugins, MCP and formatters.",
        "OpenCode",
        tools=_compat_tools,
        prompt=_compat_setup,
        live_prompt=_compat_live_prompt,
        skill_roots=_skill_roots,
        template_roots=_template_roots,
        agent_roots=_agent_roots,
        extension_paths=_extension_paths,
        mcp_files=_mcp_files,
        gate=_compat_gate,
        after_tool=_compat_after_tool,
        on_prompt=_compat_on_prompt,
        commands=_compat_commands,
        unload=_compat_unload,
        group="host",
    ),
    Capability(
        "opencode-snapshot",
        "OpenCode shadow snapshots",
        "Git-independent per-turn file pre/post snapshots with /undo, /redo, /snapshot, and /init.",
        "OpenCode snapshots",
        gate=_snapshot_gate,
        after_tool=_snapshot_after_tool,
        on_prompt=_snapshot_on_prompt,
        commands=_snapshot_commands,
        group="feature",
    ),
]

for _cap in CAPABILITIES:
    register(_cap)
