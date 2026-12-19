---
name: code-review
description: Review a diff, branch, pull request or set of files for correctness bugs and report only verified, ranked findings. Use when asked to review code or a change, check a PR, or look for bugs before committing or merging.
---

# Code review

The goal is a short list of real problems the change introduces, each one checked, ranked by how much it matters.
A review that lists ten maybes is worse than one that names two certain bugs.

Tool names differ between harnesses (Omni: `bash`, `read`, `grep`; Claude Code: `Bash`, `Read`, `Grep`). Use what you have.

## 1. Find the change

- No target given: `git diff HEAD` (staged and unstaged). If that is empty, the branch against its base:
  `git merge-base HEAD main` (or `master`), then `git diff <base>...HEAD`.
- A PR number with the `gh` CLI available: `gh pr diff <n>` and `gh pr view <n>` for the description.
- A path: review those files as they stand.

Read the commit messages or PR description: they say what the change is meant to do, and a change that does
something else is itself a finding.

## 2. Read enough context

For every changed hunk, read the surrounding function and the callers of anything whose signature or behaviour
changed (`grep` for the name). Read project instruction files (AGENTS.md, CLAUDE.md, CONTRIBUTING) once: a broken
documented rule is a finding.

## 3. Look for these, in this order

1. **Wrong results**: inverted conditions, off-by-one, wrong variable, unit mix-ups, integer division, float equality.
2. **Crashes**: null/None/undefined access, missing keys, index out of range, unhandled exceptions on a normal path.
3. **State**: mutation of shared or cached data, missing reset, stale reads, ordering assumptions, races between
   threads, async calls not awaited.
4. **Resources**: files, sockets, locks, processes or subscriptions not released on every path, including errors.
5. **Contracts**: a changed return type or meaning with callers left unchanged; changed defaults; serialization or
   save-file formats that old data can no longer load.
6. **Edge inputs**: empty collections, zero, negative numbers, very large inputs, unicode, Windows paths.
7. **Tests**: new behaviour with no test, or tests that assert nothing meaningful.

Skip style, naming and formatting unless the project's own rules demand them.

## 4. Verify each candidate

Before reporting, try to prove it: trace the concrete input that breaks it, run the code or a test if you can
(a two-line script often settles it), or find the caller that triggers it. Drop anything you cannot back with a
concrete failure scenario. Mark the rest **confirmed** (you reproduced or traced it end to end) or **plausible**
(the path is real but you could not run it).

If you have a subagent tool and the change is large, you may split files between subagents for the first pass,
but verify their findings yourself.

## 5. Report

Most severe first. For each finding:

```
[severity] path/to/file.ext:LINE: one-sentence statement of the defect
  Fails when: concrete input or state -> wrong output or crash
  Fix: the smallest change that fixes it (optional)
```

Severity: **important** (a bug this change adds), **pre-existing** (was already there, only if it is in the touched
code), **nit** (minor; include only if asked). End with one line: how many findings, and what you could not check.
If nothing survived verification, say so plainly. Do not change files unless asked to fix.
