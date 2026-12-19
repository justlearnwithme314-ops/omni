---
name: git-commit-pr
description: Commit work with a clear message, keep unrelated or generated files out, branch off the default branch first, push and open a pull request with a useful description. Use when asked to commit, make a branch, push, or open a PR.
---

# Commits and pull requests

## Before committing

1. `git status --short` and `git diff --stat`: see everything that changed.
2. Leave out what does not belong:
   - generated files (build output, caches, test databases, lockfile churn the change did not need);
   - secrets (`.env`, credential files, keys, local settings such as `*.local.json`) - never commit these; warn the
     user if they ask you to;
   - unrelated edits the user made for other reasons: ask, or commit them separately.
3. Run the project's quick checks if they exist (tests for the touched area, linter, type checker, the game's quick
   build). Do not commit a known-broken state unless the user wants a WIP commit.
4. On the default branch (`main`/`master`) and the user did not say otherwise: create a branch first,
   `git switch -c <short-kebab-description>`.

## The message

```
area: what changed, in the imperative, under ~70 characters

Why the change was needed and what it does, wrapped at ~72 columns.
Group details as short bullet lines by area when there are several.
Mention anything a reviewer must know (migrations, new settings,
behaviour changes, what was not tested).
```

Match the repository's existing style (`git log --oneline -15`): prefixes like `feat:`/`fix:`, ticket ids,
sentence case. Add any attribution or sign-off lines the project or user requires.

Stage files by name (`git add path ...`) rather than `git add -A`, then `git commit`. Use a heredoc or a message file for
multi-line messages so the shell does not mangle them.

## Pull requests

Only when asked. Push with `git push -u origin <branch>`. With the `gh` CLI: `gh pr create --title ... --body-file ...`.
The body: what and why, how it was tested, anything risky, screenshots for UI or gameplay changes. Never force-push
shared branches or merge without being asked.

## Never

Skip hooks (`--no-verify`), rewrite published history, or delete branches unless the user asks for exactly that.
