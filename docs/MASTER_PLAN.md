# Omni Harness Verification & Master Implementation Plan

*Verified & drafted: 2026-11-26 · Target repository: `D:\Harness\omni` (`main` @ `ab1a66c`, PR #19 merged)*

## 1. Verified Current Condition of the Harness

### 1.1 Codebase Structure & Dual-Kernel State
- **Active kernel (`src/pi/`)**: 123 Python files (38,165 lines) implementing a Pi-compatible event-driven `AgentSession` (`src/pi/agent.py`), JSONL v3 session tree (`src/pi/session.py`), stdlib-only TUI (`src/pi/tui/`), Node ESM extension host (`src/pi/extensions/host/`), and 47 capability modules in `src/pi/caps/` registering **64 `Capability` objects** (49 `feature`, 15 `host`).
- **Legacy kernel (`src/kernel/`, `src/features/`, `src/adapters/`, `src/providers/`)**: 97 Python files (19,339 lines), largely disconnected from `src/pi/`. Only 5 files in `src/pi/` import legacy helpers (`omni_bridge.py`, `caps/browser.py`, `ai/auth.py`, `commands.py`, `agent.py` via `paths.py`).
- **Stale checkout (`D:\Harness\omni-harness`)**: 6-commit obsolete pre-rename copy whose `omni.bat`/`omni.ps1` already forward to `D:\Harness\omni\omni_main.py`.
- **Profiles (`profiles/*.json`)**: 8 built-in profiles (`core`, `lean`, `coder`, `assistant`, `balanced`, `autonomous`, `full`, `evolve`) plus user-customizable profiles in `~/.omni/profiles/` and global overlay toggles in `<agent-dir>/omni-capabilities.json`.
  - Measured context overhead (no extensions/MCP): `core` ~956 tokens (4 tools), `lean` ~1,511 tokens (7 tools), `balanced` ~3,248 tokens (19 tools), `coder` ~4,441 tokens (25 tools), `autonomous` ~4,740 tokens (28 tools), `assistant` ~5,057 tokens (30 tools), `full` ~6,695 tokens (38 tools).

### 1.2 Baseline Test Suite & Uncommitted WIP
- **Uncommitted WIP preserved in `D:\Harness\omni`**:
  - `src/pi/caps/hashline.py` (+982L syntax-block `N*` operations) + `tests/test_hashline_blocks.py`
  - `src/pi/caps/snapcompact.py` (1,939L deterministic zero-LLM compaction) + `tests/test_snapcompact.py` + `on_compact` hook in `src/pi/agent.py` & `src/pi/caps/__init__.py`
  - `src/pi/ai/models.py` & `src/pi/ai/stream.py` (`gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`, `-xhigh` wire mapping)
  - Stray 0-byte file `D` in repo root (to be cleaned up in Wave 0)
- **Baseline unittest run (`python -m unittest discover tests`)**: **494 tests in 159.4s — 489 passed, 3 skipped, 1 failure, 1 error**:
  1. `FAIL`: `tests/test_capabilities_coder.py::TestHashline::test_patch_errors_are_specific` (`PUT 4*:` became valid in WIP `hashline.py`).
  2. `ERROR`: `tests/test_gateway_and_more.py::TestGateway::test_telegram_and_http_channels_end_to_end` (Windows `WinError 10053`: `HttpChannel.do_POST` returns 401 before draining the POST request body).

### 1.3 Verified Bugs & Harness Parity Snapshot

| Bug / Gap | Verified Root Cause |
|---|---|
| TUI blocks ~25 capability slash commands | `CommandSources.entries()` (`src/pi/command_sources.py`) omits `session.caps.commands()`, causing `TUI.submit()` (`src/pi/tui/app.py`) to reject `/trace`, `/usage`, `/board`, `/budget`, `/lsp`, `/persona`, etc. |
| Subagents bypass parent guardrails | `src/pi/caps/task.py` spawns `core` children with `capabilities=[]`, bypassing `approvals`, `sandbox`, `budget`, `secrets`, and `plan` (`plan.py` ignores `tasks` batch items). Subagent cost is excluded from `totals()` and `budget`, `child.shutdown()` isn't called, and `.md` agent `model:` ignores roles. |
| CLI & ACP defects | `omni node pair` missing in `launcher.py:176`; `omni keys` calls undefined `cmd_keys` in `src/cli.py:419`; `polish.py:135` calls `ui.confirm` instead of `ui.ext_confirm`; `omni toggle` omits `load_user()`. |
| Profile / capability metadata bugs | `/profile edit` & `/profile save` drop ~20 profile config keys; `describe_profile()` shows 7 hardcoded keys; `/doctor` omits non-switch `group="host"` caps; `CapabilityManager.load()` skips topological `requires` checks; `full.json` omits `mcp-audit`. |

#### Feature Parity Snapshot Across All 8 Target Harnesses (Pre-Wave-1)
1. **Pi (`pi-mono`)**: Core loop, 7/8 tools, JSONL v3 tree, 24/24 commands, 33/33 ExtensionAPI names, 30/41 events, MCP stdio+HTTP+OAuth, codemode, packages, RPC (25/31), 3/8 OAuth providers, 29/89 keybindings. Missing: `powershell`, `*Operations` interfaces, 9 events, `resources_discover` return wiring, 60 keybindings, 6 RPC commands + bidirectional UI, MCP CIMD/SSH/per-project, QuickJS/model-classify/image in codemode, 5 OAuth providers.
2. **Oh My Pi (`oh-my-pi`)**: `hashline` + `N*` WIP, `snapcompact` WIP, `ast_grep`/`ast_edit`, 11/14+ `lsp` actions, read-only `github`, stateless `code_exec`, post-message `rules`, 33/88 slash commands, basic `model_roles` for `task`. Missing: mid-stream TTSR + judge rules, 16 typed model roles globally, ~58 slash commands, `think`/`security_scan`/`mnemopi`/stateful Python+JS kernel, Sixel inline images, OMP ExtensionAPI/event delta, foreign importers (Cursor/Windsurf/OpenCode/Codex/Claude sessions).
3. **OpenClaw (`openclaw`)**: Discovery + manifest provider catalog + 7 core hooks + basic HTTP polling gateway (`telegram`, `slack`, `discord`, `http`, `webhook`) + HTTPS nodes + `approvals` + `advisor` + `feeds` + `board` + `quiet-output`. Missing: 40+ plugin `register*` APIs + `api.runtime` + 32/39 hooks, real Slack Socket Mode / Discord Gateway WS / WhatsApp / Signal / Matrix / WS Control Plane, durable ingress queue & routing bindings, media/threads/reactions, reverse-WS node transport, `command-dispatch`, `SOUL.md`/`IDENTITY.md`, `omni import openclaw`, diagnostic trajectory exporter.
4. **OpenCode (`opencode`)**: **0% dedicated support**. Missing: `opencode.json[c]` loader, `.opencode/` resources, glob `allow`/`ask`/`deny` + `external_directory` + `doom_loop`, `apply_patch` & `batch`, primary/subagent switching & `@agent`, auto-formatters, git-independent shadow snapshots (`/undo`/`/redo`), `/init`, `opencode serve` + `attach` HTTP/SSE API, and OpenCode JS/TS plugin hook shims.
5. **Hermes (`hermes-agent`, `hermes-self-evolution`)**: `MEMORY.md`/`USER.md`, `skill_manage`, `task`, `hermes-plugins` (8/46 hooks), `hermes_platforms` basic text bridge, `image_gen`, `voice`, `persona`, `consensus`, `batch`, `mcp_server`, `acp_server`, single-shot `evolve.py`. Missing: 38/46 `VALID_HOOKS` + middleware + full `PluginContext`, composable `toolsets`, SQLite FTS5 session search, Skill Curator, iterative DSPy/GEPA self-evolution with dataset & rubric judge, turn-level `/moa`, full ACP/MCP server methods, `omni import hermes`.
6. **Temporal (`temporal`)**: JSONL `durable-run` crash markers + `/resume-run` + `read_only` regex retry (`caps/durable.py`), file-backed cron & broadcast signals (`caps/scheduler.py`). Missing: typed event history store, full `RetryPolicy`, activity heartbeats & 4 timeouts, targeted signals/`SignalWithStart`, live `Query`, validated `Update`, durable timers, cancellation scopes + `shielded()`, child `ParentClosePolicy`, `ContinueAsNew`, `patched()`, cross-process OS lock, 6 schedule overlap policies + backfill/catchup/jitter/timezone, optional `temporalio` SDK backend.
7. **Daytona (`daytona-v0.190.0`)**: Single local Docker/Podman container for synchronous `bash` (`caps/sandbox.py`). Missing: hardening flags (`--cap-drop=ALL`, `--pids-limit`, `--read-only`), multi-sandbox lifecycle (`start`/`stop`/`pause`/`archive`/`recover`/`fork`/auto-stop/auto-archive), declarative `Image` builder & `SnapshotRegistry`, `VolumeService`, preview URLs/ports, container-native FS/Git/PTY/CodeInterpreter/LSP routing, shadow worktree backend, CIDR/domain egress allowlist proxy, and real `DaytonaApiBackend`.
8. **Langfuse (`langfuse`)**: Flat JSONL traces + legacy `/api/public/ingestion` v3 POST (`caps/tracing.py`), basic `evals.py`, static `usage.py --html`. Missing: v4 OTLP/HTTP `/api/public/otel/v1/traces` + bounded batch queue/drain, nested `parentObservationId`/subagent spans + generation `input`/TTFT/media, regex multi-tier pricing catalog, versioned `prompts_registry`, rich score types/configs, managed datasets + LLM-judge evaluators + run comparison, interactive waterfall/timeline HTML observability dashboard.

---

## 2. Architecture Principles for Toggleable & Customizable Profiles

1. **Zero bloat in `core`**: `profiles/core.json` stays strictly ~956 tokens (4 core tools). Every new subsystem is a modular `Capability` in `src/pi/caps/` or profile-configured backend with zero cost when disabled.
2. **Composable data-driven profiles**: Profiles inherit via `extends`, add/remove capabilities (`+id` / `-id`), and carry per-capability config blocks preserved cleanly by `/profile edit`, `/profile save`, and `/profile show`.
3. **Granular user toggling**: `/capabilities` and `omni toggle <id> [on|off]` control global overlays, while custom profiles in `~/.omni/profiles/*.json` allow per-workflow presets (`core`, `lean`, `coder`, `assistant`, `balanced`, `autonomous`, `opencode`, `full`, `evolve`, `enterprise`).
4. **Pure-stdlib baseline + optional native/SDK acceleration**: Everything installs and passes offline tests with stdlib Python (+ Node for extensions), while optionally delegating to `temporalio`, `daytona`, `langfuse` / OTLP, `ast-grep`, or Docker/Podman when present.

---

## 3. Execution Waves

### Wave 0 — Critical Stabilization & Bug Fixes (Coordinator)
- Delete stray root file `D`; preserve all uncommitted WIP (`hashline`, `snapcompact`, `models`, `stream`).
- Fix `TestHashline.test_patch_errors_are_specific` (`tests/test_capabilities_coder.py`) and `HttpChannel.do_POST` early-return request draining (`src/pi/gateway.py`).
- Surface capability slash commands in `CommandSources.entries()` (`src/pi/command_sources.py`, `src/pi/caps/__init__.py`) so TUI `/` autocomplete and execution work for all ~25 capability commands.
- Harden subagent guardrails (`src/pi/caps/task.py`, `plan.py`, `agent.py`, `budget.py`): enforce parent `approvals`/`sandbox`/`secrets`/`plan` on single & parallel tasks, fix `.md` agent `model:` role resolution, share runtime auth & extension providers, track subagent usage in `totals()`/`budget`, call `child.shutdown()`, lock batch updates.
- Fix `omni node pair` routing (`launcher.py`), `omni capabilities`/`toggle` user module loading (`launcher.py`), `ui.ext_confirm` in `polish.py`, `cmd_keys` in `src/cli.py`, full config preservation in `/profile edit|save|show`, `/doctor` host-module listing, topological `requires` checks in `CapabilityManager.load()`, and `profiles/full.json` cleanup.
- Add `tests/test_wave0_fixes.py` and verify **100% green `python -m unittest discover tests`**.

### Wave 1 — Parallel Subagents (Disjoint New & Upgraded Engines)
1. **`opencode-builder`**: `src/pi/caps/opencode_compat.py` (`opencode-compat`, `opencode-snapshot`), `src/pi/opencode_server.py` (`omni serve` / `omni attach`), `src/pi/extensions/host/shims/opencode-plugin.mjs`, `profiles/opencode.json`, `tests/test_opencode_compat.py`.
2. **`langfuse-builder`**: `src/pi/pricing.py`, `src/pi/prompts_registry.py` (`prompt-registry`), upgraded `src/pi/caps/tracing.py` (v4 OTLP + batch queue/drain + nested spans + rich scores + media), upgraded `src/pi/evals.py` (datasets + LLM-judge + parallel + `compare`), upgraded `src/pi/usage.py` (interactive HTML waterfall dashboard), `tests/test_langfuse_v4.py`.
3. **`temporal-builder`**: `src/pi/durable_engine.py`, `src/pi/temporal_backend.py`, upgraded `src/pi/caps/durable.py` (`RetryPolicy`, heartbeats/timeouts, targeted signals/queries/validated updates, timers, cancellation scopes, child `ParentClosePolicy`, `ContinueAsNew`, `patched()`), upgraded `src/pi/caps/scheduler.py` (OS cross-process lock, 6 overlap policies, backfill, catchup, jitter, timezone), `tests/test_temporal_durable.py`.
4. **`daytona-builder`**: `src/pi/sandbox_backends.py` (`LocalContainerBackend`, `WorktreeBackend`, `DaytonaApiBackend`, `Image` builder, `SnapshotRegistry`, `VolumeService`, `NetworkPolicy` + egress proxy, FS/Git/PTY/CodeInterpreter/LSP), upgraded `src/pi/caps/sandbox.py`, `tests/test_daytona_sandbox.py`.
- Coordinator integration: register modules in `caps/__init__.py`, profiles in `profiles.py` (+ `profiles/enterprise.json`), CLI routes in `launcher.py`, subagent nested `child_span` in `task.py`, and run full test suite (`python -m unittest discover tests`).

### Wave 2 — Parallel Subagents (Planned After Wave 1 Verification)
1. **`pi-omp-builder`**:
   - **Pi**: `powershell` tool, pluggable `*Operations` tool interfaces, 9 un-emitted Pi events + `resources_discover` return loading, remaining 60 keybindings + migrations, remaining 6 RPC commands + bidirectional `extension_ui_response`, MCP CIMD/SSH redirect/per-project overrides/`prompts`, remaining 5 OAuth providers & wire APIs, codemode `models.classify`/`generateImages` + resource caps.
   - **OMP**: 16 typed model roles globally (`/fast`, `/slow`, `/modelpreset`, `@role`), true mid-stream TTSR (`message_update` abort/rewind + `judgeRules`), missing tools (`think`, `security_scan`, `mnemopi` vector/episodic memory, stateful IPython/JS eval kernel, extended `github`/`glab` & `lsp` actions), remaining ~58 OMP slash commands, Sixel inline images, foreign importers (Cursor/Windsurf/Cline/OpenCode/Codex/Claude sessions).
2. **`openclaw-hermes-builder`**:
   - **OpenClaw**: Full plugin SDK shims + deep `api.runtime` + 32 remaining hooks, SQLite durable ingress queue + hot-reload pairing + multi-agent bindings/routing + media/threads/reactions/streaming replies + WS control plane + Discord Gateway WS / Slack Socket Mode / WhatsApp / Matrix / Signal, reverse-WS node transport, skill `command-dispatch` & `requires.config`, `SOUL.md`/`IDENTITY.md`, `omni import openclaw`, diagnostic trajectory export.
   - **Hermes**: 46/46 `VALID_HOOKS` + middleware + full `PluginContext`, composable `toolsets`, SQLite FTS5 `session_search` (`messages_fts`), Skill Curator, iterative DSPy/GEPA self-evolution pipeline with golden/synthetic datasets & multi-dimensional LLM judge, turn-level `/moa` consensus, complete ACP (`resume`/`fork`/`list`/`fs`/`terminal`) & MCP server (`resources`/`prompts`/HTTP), `omni import hermes`.
3. **`host-and-profiles-builder`**:
   - Node ESM host updates (`host.mjs`, `shims/*.mjs`) for OMP ExtensionAPI/events, OpenClaw plugin SDK, and OpenCode v1/v2 plugins.
   - Per-profile capability overlays (`omni-capabilities.<profile>.json` fallback + global), YAML profile support, `/capabilities` grouping/filtering by harness origin (`Pi`, `OMP`, `OpenClaw`, `OpenCode`, `Hermes`, `Temporal`, `Daytona`, `Langfuse`), interactive profile preset generator.
   - Live conformance & parity runner (`python -m src.pi.parity`), tracked artifact hygiene (`.pyc` / test DB cleanup), legacy retirement audit, and auto-generated `docs/CAPABILITIES.md` + `README.md`.


---

## 4. Completion & Verification Log

- **Wave 0 (Stabilization & Bug Fixes)**: Completed (`python tests/run_all.py` -> `RESULT ran=500 fail=0 err=0`). Removed stray `D` file; fixed `test_patch_errors_are_specific` and `HttpChannel.do_POST` POST body draining; wired `CapabilityManager.command_entries()` into `CommandSources`; hardened subagent guardrails (`_ParentGateBridge`, inherited `sandbox`/`secrets`/runtime auth/extension providers, `@role` resolution, thread-locked batch updates, `subagent-usage` budget tracking, `child.shutdown()`); fixed `omni node pair`, `cmd_keys`, `ui.ext_confirm`, `load_user`, `/profile edit|save` config preservation, `doctor_lines` host modules, topological `requires` checks, and `profiles/full.json`.
- **Wave 1 (OpenCode, Langfuse v4, Temporal, Daytona)**: Completed (`python tests/run_all.py` -> `RESULT ran=557 fail=0 err=0`). Shipped `opencode_compat.py` + `opencode_server.py` + `opencode-plugin.mjs` + `profiles/opencode.json`; `pricing.py` + `prompts_registry.py` (`prompt-registry`) + upgraded `tracing.py` (OTLP/HTTP + batch queue + `child_span` + media + Score Configs) + `evals.py` (`llm_judge`, datasets, `compare`) + interactive HTML waterfall in `usage.py`; `durable_engine.py` + `temporal_backend.py` + upgraded `caps/durable.py` & `caps/scheduler.py`; `sandbox_backends.py` + upgraded `caps/sandbox.py`; plus `profiles/enterprise.json`.
- **Wave 2 (Pi, Oh My Pi, OpenClaw, Hermes, Host & Profiles, Parity)**: Completed & integrated.
  - **Host, Profiles & Parity**: Upgraded `host.mjs`, `hooks.mjs`, and `shims/openclaw-sdk.mjs`; added YAML+JSON profile loading, per-profile overlays (`toggle(..., per_profile=True)`), `HARNESS_PRESETS`, `compose_profile`, `capabilities_by_harness`, and live `src/pi/parity.py` (`omni parity` / `/parity`).
  - **Pi & Oh My Pi**: Added `tools/powershell.py`, `tools/operations.py` (`*Operations` + `LocalOperations` + `run_user_bash`), `model_roles.py` / `caps/model_roles.py`, `caps/omp_tools.py` (`think`, `security_scan`, `code_exec` stateful Python/JS), `caps/mnemopi.py`, `importers.py`, mid-stream TTSR in `caps/rules.py`, extended `github`/`lsp`/`modes`/`mcp`/`mcp_oauth`/`tui/keybindings`/`tui/inline_images`, and missing Pi lifecycle events + `resources_discover` + `command-dispatch` in `agent.py`.
  - **OpenClaw & Hermes**: Upgraded `gateway.py`, `gateway_channels.py` (SQLite durable ingress queue, routing bindings, streaming/threads/reactions/WS/Socket Mode adapters), `node_server.py`, `caps/nodes.py`, `caps/approvals.py`, `caps/skills.py`, `caps/review.py`, `caps/output.py`, and added `trajectory.py`; upgraded `caps/hermes_plugins.py` (46/46 hooks + middleware + `PluginContext`), `caps/search.py` (SQLite FTS5), `evolve.py` (GEPA + rubric judge), `caps/resilience.py` (`/moa`), `acp_server.py`, `mcp_server.py`, plus `caps/toolsets.py` and `caps/curator.py`.
- **Live 8-Harness Parity (`python -m src.pi.parity --markdown`)**: **46/46 (100.0%)** across Pi (7/7), Oh My Pi (6/6), OpenClaw (7/7), OpenCode (6/6), Hermes (5/5), Temporal (5/5), Daytona (5/5), and Langfuse (5/5) — covering **72 built-in capabilities**, **40 built-in + 62 capability slash commands**, **7 core tools (+ optional `powershell`)**, and **10 shipped profiles**.
