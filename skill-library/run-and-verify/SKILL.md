---
name: run-and-verify
description: Start the project's app, server, CLI or game and check that a change actually works in it, not just in tests - find how the project launches, run it, drive it, read its logs or screenshots, and report what was observed. Use when asked to run, start, try, or confirm a change works in the real app or game.
---

# Run and verify

Tests passing is not the same as the feature working. Launch the real thing, exercise the change, and report what you
saw - with evidence.

## 1. Find how it starts

Look in this order and use the first that fits:

1. Project instructions: AGENTS.md, CLAUDE.md, README, `docs/`, a `run`/`dev` skill in the project.
2. Scripts: `package.json` scripts, `Makefile`/`justfile`, `pyproject.toml` entry points, `Cargo.toml` bins,
   `*.sln`/`*.csproj`, `CMakeLists.txt`, Godot `project.godot`, Unity `ProjectSettings/`, Unreal `*.uproject`,
   `run.ps1`/`run.sh`/`build.bat`, `.vscode/launch.json`.
3. Ask the user only if none of these say how.

Prefer the project's quiet or headless wrapper when it has one (a test scene, `--headless`, a smoke-test flag).

## 2. Launch without blocking yourself

Servers, games and watchers keep running. Start them in the background (your shell tool's background option, or
`start`/`nohup ... &` with output redirected to a log file), then poll for readiness: a port that answers, a "ready"
line in the log, or a window title. Do not wait on a fixed long sleep. Note the process id so you can stop it later.

## 3. Exercise the change

- **CLI**: run the exact command a user would, with realistic arguments, and compare the output to what is expected.
- **Server/API**: send real requests (`curl`, a short script) and check status codes and bodies.
- **Web UI**: if you have a browser tool, open the page and click through the flow; otherwise fetch the HTML and check
  the served assets and API calls.
- **Game**: load the scene or level the change affects. Use the engine's command line (headless run, a test map,
  autoplay or replay flags, a debug console command) or the project's test harness. If you can take screenshots
  (a screenshot tool, the engine's screenshot command), capture the moment that shows the change. Read the game log
  for errors and warnings during the run.

## 4. Clean up

Stop only the processes you started, by their id. Leave the user's own running instances alone.

## 5. Report

What you ran, what you did in it, and what you observed (log lines, response bodies, screenshot paths). Say plainly
what worked, what did not, and what you could not check (for example, "needs a GPU" or "needs sign-in").
