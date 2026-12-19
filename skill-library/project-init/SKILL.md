---
name: project-init
description: Write or update a short project instructions file (AGENTS.md, CLAUDE.md, or the harness's equivalent) that tells a new coding session how the project is built, tested, run and laid out, and which rules to follow. Use when asked to initialise a project for agents, write AGENTS.md/CLAUDE.md, or document the codebase for AI assistants.
---

# Project instructions file

A good instructions file is short, specific, and true. It saves every future session from rediscovering the same
facts. It is not a tutorial or a copy of the README.

## 1. Pick the file

- Existing file wins: update AGENTS.md, CLAUDE.md, GEMINI.md, `.cursorrules`, or `.github/copilot-instructions.md`
  if one exists.
- New project: AGENTS.md is read by most harnesses (Omni, Codex, OpenCode, Cursor). Claude Code reads CLAUDE.md; a
  one-line CLAUDE.md containing `@AGENTS.md` makes it read the same file.

## 2. Gather facts (read, do not guess)

- Build, test, lint, format and run commands, from package scripts, Makefile, CI workflows (`.github/workflows`),
  and the README. Prefer the commands CI runs.
- How to run one test, and any quiet or fast variants.
- The layout: the few top-level folders that matter and what lives in each; entry points.
- Conventions you can see in the code: language versions, formatting, error handling, naming, where tests go.
- Gotchas: generated files not to edit, slow or flaky steps, required environment variables (names only, never
  values), platform quirks (Windows paths, shells).
- For games: engine and version, how to open and run a scene or level headless, where assets and data files live,
  asset licensing rules, and any build that takes minutes.

## 3. Write it

Aim for under ~150 lines. Sections, each a few bullets:

```
# <Project>
One or two sentences on what it is.

## Commands
## Layout
## Conventions
## Gotchas
```

Write commands exactly as they are typed. No marketing, no obvious advice ("write clean code"), no content that is
already in the README unless agents need it.

## 4. Check

Run the commands you wrote down (at least build and one test) to make sure they work as written. Show the user the
file and point out anything you could not verify.
