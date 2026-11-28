"""`toolsets`: Hermes composable named toolsets, weighted distributions, and `/toolset` management.

Built-in toolsets:
    minimal    core file read/edit/write + bash
    coding     minimal + search, planning, hashline, review
    research   read/search + web fetch/search + session recall + memory
    devops     minimal + background processes, execute_code, cronjob, checkpoint
    assistant  coding + research + subagent delegation, ask, skill management
    full       all active/available tools (assistant + devops + '*')

Custom toolsets can be defined in `<agent-dir>/toolsets.json` or in `profile["toolsets"]`
with `{"tools": [...], "includes": [...], "description": "..."}` (supporting `+tool` / `-tool` modifiers).
"""
from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import Capability

BUILTIN_TOOLSETS: Dict[str, Dict[str, Any]] = {
    "minimal": {
        "description": "Minimal toolkit: read, write, edit, bash.",
        "tools": ["read", "bash", "edit", "write"],
        "includes": [],
    },
    "coding": {
        "description": "Coding toolkit: files, search, shell, planning and review.",
        "tools": ["grep", "find", "ls", "todo", "hashline", "diff_review", "inspect_file"],
        "includes": ["minimal"],
    },
    "research": {
        "description": "Research toolkit: file search, web fetch/search, session recall and memory.",
        "tools": ["read", "grep", "find", "ls", "fetch", "web_search", "session_search", "memory"],
        "includes": [],
    },
    "devops": {
        "description": "DevOps toolkit: background processes, code execution, cronjobs and checkpoints.",
        "tools": ["process", "execute_code", "cronjob", "checkpoint"],
        "includes": ["minimal"],
    },
    "assistant": {
        "description": "Assistant toolkit: coding + research + delegation, ask, and skill authoring.",
        "tools": ["task", "ask", "skill_manage", "skills_list", "skill_view"],
        "includes": ["coding", "research"],
    },
    "full": {
        "description": "Full toolkit: all available session tools.",
        "tools": ["*"],
        "includes": ["assistant", "devops"],
    },
}

# Weighted toolset distributions for batch / synthetic sampling (Hermes toolset_distributions parity).
# Keys inside "toolsets" are toolset names (or "a+b" coupled groups) mapped to percentage weight [0..100].
TOOLSET_DISTRIBUTIONS: Dict[str, Dict[str, Any]] = {
    "default": {
        "description": "All core toolsets enabled",
        "toolsets": {"coding": 100, "research": 100, "devops": 100},
    },
    "coding": {
        "description": "Coding-heavy distribution with occasional research tools",
        "toolsets": {"coding": 100, "research": 40, "devops": 35},
    },
    "research": {
        "description": "Research and recall focused distribution",
        "toolsets": {"research": 100, "minimal": 60, "coding": 25},
    },
    "devops": {
        "description": "Operations and execution focused distribution",
        "toolsets": {"devops": 100, "coding": 50, "research": 30},
    },
    "balanced": {
        "description": "Equal probability across coding, research and devops",
        "toolsets": {"coding": 50, "research": 50, "devops": 50},
    },
    "minimal": {
        "description": "Minimal safe baseline",
        "toolsets": {"minimal": 100},
    },
}


def _normalize_spec(name: str, raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, list):
        return {"description": f"Custom toolset '{name}'", "tools": [str(x) for x in raw], "includes": []}
    if isinstance(raw, dict):
        return {
            "description": str(raw.get("description") or f"Custom toolset '{name}'"),
            "tools": [str(x) for x in (raw.get("tools") or [])],
            "includes": [str(x) for x in (raw.get("includes") or [])],
        }
    return None


def load_custom_toolsets(agent_dir: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Load custom toolsets from `<agent-dir>/toolsets.json` merged with `profile['toolsets']`."""
    out: Dict[str, Dict[str, Any]] = {}
    if agent_dir is not None:
        path = Path(agent_dir) / "toolsets.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    raw_map = data.get("toolsets") if isinstance(data.get("toolsets"), dict) else data
                    for k, v in raw_map.items():
                        spec = _normalize_spec(str(k), v)
                        if spec is not None:
                            out[str(k)] = spec
            except (OSError, ValueError):
                pass
    if isinstance(profile, dict) and isinstance(profile.get("toolsets"), dict):
        for k, v in profile["toolsets"].items():
            spec = _normalize_spec(str(k), v)
            if spec is not None:
                out[str(k)] = spec
    return out


def all_toolsets(
    *,
    session: Any = None,
    agent_dir: Optional[Path] = None,
    profile: Optional[Dict[str, Any]] = None,
    custom_toolsets: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return merged built-in + custom toolset definitions (custom overrides built-in)."""
    merged = {k: {"description": v["description"], "tools": list(v["tools"]), "includes": list(v.get("includes") or [])}
              for k, v in BUILTIN_TOOLSETS.items()}
    adir = agent_dir if agent_dir is not None else (Path(session.agent_dir) if session is not None else None)
    prof = profile if profile is not None else (getattr(session, "profile", None) if session is not None else None)
    merged.update(load_custom_toolsets(adir, prof))
    if custom_toolsets:
        for k, v in custom_toolsets.items():
            spec = _normalize_spec(str(k), v)
            if spec is not None:
                merged[str(k)] = spec
    return merged


def _known_all_tools(catalog: Dict[str, Dict[str, Any]], session: Any = None) -> List[str]:
    if session is not None and hasattr(session, "all_tools"):
        return list(session.all_tools().keys())
    seen: List[str] = []
    for spec in catalog.values():
        for t in spec.get("tools") or []:
            if t != "*" and not t.startswith(("+", "-")) and t not in seen:
                seen.append(t)
    return seen


def resolve_toolset(
    name: str,
    *,
    session: Any = None,
    agent_dir: Optional[Path] = None,
    profile: Optional[Dict[str, Any]] = None,
    custom_toolsets: Optional[Dict[str, Any]] = None,
    filter_available: bool = False,
) -> List[str]:
    """Expand a toolset name recursively into an ordered, deduplicated list of tool names.

    Raises `KeyError` if `name` is unknown. Supports `includes` composition, `*` wildcard,
    and `+tool` / `-tool` modifiers.
    """
    catalog = all_toolsets(session=session, agent_dir=agent_dir, profile=profile, custom_toolsets=custom_toolsets)
    if name not in catalog:
        raise KeyError(f"Unknown toolset '{name}'. Available: {', '.join(sorted(catalog))}")

    visiting: Set[str] = set()
    wildcard_pool = _known_all_tools(catalog, session=session)

    def _expand(ts_name: str) -> List[str]:
        if ts_name in visiting or ts_name not in catalog:
            return []
        visiting.add(ts_name)
        spec = catalog[ts_name]
        items: List[str] = []
        for inc in spec.get("includes") or []:
            for t in _expand(inc):
                if t not in items:
                    items.append(t)
        for entry in spec.get("tools") or []:
            if entry == "*":
                for t in wildcard_pool:
                    if t not in items:
                        items.append(t)
            elif entry.startswith("-"):
                rem = entry[1:]
                if rem in items:
                    items.remove(rem)
            else:
                add = entry[1:] if entry.startswith("+") else entry
                if add and add not in items:
                    items.append(add)
        visiting.discard(ts_name)
        return items

    resolved = _expand(name)
    if filter_available and session is not None and hasattr(session, "all_tools"):
        avail = session.all_tools()
        resolved = [t for t in resolved if t in avail]
    return resolved


def toolset_distributions(
    distribution_name: str,
    *,
    rng: Optional[random.Random] = None,
    session: Any = None,
    agent_dir: Optional[Path] = None,
    profile: Optional[Dict[str, Any]] = None,
    custom_toolsets: Optional[Dict[str, Any]] = None,
    resolve_tools: bool = False,
) -> List[str]:
    """Weighted sampling helper for toolset distributions.

    Samples each entry independently by its % probability (supporting `a+b` grouped entries).
    Falls back to the highest-probability entry when no entry rolls True.
    If `resolve_tools=True`, returns the expanded deduplicated union of tools across sampled toolsets.
    """
    dist = TOOLSET_DISTRIBUTIONS.get(distribution_name)
    if dist is None:
        raise KeyError(f"Unknown toolset distribution '{distribution_name}'. Available: {', '.join(sorted(TOOLSET_DISTRIBUTIONS))}")
    catalog = all_toolsets(session=session, agent_dir=agent_dir, profile=profile, custom_toolsets=custom_toolsets)
    chooser = rng or random
    weights: Dict[str, float] = dist.get("toolsets") or {}
    picked: List[str] = []
    for entry, prob in weights.items():
        members = [m.strip() for m in str(entry).split("+") if m.strip()]
        if not all(m in catalog for m in members):
            continue
        if chooser.random() * 100.0 < float(prob):
            for m in members:
                if m not in picked:
                    picked.append(m)
    if not picked and weights:
        top_entry = max(weights.items(), key=lambda kv: float(kv[1]))[0]
        for m in (x.strip() for x in str(top_entry).split("+") if x.strip()):
            if m in catalog and m not in picked:
                picked.append(m)
    if not resolve_tools:
        return picked
    tools: List[str] = []
    for ts in picked:
        for t in resolve_toolset(ts, session=session, agent_dir=agent_dir, profile=profile, custom_toolsets=custom_toolsets):
            if t not in tools:
                tools.append(t)
    return tools


sample_toolsets_from_distribution = toolset_distributions


def apply_toolset(session: Any, name: str) -> List[str]:
    """Apply named toolset `name` to `session`, activating its available tools."""
    tools = resolve_toolset(name, session=session, filter_available=True)
    session.set_active_tools(tools, record=True)
    session._active_toolset = name
    return tools


def command(session: Any, args: str) -> str:
    """`/toolset [list|show <name>|use <name>|enable <tool>|disable <tool>]`."""
    parts = args.strip().split()
    sub = parts[0].lower() if parts else "list"
    catalog = all_toolsets(session=session)
    active_name = getattr(session, "_active_toolset", None)

    if sub in ("list", "ls"):
        lines = []
        for k in sorted(catalog):
            spec = catalog[k]
            mark = "●" if k == active_name else " "
            resolved = resolve_toolset(k, session=session)
            lines.append(f"  {mark} {k:<14} ({len(resolved)} tools) — {spec['description']}")
        return "Toolsets:\n" + "\n".join(lines)

    if sub == "show" and len(parts) >= 2:
        name = parts[1]
        if name not in catalog:
            return f"Unknown toolset '{name}'. Available: {', '.join(sorted(catalog))}"
        spec = catalog[name]
        tools = resolve_toolset(name, session=session)
        inc = f"\n  includes: {', '.join(spec['includes'])}" if spec.get("includes") else ""
        return f"{name} — {spec['description']}{inc}\n  tools ({len(tools)}): {', '.join(tools) or '(none)'}"

    if sub == "use" and len(parts) >= 2:
        name = parts[1]
        if name not in catalog:
            return f"Unknown toolset '{name}'. Available: {', '.join(sorted(catalog))}"
        applied = apply_toolset(session, name)
        return f"Active toolset: {name} ({len(applied)} tools: {', '.join(applied) or 'none'})"

    if sub == "enable" and len(parts) >= 2:
        tool_name = parts[1]
        allt = session.all_tools()
        if tool_name not in allt:
            return f"Unknown tool '{tool_name}'. Available: {', '.join(sorted(allt))}"
        cur = list(session.active_tool_names)
        if tool_name not in cur:
            cur.append(tool_name)
            session.set_active_tools(cur, record=True)
        return f"Enabled tool '{tool_name}' ({len(session.active_tool_names)} active)."

    if sub == "disable" and len(parts) >= 2:
        tool_name = parts[1]
        cur = [t for t in session.active_tool_names if t != tool_name]
        session.set_active_tools(cur, record=True)
        return f"Disabled tool '{tool_name}' ({len(session.active_tool_names)} active)."

    return "Usage: /toolset [list | show <name> | use <name> | enable <tool> | disable <tool>]"


def _prompt(session: Any) -> str:
    """Apply `profile['active_toolset']` (or `profile['toolset']`) once startup finishes."""
    wanted = session.profile.get("active_toolset") or session.profile.get("toolset")
    if isinstance(wanted, str) and wanted.strip():
        ts_name = wanted.strip()

        def _on_start(ev: Dict[str, Any]) -> None:
            if ev.get("type") == "session_start":
                try:
                    apply_toolset(session, ts_name)
                except Exception as e:
                    session.diagnostics.append(f"toolset '{ts_name}': {e}")

        unsub = getattr(session, "_toolsets_unsub", None)
        if callable(unsub):
            unsub()
        session._toolsets_unsub = session.subscribe(_on_start)
    return ""


def _unload(session: Any) -> None:
    unsub = getattr(session, "_toolsets_unsub", None)
    if callable(unsub):
        unsub()
        session._toolsets_unsub = None


CAPABILITIES = [
    Capability(
        "toolsets",
        "Composable toolsets",
        "Hermes named toolsets (minimal, coding, research, devops, assistant, full, custom toolsets.json), "
        "weighted distributions, and /toolset management.",
        "Hermes toolsets & toolset_distributions",
        prompt=_prompt,
        commands=lambda s: {"toolset": ("List, inspect, switch toolsets or toggle individual tools", lambda args: command(s, args))},
        unload=_unload,
    ),
]
