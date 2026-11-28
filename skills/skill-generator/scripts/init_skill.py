#!/usr/bin/env python3
"""Scaffold a new cross-harness SKILL.md bundle."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def normalize_name(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:64]


def build_frontmatter(name: str, description: str, harness: str) -> str:
    lines = ["---", f"name: {name}", f"description: {json.dumps(description, ensure_ascii=False)}"]
    if harness == "hermes":
        lines.append("platforms: [linux, macos, windows]")
    elif harness == "openclaw":
        oc = {"openclaw": {"requires": {"bins": []}, "os": ["linux", "darwin", "win32"]}}
        lines.append(f"metadata: {json.dumps(oc, ensure_ascii=False)}")
        lines.append("user-invocable: true")
    elif harness == "claude":
        lines.append("# allowed-tools: Read, Grep, Glob, Bash")
    elif harness == "opencode":
        lines.append("agent: build")
    lines.append("---")
    return "\n".join(lines)


def create_skill(
    name: str,
    description: str,
    base_dir: Path,
    *,
    with_scripts: bool = False,
    with_references: bool = False,
    with_assets: bool = False,
    harness: str = "generic",
    force: bool = False,
) -> Path:
    slug = normalize_name(name)
    if not slug or not NAME_RE.match(slug):
        raise ValueError(f"invalid skill name: {name!r}")
    if not description or len(description) > 1024:
        raise ValueError("description must be 1..1024 characters")
    skill_dir = base_dir / slug
    if (skill_dir / "SKILL.md").exists() and not force:
        raise FileExistsError(f"skill already exists: {skill_dir}")
    skill_dir.mkdir(parents=True, exist_ok=True)

    fm = build_frontmatter(slug, description.strip(), harness)
    body_parts = [
        fm,
        "",
        f"# {slug.replace('-', ' ').title()}",
        "",
        "## When to Use",
        "",
        f"{description.strip()}",
        "",
        "## Workflow",
        "",
        "1. Inspect the workspace and gather required inputs.",
        "2. Execute the core procedure step by step.",
        "3. Verify outputs before reporting completion.",
    ]
    if with_scripts:
        sdir = skill_dir / "scripts"
        sdir.mkdir(exist_ok=True)
        (sdir / "run.py").write_text(
            "#!/usr/bin/env python3\n"
            f'"""Helper script for {slug}."""\n'
            "import sys\n\n"
            "def main() -> int:\n"
            f"    print('{slug}: ok')\n"
            "    return 0\n\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        body_parts += ["", "## Scripts", "", f"- `scripts/run.py` — deterministic helper for `{slug}`."]
    if with_references:
        rdir = skill_dir / "references"
        rdir.mkdir(exist_ok=True)
        (rdir / "guide.md").write_text(
            f"# {slug} Reference\n\nPlace detailed schemas, examples, and checklists here.\n",
            encoding="utf-8",
        )
        body_parts += ["", "## References", "", "- Read `references/guide.md` when detailed rules are needed."]
    if with_assets:
        (skill_dir / "assets").mkdir(exist_ok=True)

    (skill_dir / "SKILL.md").write_text("\n".join(body_parts) + "\n", encoding="utf-8")
    return skill_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scaffold a new SKILL.md folder.")
    ap.add_argument("--name", required=True, help="Skill name (kebab-case)")
    ap.add_argument("--description", required=True, help="Trigger description (<= 1024 chars)")
    ap.add_argument("--dir", default="skills", help="Parent skills directory (default: ./skills)")
    ap.add_argument("--with-scripts", action="store_true")
    ap.add_argument("--with-references", action="store_true")
    ap.add_argument("--with-assets", action="store_true")
    ap.add_argument("--harness", default="generic", choices=("generic", "claude", "openclaw", "hermes", "opencode"))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    try:
        out = create_skill(
            args.name,
            args.description,
            Path(args.dir),
            with_scripts=args.with_scripts,
            with_references=args.with_references,
            with_assets=args.with_assets,
            harness=args.harness,
            force=args.force,
        )
        print(f"Created skill at {out}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
