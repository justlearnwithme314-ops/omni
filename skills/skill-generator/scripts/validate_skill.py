#!/usr/bin/env python3
"""Validate an Agent Skill folder (`SKILL.md`, frontmatter, gating metadata, referenced paths)."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
REF_RE = re.compile(r"`((?:scripts|references|assets)/[^`\s]+)`")


def _parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", text, re.S)
    if not m:
        raise ValueError("missing YAML frontmatter fenced by ---")
    raw, body = m.group(1), m.group(2)
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(raw) or {}
        if not isinstance(data, dict):
            raise ValueError("frontmatter must be a mapping")
        return data, body
    except ImportError:
        data: Dict[str, Any] = {}
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            if ":" in s and not ln.startswith((" ", "\t")):
                k, v = s.split(":", 1)
                val: Any = v.strip()
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                elif val.startswith("{") or val.startswith("["):
                    try:
                        val = json.loads(val)
                    except ValueError:
                        pass
                data[k.strip()] = val
        return data, body


def validate_skill(skill_dir: Path) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    skill_dir = Path(skill_dir)
    md = skill_dir / "SKILL.md"
    if not md.is_file():
        return {"ok": False, "errors": [f"missing {md}"], "warnings": []}
    text = md.read_text(encoding="utf-8", errors="replace")
    try:
        fm, body = _parse_frontmatter(text)
    except Exception as exc:
        return {"ok": False, "errors": [str(exc)], "warnings": []}

    name = str(fm.get("name") or "").strip()
    if not name:
        errors.append("frontmatter missing required 'name'")
    elif not NAME_RE.match(name) or len(name) > 64:
        errors.append(f"name '{name}' must match ^[a-z0-9]+(-[a-z0-9]+)*$ and be <= 64 chars")
    elif skill_dir.name != name:
        warnings.append(f"folder '{skill_dir.name}' differs from frontmatter name '{name}'")

    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        errors.append("frontmatter missing non-empty string 'description'")
    else:
        if len(desc) > 1024:
            errors.append(f"description exceeds 1024 chars ({len(desc)})")
        elif len(desc) > 320:
            warnings.append(f"description is {len(desc)} chars; concise <= 260 chars avoids truncation")

    lines = body.splitlines()
    if len(lines) > 500:
        warnings.append(f"SKILL.md body has {len(lines)} lines (>500); move detail into references/")

    if "command-dispatch" in fm and str(fm.get("command-dispatch")).lower() == "tool" and not fm.get("command-tool"):
        errors.append("command-dispatch: tool requires 'command-tool'")

    for rel in REF_RE.findall(body):
        if any(ch in rel for ch in "*?<>[]{}"):
            continue
        cand = skill_dir / rel
        if not cand.exists():
            errors.append(f"referenced path does not exist: {rel}")

    return {"ok": not errors, "name": name, "errors": errors, "warnings": warnings, "lines": len(lines)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate a SKILL.md folder.")
    ap.add_argument("path", help="Path to skill directory")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = validate_skill(Path(args.path))
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        status = "OK" if rep["ok"] else "INVALID"
        print(f"[{status}] {rep.get('name') or args.path}")
        for e in rep["errors"]:
            print(f"  ERROR: {e}")
        for w in rep["warnings"]:
            print(f"  WARN:  {w}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
