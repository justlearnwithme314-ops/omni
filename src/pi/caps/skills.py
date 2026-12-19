"""Skills across harnesses.

`skills-universal`  also discover skills installed for other agents (Claude Code, Hermes, OpenClaw, Oh My Pi, Codex)
                    and honour their gating metadata, so one skill library serves every harness:
                      OpenClaw  metadata.openclaw.{os, requires.bins / anyBins / env, always}
                      Hermes    platforms: [macos, linux, windows]
`skill-authoring`   the `skill_manage` tool: the agent writes and maintains its own skills (Hermes' procedural
                    memory). Skills land in `<agent-dir>/skills/<name>/SKILL.md`, the standard Agent Skills layout.

Skills cost context only for their name + description line; the body is read on demand. Profiles can cap the listing
with `skills_budget_chars` (see `fit_skills`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolContext, ToolDef, ToolError, text_result
from . import Capability

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_OS_OPENCLAW = {"win32": "win32", "darwin": "darwin", "linux": "linux"}
_OS_HERMES = {"win32": "windows", "darwin": "macos", "linux": "linux"}
IDENTITY_FILES = ("SOUL.md", "IDENTITY.md", "BOOTSTRAP.md")
MAX_IDENTITY_CHARS = 8000


def _platform() -> str:
    return "win32" if sys.platform.startswith("win") else "darwin" if sys.platform == "darwin" else "linux"


def _universal_roots(session: Any) -> List[Path]:
    from ..profiles import PROJECT_ROOT
    home = Path.home()
    roots = [
        home / ".claude" / "skills",
        home / ".hermes" / "skills",
        home / ".openclaw" / "skills",
        home / ".openclaw" / "workspace" / "skills",
        home / ".omp" / "agent" / "skills",
        home / ".codex" / "skills",
        home / ".config" / "opencode" / "skills",
        home / ".cursor" / "skills",
        PROJECT_ROOT / "skills",
    ]
    if session.trusted:
        roots += [
            Path(session.cwd) / ".claude" / "skills",
            Path(session.cwd) / ".openclaw" / "skills",
            Path(session.cwd) / ".hermes" / "skills",
            Path(session.cwd) / ".opencode" / "skills",
            Path(session.cwd) / ".cursor" / "skills",
        ]
    extra = session.profile.get("skill_dirs")
    if isinstance(extra, list):
        roots += [Path(os.path.expanduser(str(e))) for e in extra]
    return [r for r in roots if r.is_dir()]


def skill_allowed(profile: Any, name: str, description: str = "") -> bool:
    """Profile `skills_allow`: fnmatch patterns on the skill name; `desc:<text>` matches the description (substring)."""
    import fnmatch
    allow = profile.get("skills_allow") if isinstance(profile, dict) else None
    if not isinstance(allow, list):
        return True
    for pat in map(str, allow):
        if pat.startswith("desc:"):
            if pat[5:].lower() in (description or "").lower():
                return True
        elif fnmatch.fnmatchcase(name.lower(), pat.lower()):
            return True
    return False


def _skill_gate(s: Any, sk: Any) -> Optional[str]:
    from ..skill_library import is_library_skill
    if is_library_skill(getattr(sk, "file_path", "")):   # switched on by name (/skills enable): skills_allow does not apply
        return gate_reason(sk.frontmatter, config=_session_config(s))
    if not skill_allowed(getattr(s, "profile", None), sk.name, sk.description):
        return "not in this profile's skills_allow"
    return gate_reason(sk.frontmatter, config=_session_config(s))


def _bundled_skill_roots(_session: Any) -> List[Path]:
    from ..profiles import PROJECT_ROOT
    d = PROJECT_ROOT / "skills"
    return [d] if d.is_dir() else []


def _meta(fm: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    md = fm.get("metadata")
    if isinstance(md, str):  # OpenClaw writes metadata as single-line JSON
        try:
            md = json.loads(md)
        except ValueError:
            md = {}
    if not isinstance(md, dict):
        return {}
    for k in keys:
        if isinstance(md.get(k), dict):
            return md[k]
    return {}


def _lookup_dotted(obj: Any, dotted: str) -> Tuple[bool, Any]:
    cur = obj
    for part in str(dotted).split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _session_config(session: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    settings_obj = getattr(session, "settings", None)
    if settings_obj is not None and isinstance(getattr(settings_obj, "data", None), dict):
        cfg.update(settings_obj.data)
    prof = getattr(session, "profile", None)
    if isinstance(prof, dict):
        for k, v in prof.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                merged = dict(cfg[k])
                merged.update(v)
                cfg[k] = merged
            else:
                cfg[k] = v
    return cfg


def gate_reason(fm: Dict[str, Any], env: Optional[Dict[str, str]] = None, which=shutil.which,
                platform: Optional[str] = None, config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Why a skill should be hidden on this machine (None = show it)."""
    env = os.environ if env is None else env
    plat = platform or _platform()
    platforms = fm.get("platforms")
    if isinstance(platforms, list) and platforms and _OS_HERMES[plat] not in [str(p).lower() for p in platforms]:
        return f"for {', '.join(map(str, platforms))} only"
    oc = _meta(fm, "openclaw", "clawdbot", "clawdis")
    if not oc or oc.get("always") is True:
        return None
    oses = oc.get("os")
    if isinstance(oses, list) and oses and _OS_OPENCLAW[plat] not in [str(o).lower() for o in oses]:
        return f"for {', '.join(map(str, oses))} only"
    req = oc.get("requires") if isinstance(oc.get("requires"), dict) else {}
    missing = [b for b in req.get("bins") or [] if not which(str(b))]
    if missing:
        return f"needs {', '.join(missing)} on PATH"
    any_bins = [str(b) for b in req.get("anyBins") or []]
    if any_bins and not any(which(b) for b in any_bins):
        return f"needs one of {', '.join(any_bins)} on PATH"
    no_env = [e for e in req.get("env") or [] if not env.get(str(e))]
    if no_env:
        return f"needs {', '.join(map(str, no_env))} set"
    req_cfg = req.get("config")
    if req_cfg:
        cfg_map = config if isinstance(config, dict) else {}
        if isinstance(req_cfg, str):
            req_items: List[Tuple[str, Any]] = [(req_cfg, True)]
        elif isinstance(req_cfg, list):
            req_items = [(str(k), True) for k in req_cfg]
        elif isinstance(req_cfg, dict):
            req_items = [(str(k), v) for k, v in req_cfg.items()]
        else:
            req_items = []
        missing_cfg: List[str] = []
        for path, expected in req_items:
            found, val = _lookup_dotted(cfg_map, path)
            if not found:
                missing_cfg.append(path)
            elif expected is True:
                if not bool(val):
                    missing_cfg.append(path)
            elif val != expected:
                missing_cfg.append(path)
        if missing_cfg:
            return f"needs config {', '.join(missing_cfg)}"
    return None


def _frontmatter_of(skill_or_fm: Any) -> Dict[str, Any]:
    if isinstance(skill_or_fm, dict):
        return skill_or_fm
    fm = getattr(skill_or_fm, "frontmatter", None)
    return fm if isinstance(fm, dict) else {}


def is_user_invocable(skill_or_fm: Any) -> bool:
    """OpenClaw `user-invocable` frontmatter helper (defaults to True unless explicitly false)."""
    fm = _frontmatter_of(skill_or_fm)
    oc = _meta(fm, "openclaw", "clawdbot", "clawdis")
    raw = fm.get("user-invocable") if "user-invocable" in fm else oc.get("user-invocable")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("false", "0", "no", "off")


def invocable_skills(skills: List[Any]) -> List[Any]:
    return [s for s in skills if is_user_invocable(s)]


def parse_command_dispatch(skill_or_fm: Any) -> Optional[Dict[str, Any]]:
    """Parse OpenClaw `command-dispatch: tool`, `command-tool`, `arg-mode` frontmatter."""
    fm = _frontmatter_of(skill_or_fm)
    oc = _meta(fm, "openclaw", "clawdbot", "clawdis")
    mode = fm.get("command-dispatch") if "command-dispatch" in fm else oc.get("command-dispatch")
    if str(mode or "").strip().lower() != "tool":
        return None
    tool = str(fm.get("command-tool") or oc.get("command-tool") or "").strip()
    if not tool:
        return None
    arg_mode = str(fm.get("arg-mode") or fm.get("command-arg-mode") or oc.get("arg-mode") or "raw").strip().lower()
    return {
        "dispatch": "tool",
        "tool": tool,
        "arg_mode": arg_mode,
        "skill": getattr(skill_or_fm, "name", fm.get("name")),
    }


def dispatch_command_skill(skill: Any, args: str, session: Any) -> Dict[str, Any]:
    """Execute a `command-dispatch: tool` skill directly without an LLM turn."""
    spec = parse_command_dispatch(skill)
    if spec is None:
        raise ToolError(f"skill '{getattr(skill, 'name', skill)}' does not declare command-dispatch: tool")
    tool_name = spec["tool"]
    tool = session.all_tools().get(tool_name)
    if tool is None:
        raise ToolError(f"command-dispatch tool '{tool_name}' is not available in this session")
    params_schema = tool.parameters if isinstance(tool.parameters, dict) else {}
    props = params_schema.get("properties") if isinstance(params_schema.get("properties"), dict) else {}
    required = list(params_schema.get("required") or [])
    raw_args = str(args or "")
    skill_name = getattr(skill, "name", "") or ""
    if spec["arg_mode"] != "raw" and raw_args.strip().startswith("{"):
        try:
            parsed = json.loads(raw_args)
            call_args = parsed if isinstance(parsed, dict) else {"command": raw_args}
        except ValueError:
            call_args = {"command": raw_args}
    elif "command" in props or not props:
        call_args = {"command": raw_args, "commandName": skill_name, "skillName": skill_name}
    elif len(required) == 1 and required[0] in props:
        call_args = {required[0]: raw_args}
    else:
        call_args = {"command": raw_args, "args": raw_args, "commandName": skill_name, "skillName": skill_name}

    if hasattr(session, "_run_tool"):
        msg = session._run_tool({"id": f"skill-{skill_name}", "name": tool_name, "arguments": call_args},
                                tools={tool_name: tool}, nested=True)
        res = {"content": msg.get("content") or [], "details": msg.get("details"), "isError": bool(msg.get("isError"))}
    else:
        why = session.caps.gate(tool_name, call_args) if hasattr(session, "caps") else None
        if why:
            res = text_result(why, is_error=True)
        else:
            res = tool.execute(f"skill-{skill_name}", call_args, getattr(session, "signal", None), None,
                               ToolContext(cwd=session.cwd, signal=getattr(session, "signal", None),
                                           model=getattr(session, "model", None), session=session))
            if hasattr(session, "caps"):
                res = session.caps.after_tool(tool_name, call_args, res)
    text = "\n".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text").strip()
    return {"dispatched": True, "tool": tool_name, "args": call_args, "result": res, "text": text, "isError": bool(res.get("isError"))}


def inspect_install_specs(skill_or_fm: Any) -> List[Dict[str, Any]]:
    """Summarize OpenClaw `metadata.openclaw.install` entries into normalized specs."""
    fm = _frontmatter_of(skill_or_fm)
    oc = _meta(fm, "openclaw", "clawdbot", "clawdis")
    raw_list = oc.get("install")
    if not isinstance(raw_list, list):
        return []
    specs: List[Dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        target = str(item.get("formula") or item.get("package") or item.get("module") or item.get("url") or "").strip()
        cmd = ""
        if kind == "brew" and target:
            cmd = f"brew install {target}"
        elif kind == "node" and target:
            cmd = f"npm install -g {target}"
        elif kind == "go" and target:
            cmd = f"go install {target}"
        elif kind == "uv" and target:
            cmd = f"uv tool install {target}"
        elif kind == "apt" and target:
            cmd = f"apt-get install -y {target}"
        elif kind == "download" and target:
            cmd = f"download {target}"
        specs.append({
            "id": str(item.get("id") or f"{kind}:{target}" if target else kind),
            "kind": kind,
            "target": target,
            "bins": [str(b) for b in item.get("bins") or []],
            "os": [str(o) for o in item.get("os") or []],
            "label": str(item.get("label") or cmd or kind),
            "command": cmd,
        })
    return specs


def load_identity_files(cwd: Any, agent_dir: Any, trusted: bool = True) -> List[Dict[str, str]]:
    """Load OpenClaw SOUL.md, IDENTITY.md, and BOOTSTRAP.md from agent_dir and trusted cwd."""
    found: Dict[str, Dict[str, str]] = {}
    dirs = [Path(agent_dir)] if agent_dir else []
    if trusted and cwd:
        dirs.append(Path(cwd))
    for folder in dirs:
        if not folder.is_dir():
            continue
        for name in IDENTITY_FILES:
            p = folder / name
            if p.is_file():
                try:
                    content = p.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if content:
                    if len(content) > MAX_IDENTITY_CHARS:
                        content = content[:MAX_IDENTITY_CHARS] + "\n[... truncated ...]"
                    found[name] = {"name": name, "path": str(p), "content": content}
    return [found[n] for n in IDENTITY_FILES if n in found]


def format_identity_prompt(files: List[Dict[str, str]]) -> str:
    if not files:
        return ""
    blocks = [f"## {f['name']}\n{f['content']}" for f in files if f.get("content")]
    return "<openclaw_identity>\n" + "\n\n".join(blocks) + "\n</openclaw_identity>" if blocks else ""


def fit_skills(skills: List[Any], budget_chars: int) -> List[Any]:
    """Keep the skills listing inside a context budget: shorten descriptions (longest first) to fit."""
    import dataclasses
    total = sum(len(s.description) for s in skills)
    if budget_chars <= 0 or total <= budget_chars or not skills:
        return skills
    per = max(60, budget_chars // len(skills))
    out = []
    for s in skills:
        d = s.description
        if len(d) > per:
            cut = d[:per].rsplit(" ", 1)[0].rstrip(",;: ")
            d = cut + "…"
        out.append(dataclasses.replace(s, description=d))
    return out


# ------------------------------------------------------------------------------------- skill authoring
def _skill_dir(session: Any, name: str) -> Path:
    if not _NAME_RE.match(name or "") or len(name) > 64:
        raise ToolError("name must be lowercase letters, numbers and hyphens (max 64), e.g. 'deploy-staging'")
    return Path(session.agent_dir) / "skills" / name


def _authoring_tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        action, name = p.get("action"), str(p.get("name") or "")
        d = _skill_dir(session, name)
        f = d / "SKILL.md"
        if action == "create":
            desc, body = str(p.get("description") or "").strip(), str(p.get("content") or "").strip()
            if not desc or not body:
                raise ToolError("create needs description (when to use the skill, one sentence) and content (the instructions)")
            if len(desc) > 1024:
                raise ToolError("description must be at most 1024 characters")
            if f.exists():
                raise ToolError(f"skill '{name}' already exists; use action=patch or edit")
            d.mkdir(parents=True, exist_ok=True)
            f.write_text(f"---\nname: {name}\ndescription: {json.dumps(desc, ensure_ascii=False)}\n---\n\n{body}\n", encoding="utf-8")
            msg = f"Created skill '{name}' at {f}"
        elif action == "edit":
            if not f.exists():
                raise ToolError(f"skill '{name}' does not exist")
            text = str(p.get("content") or "")
            if not text.lstrip().startswith("---"):
                raise ToolError("edit replaces the whole SKILL.md: content must start with the --- frontmatter block")
            f.write_text(text, encoding="utf-8")
            msg = f"Rewrote {f}"
        elif action == "patch":
            target = d / str(p.get("file") or "SKILL.md")
            if d.resolve() not in target.resolve().parents:
                raise ToolError("file must stay inside the skill folder")
            if not target.is_file():
                raise ToolError(f"{target} does not exist")
            old, new = str(p.get("old_text") or ""), str(p.get("new_text") or "")
            text = target.read_text(encoding="utf-8")
            if not old or text.count(old) != 1:
                raise ToolError(f"old_text must match exactly once (found {text.count(old) if old else 0})")
            target.write_text(text.replace(old, new), encoding="utf-8")
            msg = f"Patched {target}"
        elif action == "write_file":
            rel = str(p.get("file") or "")
            target = (d / rel)
            if not rel or d.resolve() not in target.resolve().parents:
                raise ToolError("file must be a relative path inside the skill folder, e.g. scripts/run.sh")
            if not f.exists():
                raise ToolError(f"skill '{name}' does not exist; create it first")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(p.get("content") or ""), encoding="utf-8")
            msg = f"Wrote {target}"
        elif action == "delete":
            if not f.exists():
                raise ToolError(f"skill '{name}' does not exist")
            shutil.rmtree(d)
            msg = f"Deleted skill '{name}'"
        else:
            raise ToolError("action must be create, edit, patch, write_file or delete")
        session.load_resources()  # the skill list in the prompt follows from the next turn
        return text_result(msg, {"action": action, "name": name, "path": str(f)})

    return {"skill_manage": ToolDef(
        name="skill_manage", label="Skill",
        description="Create and maintain your own skills: reusable instructions for a kind of task. After solving "
                    "something non-trivial that will recur, save the working procedure as a skill; patch a skill "
                    "when its steps turn out wrong or outdated. Actions: create (name, description, content), "
                    "patch (name, old_text, new_text, file?), edit (name, content = whole SKILL.md), "
                    "write_file (name, file, content), delete (name).",
        parameters={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["create", "patch", "edit", "write_file", "delete"]},
            "name": {"type": "string"}, "description": {"type": "string"}, "content": {"type": "string"},
            "old_text": {"type": "string"}, "new_text": {"type": "string"}, "file": {"type": "string"}},
            "required": ["action", "name"]},
        execute=execute, prompt_snippet="Save reusable procedures as skills")}


def _dispatch_commands(session: Any) -> Dict[str, Any]:
    cmds: Dict[str, Any] = {}
    for sk in getattr(session, "skills", []) or []:
        if not is_user_invocable(sk):
            continue
        if parse_command_dispatch(sk) is not None:
            cmds[sk.name] = (
                f"Dispatch skill '{sk.name}' to tool: {sk.description[:80]}",
                lambda args, _sk=sk: dispatch_command_skill(_sk, args, session)["text"],
            )
    return cmds


CAPABILITIES = [
    Capability("skills-universal", "Universal skills", "Use skills installed for Claude Code, Hermes, OpenClaw, "
               "Oh My Pi and Codex, with their OS / binary / env / config gating and identity files.",
               "OpenClaw, Hermes, Agent Skills",
               skill_roots=_universal_roots,
               skill_filter=_skill_gate,
               live_prompt=lambda s: format_identity_prompt(
                   load_identity_files(s.cwd, s.agent_dir, bool(getattr(s, "trusted", True)))),
               commands=_dispatch_commands),
    Capability("skill-authoring", "Skill authoring", "The agent writes and maintains its own skills (skill_manage).",
               "Hermes skill_manage, OpenClaw skill-workshop", tools=_authoring_tools, skill_roots=_bundled_skill_roots),
]
