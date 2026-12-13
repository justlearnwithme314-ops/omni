---
name: gamedev-agentic
description: "Rule set for agentic game development with parallel Claude subagents: waves, worktrees, quiet builds, one merge test, screenshots, asset licensing. Use when planning or running multi-agent feature work on a game project."
disable-model-invocation: true
---

# Agentic game development rules

Optional skill. Invoke it explicitly (e.g. `/gamedev-agentic`) when starting or resuming parallel feature work on a game.

## 1. Roles (Claude models only)
- **Opus**: picks work, designs hard systems, reviews, resolves merges. Never bulk-implements.
- **sonnet-dev**: implements features (code + one test).
- **haiku-worker**: JSON/content batches, assets, builds, merges, test triage.
- **scout**: searches and reads large files; returns a summary with file:line refs.
- Reports are 200 words at most, with file:line refs. Anything longer goes to a file.

## 2. Project prerequisites (do once, "Wave 0")
1. Quiet build wrapper (`qbuild`) that prints the first ~30 errors plus PASS/FAIL. Add `-Test` and `-Filter <regex>`.
2. Fast compile-only checker (`qcheck -Files ...`) that works from any worktree, takes under a minute and needs no full build.
3. Screenshot tool (`shots`): a headless scenario renders one PNG per feature to `screenshots/wave_NN/`, data-driven (one table row per shot).
4. A project `CLAUDE.md` under 2 KB: commands, a one-line map of the source files, conventions.
5. Deny agent reads of build output, vendored code, references and save data.
6. Registration seams: a new feature is one new file plus one line in a list file. One content registry and one recipe path, JSON first.
7. Build speed: parallel compile (`/MP` or Ninja), precompiled headers, shared static libraries (no per-test recompiles), and sccache if available.

## 3. Wave loop
1. **Pick** (Opus, ~5 min): one small, visible entry per track (4–6 tracks), at most one large. Write them to `planning/waves/wave_NN.md` with ID, owner and files.
2. **Worktrees**: `git worktree add ../wt/<track> -b wave-NN/<track> main`, created from the **local** main.
   Don't rely on automatic isolation that branches from an unpushed remote.
3. **Tracks in parallel**, one agent each, with the worktree path in the prompt:
   - Data/JSON first. New code goes in a new `feature_<name>` file, with at most one hook line in hotspot files.
   - One focused test, checked **only with qcheck**. No full builds or test runs in worktrees.
   - One commit, then a report that ends with "how to see it in game".
4. **Merge** (haiku-worker, in the main checkout with a warm build cache): merge all branches, keeping both sides of list conflicts.
   Then run **one** `qbuild -Test`. On failure, use `-Filter` to find the culprit, then fix or revert that one merge.
5. **Show**: run `shots`. Open each PNG and check the feature is actually visible. Launch the game once for the user.
6. **Playtest**: the user marks keep / tweak / cut in `wave_NN.md`. That steers the next pick. Small waves can share one merge and test run.

## 4. Build discipline
- Never run two full builds at once. Never rebuild "to be sure" after a PASS with no new changes.
- Run full tests once per merge batch. Use targeted `-Filter` reruns otherwise.
- Read logs only through the wrappers' quiet output.

## 5. Multiplayer-ready by default (if the game is networked)
New gameplay state is server-authoritative, deterministic and serialisable, with stable IDs and order. Clients add only visuals.

## 6. Assets
1. Use the project's existing asset library first. Tinting or recolouring is fine.
2. Otherwise use only permissive sources: CC0, CC BY or CC BY-SA. Examples: OpenGameArt, Kenney, Luanti ContentDB, Poly Haven.
   Never use ripped or commercial game assets.
3. Log every new asset in the assets CREDITS.md file: file, source URL, author, licence.
4. Spend at most ~10 minutes per asset, then use a tinted placeholder and say so in the report.

## 7. Originality
Using mechanics from other games as a reference is fine. Use original names, art, sounds and levels. Never recreate a specific game's content or look.

## 8. Token hygiene
- Start a fresh chat every wave or two. Treat the handover file and `wave_NN.md` as shared memory.
- Agents grep single roadmap entries and never read whole hotspot files. Wide searches go to scout.
- Batch independent tool calls, and don't re-read files you just edited.
