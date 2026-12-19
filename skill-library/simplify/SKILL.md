---
name: simplify
description: Clean up recently changed code without changing what it does - remove duplication, dead code and needless abstraction, reuse existing helpers, fix inefficiencies - then apply the changes and re-run checks. Use when asked to simplify, tidy, refactor lightly or clean up a change.
---

# Simplify

Make the change smaller and clearer while keeping its behaviour exactly the same. This is a quality pass, not a bug
hunt; if you notice a bug, mention it separately instead of folding a fix into the cleanup.

## 1. Scope

The pending change (`git diff HEAD`, or the branch against its base) unless the user names files. Leave code outside
the change alone, except to reuse it.

## 2. Look for

- **Reuse**: new code that duplicates a helper the project already has. Search (`grep`) for similar names and logic
  before keeping a new function.
- **Duplication** inside the change: repeated blocks that one loop, table or small function would replace.
- **Dead weight**: unused variables, imports, parameters and branches; commented-out code; debug prints.
- **Needless structure**: one-use wrapper functions, classes that hold one function, configuration nobody sets,
  premature generality. Inline them.
- **Altitude**: logic placed at the wrong layer (UI code doing parsing, a low-level helper reading global settings).
- **Efficiency**: repeated work in loops (recompiling regexes, re-reading files, O(n²) membership tests on lists),
  per-frame allocations in game loops, blocking calls on a hot path.
- **Clarity**: deeply nested conditions that early returns would flatten; names that do not say what a thing is.

## 3. Apply

Make the edits in small, separate steps. After the edits, run the project's checks (tests, type checker, linter,
or the game's quick build) and fix anything you broke. If there are no tests for the touched code, say so.

## 4. Report

A short list: what you changed and why, in one line each, plus the check results. Mention anything you chose to leave
and why (for example, a duplication that would need a wider refactor).
