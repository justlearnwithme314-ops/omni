"""`model-roles`: Oh My Pi's 16 typed model roles (`@role`, `@role:thinking`), presets, and quick-switch commands."""
from __future__ import annotations

from typing import Any, Dict, Iterable

from ..ai import THINKING_LEVELS, model_key
from ..model_roles import (
    MODEL_ROLES,
    apply_preset,
    list_presets,
    list_roles,
    resolve_role,
    role_prompt_summary,
    set_role,
)
from . import Capability

_EFFORT_ALIASES = {
    "none": "off",
    "0": "off",
    "min": "minimal",
    "med": "medium",
    "hi": "high",
    "ultra": "max",
}


def _switch_to_roles(session: Any, candidates: Iterable[str], label: str, args: str) -> str:
    spec = args.strip()
    if spec:
        if spec.lower().startswith("set "):
            target = spec[4:].strip()
            role = next(iter(candidates))
            set_role(session, role, target)
            m = resolve_role(session, f"@{role}")
            if m is not None:
                session.set_model(m)
                if m.get("_thinking"):
                    session.set_thinking_level(m["_thinking"])
            return f"Set @{role} = {target}" + (f" (active: {model_key(m)})" if m else "")
        m = resolve_role(session, spec)
        if m is None:
            return f"Could not resolve model '{spec}'."
        session.set_model(m)
        if m.get("_thinking"):
            session.set_thinking_level(m["_thinking"])
        return f"Switched to {model_key(m)} (thinking: {session.thinking_level})"

    for role in candidates:
        m = resolve_role(session, f"@{role}")
        if m is not None:
            session.set_model(m)
            if m.get("_thinking"):
                session.set_thinking_level(m["_thinking"])
            return f"Switched to @{role} -> {model_key(m)} (thinking: {session.thinking_level})"

    presets = list_presets(session)
    if label in presets:
        res = apply_preset(session, label)
        return f"Applied preset '{res['preset']}'" + (f" -> {res['model']}" if res.get("model") else "")

    primary = next(iter(candidates))
    return f"No @{primary} role configured. Set modelRoles.{primary} in settings.json or run `/modelpreset set {primary} <provider/model>`."


def _cmd_fast(session: Any, args: str) -> str:
    return _switch_to_roles(session, ("smol", "tiny"), "fast", args)


def _cmd_slow(session: Any, args: str) -> str:
    return _switch_to_roles(session, ("slow", "plan", "judge"), "slow", args)


def _cmd_modelpreset(session: Any, args: str) -> str:
    parts = args.strip().split()
    sub = parts[0].lower() if parts else "list"
    if sub in ("list", "ls", "show"):
        presets = list_presets(session)
        roles = list_roles(session)
        lines = []
        active = getattr(session, "_active_model_preset", None)
        if presets:
            lines.append("Model presets:")
            for name, cfg in sorted(presets.items()):
                mark = "*" if name == active else " "
                desc = cfg.get("description") or ", ".join(f"{k}={v}" for k, v in cfg.items() if k in MODEL_ROLES)
                lines.append(f"  {mark} {name}: {desc}")
        else:
            lines.append("No modelPresets configured in settings.json or profile.")
        if roles:
            lines.append("Active roles:")
            for rk, val in sorted(roles.items()):
                lines.append(f"  @{rk:<10} -> {val}")
        else:
            lines.append("Active roles: (none configured)")
        return "\n".join(lines)

    if sub == "set" and len(parts) >= 3:
        role, spec = parts[1], " ".join(parts[2:])
        try:
            saved = set_role(session, role, spec)
        except ValueError as e:
            return str(e)
        return f"Set @{role.lstrip('@').lower()} = {saved}"

    if sub in ("clear", "unset", "rm") and len(parts) >= 2:
        role = parts[1]
        try:
            set_role(session, role, None)
        except ValueError as e:
            return str(e)
        return f"Cleared @{role.lstrip('@').lower()}"

    if sub in ("use", "apply") and len(parts) >= 2:
        name = " ".join(parts[1:])
    elif len(parts) == 1:
        name = parts[0]
    else:
        return "Usage: /modelpreset [list | <name> | set <role> <provider/model[:thinking]> | clear <role>]"

    try:
        res = apply_preset(session, name)
    except ValueError as e:
        return str(e)
    return (
        f"Applied preset '{res['preset']}' ({len(res['roles'])} role(s))"
        + (f"; model={res['model']}" if res.get("model") else "")
    )


def _cmd_effort(session: Any, args: str) -> str:
    raw = args.strip().lower()
    if not raw:
        return f"Current effort: {session.thinking_level}. Levels: {', '.join(THINKING_LEVELS)}"
    level = _EFFORT_ALIASES.get(raw, raw)
    if level not in THINKING_LEVELS:
        return f"Unknown effort '{args.strip()}'. Use one of: {', '.join(THINKING_LEVELS)}"
    if not session.model or not session.model.get("reasoning"):
        session.set_thinking_level(level)
        return f"Model does not advertise reasoning; clamped effort: {session.thinking_level}"
    session.set_thinking_level(level)
    return f"Reasoning effort: {session.thinking_level}"


def _commands(session: Any) -> Dict[str, Any]:
    return {
        "fast": ("Switch to the @smol fast model role", lambda a: _cmd_fast(session, a)),
        "slow": ("Switch to the @slow deep-reasoning model role", lambda a: _cmd_slow(session, a)),
        "modelpreset": ("List/apply modelPresets or bind @role models", lambda a: _cmd_modelpreset(session, a)),
        "effort": ("Get or set reasoning thinking effort level", lambda a: _cmd_effort(session, a)),
    }


CAPABILITIES = [
    Capability(
        id="model-roles",
        title="Model roles & presets",
        description="16 typed model roles (@role[:thinking]), modelPresets, and /fast /slow /modelpreset /effort.",
        inspired_by="Oh My Pi model roles & presets",
        live_prompt=role_prompt_summary,
        commands=_commands,
    )
]
