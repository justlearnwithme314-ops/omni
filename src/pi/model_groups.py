"""User-named model groups (/group_models): one entry per group in /model, and `group:<name>` as a model spec.

Stored in <agent dir>/model-groups.json as {"groups": {"My APIs": ["provider/model-id", ...]}}.
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

GROUP_MARK = "▣ "
ALL_PROVIDERS = "All providers…"
_rr: Dict[str, itertools.count] = {}


def _path(session: Any = None) -> Path:
    base = getattr(session, "agent_dir", None) or (Path.home() / ".pi" / "agent")
    return Path(base) / "model-groups.json"


def load_groups(session: Any = None) -> Dict[str, List[str]]:
    try:
        d = json.loads(_path(session).read_text(encoding="utf-8"))
        g = d.get("groups") if isinstance(d, dict) else None
        return {str(k): [str(x) for x in v] for k, v in (g or {}).items() if isinstance(v, list)}
    except (OSError, ValueError):
        return {}


def save_groups(groups: Dict[str, List[str]], session: Any = None) -> None:
    p = _path(session)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"groups": groups}, indent=2), encoding="utf-8")
    tmp.replace(p)


def find_group(groups: Dict[str, List[str]], name: str) -> Optional[str]:
    n = name.strip().lower()
    return next((k for k in groups if k.lower() == n), None)


def members(session: Any, name: str) -> List[Dict[str, Any]]:
    """The group's models that exist in the registry, in the group's order."""
    out = []
    for spec in load_groups(session).get(name, []):
        prov, _, mid = spec.partition("/")
        m = session.registry.find(prov, mid) if mid else None
        if m:
            out.append(m)
    return out


def resolve_group(session: Any, spec: str) -> Optional[Dict[str, Any]]:
    """`group:<name>` -> the next signed-in member (round robin, spreads load across the group's keys/models)."""
    if not spec.lower().startswith("group:"):
        return None
    groups = load_groups(session)
    name = find_group(groups, spec[6:])
    if not name:
        return None
    ms = [m for m in members(session, name) if session.auth.has_auth(m["provider"])]
    if not ms:   # every key cooling down: take the member whose key comes back first (the request waits for it)
        waits = [(session.auth.keyring_wait_seconds(m["provider"]), m) for m in members(session, name)]
        waits = [(w, m) for w, m in waits if w is not None]
        return min(waits, key=lambda x: x[0])[1] if waits else None
    if not ms:
        return None
    # the turn is remembered on disk, so separate runs (each omni_task, each Omni) keep rotating too
    state = _path(session).with_name("model-groups-state.json")
    try:
        st = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    i = int(st.get(name, -1)) + 1
    st[name] = i % 1_000_000
    try:
        state.write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        pass
    return ms[i % len(ms)]
