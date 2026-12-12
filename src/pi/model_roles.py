"""Typed model roles (Oh My Pi's 16 model roles: @role and @role:thinking) and named model presets."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Set, Tuple

from .ai import THINKING_LEVELS, clamp_thinking, model_key

MODEL_ROLES: Tuple[str, ...] = (
    "default",
    "smol",
    "slow",
    "vision",
    "plan",
    "commit",
    "tiny",
    "memory",
    "task",
    "advisor",
    "widget",
    "image",
    "web",
    "speech",
    "dictation",
    "judge",
)

ROLE_DESCRIPTIONS: Dict[str, str] = {
    "default": "Primary interactive conversation model",
    "smol": "Fast, low-cost model for quick tasks and /fast",
    "slow": "Deep-reasoning / flagship model for hard tasks and /slow",
    "vision": "Multimodal model for image inspection and OCR",
    "plan": "Architectural planning and read-only analysis",
    "commit": "Commit message generation and diff summarization",
    "tiny": "Ultra-lightweight model for titles, tags, and classification",
    "memory": "Memory extraction, reflection, and consolidation",
    "task": "Default model for delegated subagents",
    "advisor": "Secondary reviewer / second-opinion advisor model",
    "widget": "Background UI widget and status summarization",
    "image": "Image generation / multimodal synthesis routing",
    "web": "Web research, extraction, and page summarization",
    "speech": "Text-to-speech / voice synthesis routing",
    "dictation": "Speech-to-text / transcription routing",
    "judge": "Rule / evaluation judge model",
}


def _split_thinking(spec: str) -> Tuple[str, Optional[str]]:
    raw = str(spec or "").strip()
    if ":" in raw:
        head, tail = raw.rsplit(":", 1)
        lvl = tail.strip().lower()
        if lvl in THINKING_LEVELS:
            return head.strip(), lvl
    return raw, None


def _preset_roles(raw_preset: Any) -> Dict[str, str]:
    if not isinstance(raw_preset, dict):
        return {}
    out: Dict[str, str] = {}
    nested = raw_preset.get("roles") if isinstance(raw_preset.get("roles"), dict) else raw_preset.get("modelRoles")
    if isinstance(nested, dict):
        for k, v in nested.items():
            if v:
                out[str(k).strip().lstrip("@").lower()] = str(v).strip()
    for k, v in raw_preset.items():
        lk = str(k).strip().lstrip("@").lower()
        if lk in MODEL_ROLES and isinstance(v, str) and v.strip():
            out[lk] = v.strip()
    return out


def list_presets(session: Any) -> Dict[str, Dict[str, Any]]:
    """Return configured named modelPresets from settings.json and active profile."""
    out: Dict[str, Dict[str, Any]] = {}
    sources = []
    if hasattr(session, "settings") and session.settings is not None:
        sources.append(session.settings.get("modelPresets"))
    prof = getattr(session, "profile", None)
    if isinstance(prof, dict):
        sources.append(prof.get("modelPresets"))
        sources.append(prof.get("model_presets"))
    for src in sources:
        if isinstance(src, dict):
            for name, cfg in src.items():
                if isinstance(cfg, dict):
                    out[str(name)] = dict(cfg)
    return out


def list_roles(session: Any, include_unset: bool = False) -> Dict[str, Optional[str]]:
    """Return configured model roles (`role -> model_spec`), optionally including unset roles as None."""
    roles: Dict[str, Optional[str]] = {}
    presets = list_presets(session)
    active_preset = getattr(session, "_active_model_preset", None)
    if active_preset is None and hasattr(session, "settings") and session.settings is not None:
        active_preset = session.settings.get("activeModelPreset")
    if active_preset and active_preset in presets:
        roles.update(_preset_roles(presets[active_preset]))

    sources: List[Any] = []
    if hasattr(session, "settings") and session.settings is not None:
        sources.append(session.settings.get("modelRoles"))
    prof = getattr(session, "profile", None)
    if isinstance(prof, dict):
        sources.append(prof.get("modelRoles"))
        sources.append(prof.get("model_roles"))
    sources.append(getattr(session, "_model_roles", None))

    for src in sources:
        if isinstance(src, dict):
            for k, v in src.items():
                rk = str(k).strip().lstrip("@").lower()
                if v is None or v == "":
                    roles.pop(rk, None)
                else:
                    roles[rk] = str(v).strip()

    if include_unset:
        full: Dict[str, Optional[str]] = {r: roles.get(r) for r in MODEL_ROLES}
        for k, v in roles.items():
            if k not in full:
                full[k] = v
        return full
    return {k: v for k, v in roles.items() if v}


def resolve_role(
    session: Any,
    spec: Optional[str],
    *,
    require_auth: bool = False,
    _visited: Optional[Set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve `@role`, `@role:thinking`, configured role name, or direct model spec against session registry."""
    if not spec or not str(spec).strip():
        return None
    head, thinking = _split_thinking(str(spec))
    if head.lower().startswith("group:"):   # /group_models: next member of the group
        from .model_groups import resolve_group
        return resolve_group(session, head)
    roles = list_roles(session)
    is_at = head.startswith("@")
    role_key = head[1:].strip().lower() if is_at else head.strip().lower()

    if is_at or (role_key in MODEL_ROLES and role_key in roles):
        if role_key not in MODEL_ROLES and role_key not in roles:
            return None
        visited = set(_visited or ())
        if role_key in visited:
            return None
        visited.add(role_key)
        target = roles.get(role_key)
        if not target:
            if role_key == "default" and getattr(session, "model", None):
                m = dict(session.model)
                if thinking:
                    m["_thinking"] = clamp_thinking(m, thinking)
                m["_role"] = "default"
                return m
            return None
        m = resolve_role(session, target, require_auth=require_auth, _visited=visited)
        if m is None:
            return None
        m = dict(m)
        if thinking:
            m["_thinking"] = clamp_thinking(m, thinking)
        elif m.get("_thinking"):
            m["_thinking"] = clamp_thinking(m, str(m["_thinking"]))
        m.setdefault("_role", role_key)
        m.setdefault("_requested_role", role_key)
        return m

    reg = getattr(session, "registry", None)
    if reg is None:
        return None
    m = reg.resolve(str(spec).strip())
    if m is None:
        return None
    if require_auth and hasattr(session, "auth") and not session.auth.has_auth(m["provider"]):
        return None
    return dict(m)


def set_role(session: Any, role: str, model_spec: Optional[str], persist: bool = True) -> Optional[str]:
    """Bind or clear a typed model role on the session (and optionally persist to settings.json)."""
    rk = str(role or "").strip().lstrip("@").lower()
    if rk not in MODEL_ROLES:
        raise ValueError(f"Unknown model role '{role}'. Valid roles: {', '.join(MODEL_ROLES)}")
    runtime = getattr(session, "_model_roles", None)
    if runtime is None:
        runtime = session._model_roles = {}
    val = str(model_spec).strip() if model_spec is not None else ""
    if not val or val.lower() in ("none", "unset", "clear"):
        runtime[rk] = ""
        if persist and hasattr(session, "settings") and session.settings is not None:
            _update_settings_role(session, rk, None)
        return None
    runtime[rk] = val
    if persist and hasattr(session, "settings") and session.settings is not None:
        _update_settings_role(session, rk, val)
    return val


def _update_settings_role(session: Any, role: str, value: Optional[str]) -> None:
    st = session.settings
    try:
        raw = json.loads((st.agent / "settings.json").read_text(encoding="utf-8")) if (st.agent / "settings.json").exists() else {}
    except Exception:
        raw = {}
    roles = raw.setdefault("modelRoles", {})
    if not isinstance(roles, dict):
        roles = raw["modelRoles"] = {}
    if value is None:
        roles.pop(role, None)
    else:
        roles[role] = value
    st.agent.mkdir(parents=True, exist_ok=True)
    (st.agent / "settings.json").write_text(json.dumps(raw, indent=2), encoding="utf-8")
    st.reload()


def apply_preset(session: Any, name: str, persist: bool = False) -> Dict[str, Any]:
    """Apply a named `modelPresets` entry to `session` (roles, default model, optional thinking level)."""
    presets = list_presets(session)
    key = next((k for k in presets if k.lower() == str(name).strip().lower()), None)
    if key is None:
        avail = ", ".join(sorted(presets)) or "(none defined)"
        raise ValueError(f"Unknown model preset '{name}'. Available: {avail}")
    preset = presets[key]
    roles = _preset_roles(preset)
    runtime = getattr(session, "_model_roles", None)
    if runtime is None:
        runtime = session._model_roles = {}
    runtime.update(roles)
    session._active_model_preset = key
    if persist and hasattr(session, "settings") and session.settings is not None:
        session.settings.set_global("activeModelPreset", key)
    switched_model = None
    if "default" in roles:
        m = resolve_role(session, "@default")
        if m is not None and hasattr(session, "set_model"):
            session.set_model(m)
            switched_model = model_key(m)
            if m.get("_thinking") and hasattr(session, "set_thinking_level"):
                session.set_thinking_level(m["_thinking"])
    thinking = preset.get("thinking") or preset.get("defaultThinkingLevel")
    if thinking and str(thinking).lower() in THINKING_LEVELS and hasattr(session, "set_thinking_level"):
        session.set_thinking_level(str(thinking).lower())
    return {"preset": key, "roles": roles, "model": switched_model, "thinkingLevel": getattr(session, "thinking_level", None)}


def role_prompt_summary(session: Any) -> str:
    """Concise summary of configured model roles; returns empty string when none are configured."""
    roles = list_roles(session)
    if not roles:
        return ""
    lines = ["Configured model roles (addressable as `@role` or `@role:thinking`):"]
    for rk in MODEL_ROLES:
        if rk in roles:
            desc = ROLE_DESCRIPTIONS.get(rk, "")
            lines.append(f"- @{rk}: {roles[rk]}" + (f" ({desc})" if desc else ""))
    for rk, val in sorted(roles.items()):
        if rk not in MODEL_ROLES:
            lines.append(f"- @{rk}: {val}")
    return "\n".join(lines)
