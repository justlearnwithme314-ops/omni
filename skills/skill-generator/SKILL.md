---
name: skill-generator
description: "Create, validate, and refine reusable Omni/Agent Skills (`SKILL.md` + scripts/references) with cross-harness gating and evals. Use when creating or improving a skill."
---

# Skill Generator

A skill is a self-contained procedural folder (`<name>/SKILL.md`, plus optional `scripts/`, `references/`, `assets/`) loaded on demand so the agent gains specialized workflows without bloating the default context window.

## 1. Decide Scope & Location

Choose where the skill lives:
- **User-wide personal skills**: `<agent-dir>/skills/<name>/` (loaded across all profiles except when `--no-skills`).
- **Project-local skills**: `<project>/.pi/skills/<name>/` or `.agents/skills/<name>/` (trusted projects).
- **Bundled Omni skills**: `skills/<name>/` in the Omni repository (for `skills-universal`, `skill-authoring`, or profiles with `"bundled_skills": true`).
- **Live agent-authored skills**: call `skill_manage(action="create"|"patch"|"write_file", ...)` when `skill-authoring` is enabled.

## 2. Scaffold with `scripts/init_skill.py`

Run the bundler script rather than hand-typing boilerplate:

```bash
python skills/skill-generator/scripts/init_skill.py \
  --name my-skill-name \
  --description "One trigger-focused sentence explaining WHAT it does and WHEN to use it." \
  --with-scripts --with-references \
  --harness generic
```

Supported `--harness` templates: `generic`, `claude`, `openclaw`, `hermes`, `opencode`.

## 3. Authoring Guidelines (Progressive Disclosure)

1. **Frontmatter (`--- ... ---`)**:
   - `name`: lowercase alphanumeric + hyphens only (`^[a-z0-9]+(?:-[a-z0-9]+)*$`), max 64 chars, matches folder name.
   - `description`: max 1024 chars (aim for 120-260 chars because shared skill listings truncate under `skills_budget_chars`). State both *capability* and *trigger phrases* ("Use when...").
   - See `references/frontmatter-matrix.md` for optional cross-harness fields (`platforms`, `metadata.openclaw`, `user-invocable`, `command-dispatch`).
2. **Concise `SKILL.md` body (< 500 lines / ~4,000 tokens)**:
   - Assume an intelligent agent: omit basics, state exact commands, decision trees, constraints, and edge cases.
   - Move bulky API specs, schemas, or style guides into `references/*.md` and point to them explicitly.
   - Put repeatable deterministic checks/generators in `scripts/` so execution consumes zero token generation.

## 4. Validate Before Finishing

Always validate structure, frontmatter limits, gating metadata, and local file references:

```bash
python skills/skill-generator/scripts/validate_skill.py path/to/<name>
```

For interactive CLI management across harnesses:
- `omni skill install <path|github:owner/repo>`
- `omni skill list`
- `omni skill remove <name>`

## 5. Iterate Using Evals

1. Draft 2-3 realistic user prompts (positive triggers + 1 near-miss negative case).
2. Run them against a test session (`omni run "..." --profile ...`) or `omni eval`.
3. Refine trigger phrasing in `description` if missed, or tighten ambiguous instructions in `SKILL.md` / `scripts/`.
