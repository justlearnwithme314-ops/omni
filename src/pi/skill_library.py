"""Omni's optional skill library (`<omni>/skill-library/<name>/SKILL.md`).

Skills that work with any model - nothing in them needs Claude-only tools. They are off by default, since every listed
skill costs context for its description line; switch them on with `/skills enable <name>` (settings.json
`skillLibrary`: a list of names, or "all"), or per profile with `skill_library`, which adds to the settings list.
A switched-on library skill is offered even where the profile's `skills_allow` would hide it: it was asked for by name.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

from .profiles import PROJECT_ROOT

LIBRARY = PROJECT_ROOT / "skill-library"


def available(root: Path = LIBRARY) -> List[Tuple[str, str, Path]]:
    """[(name, description, folder)] of every skill in the library, by name."""
    from .resources import parse_frontmatter
    out = []
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        f = d / "SKILL.md"
        if not f.is_file():
            continue
        try:
            fm, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append((str(fm.get("name") or d.name), str(fm.get("description") or ""), d))
    return out


def _names(v: Any) -> Tuple[bool, List[str]]:
    if isinstance(v, str):
        return (v.strip().lower() == "all"), ([] if v.strip().lower() == "all" else [v.strip()])
    if isinstance(v, list):
        names = [str(x).strip() for x in v if str(x).strip()]
        return ("all" in [n.lower() for n in names]), [n for n in names if n.lower() != "all"]
    return False, []


def enabled(settings_value: Any, profile: Any = None, root: Path = LIBRARY) -> List[Tuple[str, str, Path]]:
    """The library skills switched on by settings.json `skillLibrary` plus the profile's `skill_library`."""
    every, names = _names(settings_value)
    if isinstance(profile, dict):
        e2, n2 = _names(profile.get("skill_library"))
        every, names = every or e2, names + n2
    want = {n.lower() for n in names}
    return [s for s in available(root) if every or s[0].lower() in want or s[2].name.lower() in want]


def is_library_skill(path: Any, root: Path = LIBRARY) -> bool:
    try:
        return Path(str(path)).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def set_enabled(current: Any, names: List[str], on: bool, root: Path = LIBRARY) -> Tuple[Any, List[str], List[str]]:
    """(new settings value, names changed, unknown names) for `/skills enable|disable <names|all>`."""
    known = {s[0].lower(): s[0] for s in available(root)}
    every, have = _names(current)
    have_l = {n.lower() for n in have}
    if every:
        have_l = set(known)
    asked = [n.strip() for n in names if n.strip()]
    if any(n.lower() == "all" for n in asked):
        changed = sorted(set(known) - have_l) if on else sorted(have_l & set(known))
        return ("all" if on else []), [known[n] for n in changed if n in known], []
    unknown = [n for n in asked if n.lower() not in known]
    changed = []
    for n in asked:
        k = n.lower()
        if k not in known:
            continue
        if on and k not in have_l:
            have_l.add(k); changed.append(known[k])
        elif not on and k in have_l:
            have_l.discard(k); changed.append(known[k])
    value: Any = "all" if have_l >= set(known) and known else sorted(known.get(k, k) for k in have_l)
    return value, changed, unknown
