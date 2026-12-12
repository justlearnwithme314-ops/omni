# Capabilities and profiles

Omni is built from **capabilities**: self-contained modules (76 built-in across harnesses) that load only when a profile or you switch them on.
The barebones `core` profile loads none of them; `full` and `enterprise` enable the broadest sets. Profiles support JSON or YAML (`.json`, `.yaml`, `.yml`), `extends` inheritance, `+id` / `-id` capability lists, harness presets (`omni profile compose`), and global or per-profile overlays (`omni toggle <id> on|off [--profile NAME]`).

## Profiles

| Profile | Extends | Adds / Purpose | Alias (inspiration) |
|---|---|---|---|
| `core` | – | 4 tools (`read bash edit write`), extensions, skills, prompt templates | `pi`, `minimal` |
| `lean` | core | `grep find ls` | |
| `coder` | lean | Coding workhorse: `todo`, `task`, `ask`, `fetch`, `checkpoint`, `plan`, `ast`, `hashline`, `lsp`, `code-exec`, `code-nav`, `web-search`, `github`, `model-roles`, `omp-tools` | `omp` |
| `assistant` | lean | Long-lived assistant: persistent `memory`, `memory-archive`, `memory-reflect`, `skill-authoring`, `skill-curator`, `skills-universal`, `toolsets`, `todo`, `task`, `ask`, `fetch` | `hermes` |
| `balanced` | lean | Everyday work: `todo`, `ask`, `fetch`, search, diagnostics, approvals, Hermes plugins, Omni tools | |
| `autonomous` | balanced | Hands-off multi-step work: balanced + subagents, memory, shared skills, OpenClaw plugins, nodes, scheduler, durable | `openclaw` |
| `full` | autonomous | Everything on: autonomous + skill authoring, `opencode-compat`, `opencode-snapshot`, `prompt-registry`, `mnemopi`, `toolsets`, `omp-tools`, `model-roles`, `skill-curator` | |
| `evolve` | autonomous | Autonomous plus self-evolution (`self-evolve`, trajectory & GEPA optimization) | |
| `opencode` | lean | OpenCode workflow: glob permissions, `doom_loop` guard, `apply_patch`, `batch`, shadow snapshots (`/undo` / `/redo`), formatters, LSP and plan mode | |
| `enterprise` | full | Full harness plus Langfuse v4 OTLP tracing, versioned `prompt-registry`, and enhanced Temporal retry defaults | |

The old aliases keep working everywhere (`omni pi`, `--profile hermes`, `/profile omp`, `--profile openclaw`). User-created profiles live in `~/.omni/profiles/*.{json,yaml,yml}` and can be generated with `omni profile compose --harnesses ...`.

Measured context cost per request (`python -m src.pi.parity --markdown`, estimated system prompt + tool schemas, no external extensions or MCP servers loaded):

| Profile | Tools | Capabilities | Total tokens |
|---|---:|---:|---:|
| `core` | 4 | 0 | **972** |
| `lean` | 7 | 0 | 1,529 |
| `opencode` | 16 | 12 | 3,160 |
| `balanced` | 25 | 23 | 4,303 |
| `coder` | 25 | 30 | 4,884 |
| `assistant` | 31 | 39 | 5,615 |
| `evolve` | 37 | 36 | 6,541 |
| `autonomous` | 37 | 36 | 6,542 |
| `full` | 48 | 51 | 8,696 |
| `enterprise` | 49 | 52 | 9,000 |

`/capabilities [--by-harness]` and `omni parity --markdown` report live numbers, per-module costs, and conformance checks for your setup.

## Capabilities

Features (native modules, `src/pi/caps/`):

| id | Tools | What it does | Follows | Cost |
|---|---|---|---|---|
| `todo` | `todo` | Task list for multi-step work; stored in the session file, so it survives resume, fork and compaction | Hermes `todo`, Oh My Pi `todo_write` | ~135 |
| `ask` | `ask` | The model asks you a question with selectable options; headless runs get "decide yourself" | Oh My Pi `ask`, Hermes `clarify` | ~90 |
| `fetch` | `fetch` | Web page / API response as text, paged with `max_chars` + `offset` (default 12,000 characters) | Oh My Pi `fetch`, Hermes `web_extract` | ~115 |
| `memory` | `memory` | Two bounded stores injected into the prompt: `MEMORY.md` (2,200 chars) and `USER.md` (1,375 chars), in Hermes' file format | Hermes memory | ~160 + store |
| `task` | `task` | Subagent with a fresh context; only its final report returns to the parent | Oh My Pi `task`, Hermes `delegate_task` | ~150 |
| `skills-universal` | – | Also reads skills from `~/.claude`, `~/.hermes`, `~/.openclaw`, `~/.omp/agent`, `~/.codex` (and the project's `.claude` / `.openclaw` / `.hermes` when trusted); applies OpenClaw and Hermes gating | OpenClaw, Hermes, Agent Skills | listing only |
| `skill-authoring` | `skill_manage` | The agent writes and patches its own skills in `<agent-dir>/skills/` | Hermes `skill_manage`, OpenClaw skill-workshop | ~200 |
| `checkpoint` | `checkpoint`, `rewind` | Explore, then rewind: the exploration leaves the model's context and only the report stays (it remains in the session file and transcript) | Oh My Pi | ~200 |
| `plan` | `exit_plan_mode` | `/plan` makes the session read-only (tool gate) until you approve the model's plan | Oh My Pi plan mode | ~80 |
| `ast` | `ast_grep`, `ast_edit` | Structural search and rewrite through the `ast-grep` CLI; off and free when the program is not installed | Oh My Pi | ~300 |
| `web-search` | `web_search` | Titles, URLs and snippets through Tavily, Brave or Exa (with a key) or DuckDuckGo (no key) | Oh My Pi, Hermes | ~70 |
| `session-search` | `session_search`, `/search` | Find earlier conversations by text, across all projects | Hermes `session_search` | ~80 |
| `hashline` | replaces `read`, `edit` | `read` shows `[path#TAG]` + numbered lines; `edit` takes line-addressed patches (`PUT 3.=5:` + `+rows`). Opt-in: in no built-in profile | Oh My Pi hashline mode | ~480 (replaces ~390) |
| `snapcompact` | – | Deterministic, zero-LLM compaction: archives discarded turns verbatim (`¶user:`/`¶ai:`/`¶call:` + paired `<out>…</out>`, grouped `FILES` tree, head+tail truncation, data-URL elision) with verbatim text edges and bitmap PNG frames for long middles. Opt-in: in no built-in profile | Oh My Pi snapcompact | 0 |

Hosts for other people's code (also capabilities):

| id | What it runs |
|---|---|
| `hermes-plugins` | Hermes plugins (`plugin.yaml` + `register(ctx)`) from `~/.hermes/plugins`, the project's `.hermes/plugins` and Omni's `plugins/hermes`, in-process, with their tools, commands, prompt sections and hooks: `pre_tool_call` (veto), `post_tool_call`, `transform_tool_result`, `transform_terminal_output`, `pre_llm_call` (adds context), `post_llm_call`, `on_session_start` / `on_session_end`. Other registrations are accepted and listed by `/doctor` as not supported yet |
| `hooks` | Shell-command hooks in Claude Code's format (`PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `SessionStart`, `Stop`) from `<agent-dir>/hooks.json` and the project's `.omni/hooks.json`. Exit code 2 blocks. Claude Code's own settings files are read only when the profile sets `"hooks": {"claude": true}` |

`memory` takes extra labeled blocks (Letta's core-memory blocks) per profile: `"memory": {"blocks": {"persona": 800, "project": {"limit": 1500, "description": "..."}}}`.

`task` accepts a `model`: a role from `modelRoles` in settings.json or `model_roles` in the profile (Oh My Pi's smol / slow / plan), or any model id.

`task` also runs **named agents**: markdown files with `name` / `description` / `tools` / `model` frontmatter in `<agent-dir>/agents`, the project's `.omni/agents` or `.pi/agents`, and (with `skills-universal`) `.claude/agents`.

| `claude-compat` | Claude Code's slash commands (`~/.claude/commands`, the project's `.claude/commands`), the project's `.mcp.json`, and Claude Code plugins (a folder with `.claude-plugin/plugin.json`: its `commands/`, `agents/`, `skills/`, `hooks/hooks.json`, `.mcp.json`). `/plugins` lists them. Your own prompts, skills and `mcp.json` win on a name clash |
| `scheduler` | `cronjob` tool, `/cron`, `omni cron list / run / remove`. Jobs (`every 2h`, cron expressions, `in 20m`, ISO times) run a prompt in a fresh unattended session and save the answer under `<agent-dir>/cron/output`. An open session checks every 30 s; `omni cron run` is for Task Scheduler / crontab |

| `openclaw-plugins` | OpenClaw plugins (`openclaw.plugin.json` + `definePluginEntry`) in the Node extension host: their tools, commands and the hooks `before_tool_call`, `after_tool_call`, `before_prompt_build`, `agent_end`, `session_start` / `session_end`. Channels, providers, services and gateway methods are accepted and listed as not supported yet. `/openclaw` shows what loaded. Tested with a plugin written for the test, not with OpenClaw's bundled plugins |

More feature modules:

| id | What it does | Follows |
|---|---|---|
| `diagnostics` | After each `write` / `edit`, a syntax check of the file (Python, JSON, TOML, YAML, JavaScript via `node --check`); problems are appended to the same tool result | Oh My Pi LSP feedback |
| `memory-reflect` | `/reflect`: one extra model call distils the conversation into core memory and the archive. `"memory": {"reflect_on_exit": true}` runs it when a longer session ends. Needs `memory` | Letta sleep-time agent, Oh My Pi `reflect`, Hermes nudges |

`tracing` also has `/rate up|down|<number> [comment]` (a Langfuse score on the last run), and `browser` has a `screenshot` action that returns an image.

A module can declare `requires`. One whose requirement is off is reported in `/capabilities` and `/doctor` with the command that fixes it; the profile wizard adds requirements, and removes dependents, for you.

| id | What it does | Follows |
|---|---|---|
| `approvals` | Asks before destructive shell commands (recursive deletes, force pushes, `sudo`, piping downloads into a shell, …) and edits outside the project. Answer in the UI, or from chat through the gateway (`yes` / `always` / `no`); with nobody to ask it is denied and the model is told. `/approvals` shows and resets the always-allow list. A guard against mistakes, not a security boundary | Hermes command approval, OpenClaw exec approvals |
| `code-exec` | `execute_code`: run a Python or JavaScript snippet in the project folder, with a timeout and capped output | Hermes `execute_code`, Oh My Pi `eval` |

**Your own modules.** Put a Python file that defines `CAPABILITIES = [Capability(...)]` in `<agent-dir>/capabilities/` (or a trusted project's `.omni/capabilities/`). It shows up in `/capabilities`, the profile wizard and `omni toggle` like a built-in one; built-in ids cannot be replaced.

**Hermes memory providers.** A Hermes plugin that calls `ctx.register_memory_provider(...)` gets its prompt block, per-message recall, turn sync and tools wired in (one external provider at a time, as in Hermes).

**Scheduled jobs and chat.** A job created in a gateway conversation reports back to that chat; `deliver: "telegram:<chat id>"` sets it explicitly.

**Profiles from the shell.** `omni profile new <name> --from lean --add todo,fetch --remove mcp`, `omni profile show <name>`, `omni profile delete <name>`.

Host switches (same commands, they flip profile keys):

| id | Controls |
|---|---|
| `extensions` | Node host for Pi / Oh My Pi extensions |
| `bundled-extensions` | extensions shipped in `plugins/pi` |
| `mcp` | MCP servers from `mcp.json` |
| `permission-gate` | confirmation before destructive tool calls |
| `plugins-hermes`, `plugins-openclaw`, `plugins-omni`, `plugins-mcp-legacy` | sources of Omni's plugin registry |

## Switching things on and off

```
/capabilities                 picker: [x]/[ ] per module, with its token cost; Enter toggles
/capabilities memory on       direct
omni capabilities             list, outside a session
omni toggle memory off
omni --capabilities todo,ask  exact list for one run ('' = none); ignores profile and overrides
```

A toggle is saved to `<agent-dir>/omni-capabilities.json` and applies on top of **every** profile. Setting a
capability back to what the profile already says removes the override.

## Custom profiles

```
/profile new                  wizard: pick a base profile, tick modules and hosts, name it
/profile edit my-setup        same picker on an existing custom profile
/profile show my-setup        what a profile is made of
/profile delete my-setup      custom profiles only
```

The wizard writes a JSON file to `~/.omni/profiles/`; nothing changes until the last step.

```
/profile save my-setup        writes ~/.omni/profiles/my-setup.json from the current state
/profile my-setup             switch to it
```

Or write the file yourself. `capabilities` either replaces the inherited list or edits it:

```json
{
  "name": "research",
  "extends": "lean",
  "description": "Read-mostly research setup",
  "capabilities": ["fetch", "task", "memory"],
  "skills_budget_chars": 4000,
  "mcp": false
}
```

```json
{ "name": "coder-quiet", "extends": "coder", "capabilities": ["-ask", "+memory"] }
```

Profile keys: `tools`, `capabilities`, `pi_extensions`, `omni_plugins_pi`, `omni_registry`, `permission_gate`,
`mcp`, `skills_budget_chars`, `skill_dirs` (extra folders for `skills-universal`), `memory.dir`, `prompt_append`,
`accent`, `description`.

## Ideas taken from other open-source projects

Each of these is a capability, built on the Python standard library (the browser one also needs `websockets`).
The projects themselves are cloned under `D:\Harness\references` for reading; none of their code runs here.

| id | Project it follows | What it does here | In profiles |
|---|---|---|---|
| `tracing` | Langfuse | Every run is a trace of generations (model, tokens, cost, latency) and tool spans. Written to `<agent-dir>/traces/<session>.jsonl`; sent to a Langfuse server when `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` are set. `/trace` shows the last run. `"tracing": {"content": false}` keeps text out | assistant, autonomous, full |
| `memory-archive` | Letta (MemGPT) | Archival memory: `archival_memory_insert` / `archival_memory_search` over an unbounded SQLite full-text store. Only a one-line count is in the prompt. Together with `memory` (core) and `session-search` (recall) this gives Letta's three tiers | assistant, autonomous, full |
| `durable` | Temporal | Run markers in the session file detect a run that was cut off; `/resume-run` continues it without repeating finished tool calls, and unfinished calls get an "interrupted, effect unknown" result. Transient failures of read-only tools are retried with backoff | assistant, autonomous, full |
| `browser` | Browser Use | One `browser` tool. Pages are shown as numbered interactive elements (`[3]<button>Sign in</button>`) and the model acts on the number; every action returns the new page state | full |
| `sandbox` | Daytona | `bash` runs in a per-session Docker / Podman container with the project mounted at `/workspace` and the network off; removed when the session ends. `/sandbox` shows it. Off and free without a container runtime | none (opt-in) |

Not taken over: Temporal's server, workers and multi-language SDKs; Letta's agent server, sleep-time agents and
vector search; Browser Use's vision mode and cloud browsers; Daytona's snapshots, remote workspaces and API;
Langfuse's prompt management, evaluations and dashboards.

## Gateway: Omni from chat apps

`omni gateway` is a long-running frontend (OpenClaw's gateway, Hermes' messaging platforms). Each conversation gets
its own session and session file, so context survives restarts and chats never mix.

```json
{ "profile": "assistant", "cwd": "D:/work/notes",
  "channels": { "telegram": {"token": "$TELEGRAM_BOT_TOKEN", "allow": [123456789]},
                "http":     {"port": 18790, "token": "choose-a-secret"} } }
```

That is `<agent-dir>/gateway.json`. Only senders in `allow` are answered; anyone else gets a one-time pairing code
and `omni gateway approve <code>` lets them in. The HTTP channel (`POST /message {"chat", "text"}` with a bearer
token) listens on 127.0.0.1 only. In a chat: `/new`, `/status`, `/stop`. More channels can be added from Python
with `gateway.register_channel(name, factory)`. `omni gateway status` shows the configuration.

## Proactive and self-improving

- **Heartbeats** (OpenClaw): a scheduled job created with `heartbeat: true` reads `HEARTBEAT.md` in its folder and stays silent (no file, no chat message) when the model answers `HEARTBEAT_OK`.
- **Signals** (Temporal): a job with the schedule `on <name>` waits until `omni signal <name> [text]`, the `cronjob` tool (`action: signal`) or `POST /signal` on the gateway's HTTP channel sends that signal, then runs with the text added to its prompt. `on <name> repeat` runs on every signal.
- **Self-evolution** (Hermes, `self-evolve`): `/evolve run` or `omni evolve run` studies recent sessions and proposes new skills, skill corrections and memory entries. Nothing is applied until `/evolve apply <id>`; a corrected skill keeps its previous text as `SKILL.md.bak`.
- **Evaluations** (Langfuse): `omni eval cases.jsonl --profiles core,coder --models a,b` runs the same prompts under each variant and reports pass rate, tokens, cost and time. Cases are JSONL with `prompt` and an optional `expect` (text, `contains`, `not_contains`, `regex`, `tools`).

## Navigation, usage and small extras

- **`code-nav`** (Oh My Pi `lsp`, navigation part): `code_nav` with `outline(path)`, `definition(name)` and `references(name)`. Exact for Python (parsed with `ast`); pattern-based for other languages. Not a language server: no types, no rename.
- **Usage report** (Langfuse dashboards): `omni usage [--days N] [--html report.html]` and `/usage` add up the local traces: runs, tokens and cost per day, by model, slowest tools, your ratings.
- **Shared memory for subagents** (Letta shared blocks): with `memory` on, a `task` subagent reads the parent's core memory; it cannot change it.
- **Browser**: `wait(text?, seconds?)` until text appears. **Sandbox**: `/sandbox snapshot [name]` saves the container as an image you can start from.

## Rules

`rules` (Oh My Pi's rules and time-travelling stream rules) reads markdown files from `<agent-dir>/rules/` and, in trusted projects, `.omni/rules/`, `.pi/rules/`, `.omp/rules/`. A rule with `alwaysApply: true` is in the prompt; a rule with a `condition` (a regular expression) is not in the prompt at all and is sent to the model as a correction when its reply or a tool call's arguments match, once per session; any other rule is listed by name and read on demand. `/rules` shows them and what fired. The check runs when the model's message is complete, not mid-stream as in Oh My Pi.

The gateway also has a send-only **webhook** channel (`{"type": "webhook", "url": "$SLACK_WEBHOOK_URL", "format": "slack" | "discord" | "json"}`) for delivering scheduled-job results, and `omni doctor` prints the `/doctor` report without opening the window.

## Guard rails and conveniences

- **`budget`**: `"budget": {"session_usd": 2, "run_tool_calls": 60, "run_minutes": 20}`. At a limit the next tool call is refused and the model reports where it is; `/budget` shows the counters, `/budget extend` continues. Defaults: 80 tool calls and 30 minutes per run.
- **`github`** (Oh My Pi): a read-only `github` tool over the `gh` CLI (PRs, diffs, checks, issues, CI runs, search).
- **`workflows`**: `/review`, `/commit`, `/explain`, `/test`, `/fix`, `/catchup` as bundled prompts; your own prompt with the same name replaces one.
- **`notify`**: terminal bell and desktop notification when a run of 20 s or more finishes in the window.
- **`task`** accepts `tasks: [...]` to run up to 6 independent subagents at the same time. **`durable`** takes per-tool retry settings (`"durable": {"tools": {"fetch": {"retries": 4}}}`). **`browser`** has a `key` action.

## Shell, files and safety extras

- **`processes`** (Hermes, Letta): the `process` tool starts long-running commands in the background, then `log`, `wait` (until exit or until text appears) and `kill`; `/ps` lists them. They stop with the session.
- **`quiet-output`** (OpenClaw tokenjuice): colour codes and progress redraws are removed from shell output and runs of near-identical lines collapse to first / count / last.
- **`secrets`** (Oh My Pi): credential values from the environment, `<agent-dir>/secrets.txt` and known token shapes are replaced with `[REDACTED:NAME]` in tool results before the model or the session file sees them.
- **`file-inspect`** (Oh My Pi): `inspect` shows SQLite databases, zip / tar archives, notebooks and CSV files as text.
- **`keywords`** (Oh My Pi): `ultrathink`, `chillax`, `orchestrate`, `readonly`, plus your own in a profile's `"keywords"`.
- **`feeds`** (OpenClaw): follow RSS / Atom feeds and see only new items.
- **`board`** (Hermes kanban, OpenClaw workboard): a task board shared by every session of a project (`todo`, `doing`,
  `blocked` with a reason, `review`, `done`), kept in `<agent-dir>/board.sqlite`. Tool `board`, command `/board`.
- **`wake`** (Letta): the agent schedules its own next turn in the open conversation (`wake(in: "10m", note: ...)`),
  up to 6 hours and 5 pending. Needs the terminal window to stay open; `cronjob` covers unattended delays.
- **`mcp-audit`** (Hermes): `/mcp-audit` and the `mcp_audit` tool look up the npm / PyPI packages behind MCP servers
  in the OSV database and report known malware and vulnerabilities. Report only; nothing is blocked.
- **`structured-output`** (Browser Use): with a JSON schema in the profile (`"output_schema"`) or in
  `.omni/output-schema.json`, the agent finishes by calling `respond`; the validated value is in
  `session.structured_output` and written to `OMNI_OUTPUT_FILE` when set.
- **`advisor`** (OpenClaw): every few turns (`"advisor": {"every": 6, "model": "provider/id"}`) a short separate model
  call reviews the recent work; advice is shown and handed to the agent with your next message. `/advise` runs it now.
- **`watch-pr`** (Letta): `watch_pr` follows a pull request through `gh` and wakes the agent when checks, reviews,
  comments or its state change. Polls once a minute while the window is open.
- **`lsp`** (Oh My Pi): the `lsp` tool talks to real language servers (pyright / pylsp, typescript-language-server,
  gopls, rust-analyzer, clangd, or your own in the profile's `"lsp"`): definition, references, hover, symbols,
  workspace symbols, diagnostics (pushed or pulled), code actions (`code_actions`, `apply_action`), `format`, and
  rename (preview, or `apply: true`). Columns are correct on lines with emoji. Edits go through plan mode and
  approvals and never leave the project. `/lsp` shows what is running, and the last output of a server that died.
- **`image-gen`** (Hermes): `image_generate` saves an image into the project. Built-in providers: OpenAI
  (`OPENAI_API_KEY`) and Gemini (`GEMINI_API_KEY`); a Hermes plugin's `register_image_gen_provider` adds more.
  `/image-providers` lists them.
- **`nodes`** (OpenClaw): the `node` tool runs commands and reads / writes files on another machine that runs
  `omni node serve`. Serve HTTPS with `--cert/--key` (or `--self-signed`, which prints the openssl command) and pin
  the printed fingerprint with `omni node add NAME URL TOKEN --fingerprint sha256:..` (or `--ca FILE`). Instead of
  copying the token, start the node with `--pair` and run `omni node pair NAME URL CODE` (one-time code, 10 minutes,
  5 attempts); `--revoke CLIENT` withdraws a paired client. `/nodes` shows which ones answer and how.
- **`context-trim`** (OpenClaw): old, long tool results are shortened in what is sent to the model (the session
  file keeps everything). `"context_trim": {"keep_turns": 8, "max_chars": 1500, "step": 4}`; the boundary moves in
  steps so the provider's prompt cache keeps working.
- **`consensus`** (Hermes): the `consensus` tool asks several models the same question in parallel and returns the
  answers side by side. `"consensus": {"models": ["provider/id", ...]}`. One request per model.
- **`voice`** (Hermes, OpenClaw): `speak` (text to speech: OpenAI, or the operating system's own voice offline) and
  `transcribe` (speech to text, OpenAI). `/voices` lists providers.
  Push to talk in the terminal: `alt+v` starts and stops recording (Escape cancels) and the transcript lands in the
  message box for you to review; `/dictate [seconds]` does the same for a fixed time. Recording needs ffmpeg, sox or
  arecord on PATH, or `"voice": {"record_command": [..., "{out}"]}` in the profile.
- **`persona`** (Hermes, OpenClaw): `/persona [name|off]` switches the agent's voice and working style: `concise`,
  `teacher`, `reviewer`, `pair`, or your own in `<agent-dir>/personas/<name>.md`. `"persona": "name"` in a profile
  sets a default. Costs nothing while off.
- **`commit`** (Oh My Pi): `/commit [hint]` writes a commit message from the staged changes (or all tracked
  changes) in the repository's own style and commits when you confirm.
- **`auto-title`** (Hermes, OpenClaw): names an unnamed session after its first exchange with one tiny model call.

Outside the capability system:
- **Claude Code as a model** (`claude-cli` provider): `/model` -> `claude-cli` -> `haiku` | `sonnet` | `opus` runs the
  official, unmodified `claude` program, signed in on its own; Omni never touches its credentials. One `claude` stays
  open per conversation (`--input-format stream-json`), answers stream in as they are written, and the Claude Code
  session is saved per Omni session (`claude-cli-sessions.json`) so `--resume` continues it after a restart. Claude
  Code uses its own file/shell tools and permission rules; the active profile's other Omni tools (todo, memory,
  web_search, task, extension tools ...) are offered to it as `mcp__omni__<name>` and run inside Omni with the
  profile's gates. Pasted images are passed on, and the profile's instructions (APPEND_SYSTEM.md, `prompt_append`)
  follow Claude Code's own system prompt. Token efficiency: Claude Code compacts at `compactWindow` (200k) instead of
  near 1M, `/compact` compacts the Claude Code session itself, a cheap `scout` subagent (Haiku) takes broad searches
  and reading, Bash/MCP output is capped and subagents finish inside the turn. Usage is the last API call's (the real context size) against the context window Claude Code
  reports. Settings under `"claudeCli"`: `path`, `permissionMode`, `allowedTools`, `appendSystemPrompt`, `minimal`,
  `omniTools`, `profilePrompt`, `compactWindow`, `subagents`, `persistent`, `partialMessages`, `idleMinutes` (see src/pi/ai/claude_cli.py). Whether a Claude
  subscription may be used this way is the user's call under Anthropic's terms; a Console API key avoids it.
- **Web interface** (Hermes dashboard, OpenClaw control UI): `omni web` opens the agent in a browser tab on this
  machine: streamed answers, folded tool calls, slash commands, pickers and confirmations as dialogs. The address
  carries a random access key; one page, no external resources. The header lists this folder's sessions (switch or
  start a new one) and the models you are signed in to; images can be pasted or dropped into the message box.
- **Batch runs** (Hermes batch runner): `omni batch prompts.jsonl [--parallel N] [--resume]` answers many prompts
  without a window, one fresh session each, and writes one result line per prompt.
- **`omni update`**: fast-forwards the git checkout Omni runs from; refuses with local changes.
- **MCP server mode** (Hermes, OpenClaw): `omni mcp serve` makes Omni a Model Context Protocol server over stdio, so
  another agent or editor can call it as a tool (`omni_agent`, `omni_status`; `--expose agent,tools` also offers
  Omni's own tools). `omni mcp serve --print-config` prints the snippet for the client's configuration.
- **Editor integration** (Hermes ACP adapter): `omni acp` speaks the Agent Client Protocol over stdio for editors
  such as Zed; `omni acp --print-config` prints the editor settings snippet.
- **Model failover** (OpenClaw, Hermes): `"fallbackModels": ["provider/id", ...]` in a profile or in settings. When a
  request fails for good (after retries), the next model in the list that you are signed in to takes over for that
  request; your chosen model stays selected.
- **Agent file** (Letta): `omni agent export [FILE]` packs memory, the archive, custom profiles, skills, the
  capability overlay, scheduled jobs, key bindings, the task board, instruction files (AGENTS.md ...), prompt
  templates, personas, themes and a safe subset of settings into one `.omni-agent` file;
  `omni agent import FILE [--replace] [--dry-run] [--profile NAME] [--map-path OLD=NEW]` and
  `omni agent inspect FILE` read it. Credential files, files holding credential-shaped values, and session
  transcripts are never included.
- **OpenClaw provider plugins**: with `openclaw-plugins` on, model providers a plugin declares in its manifest
  (`modelCatalog.providers`, OpenAI-compatible, Responses, Anthropic or Google wire formats) appear in `/model`; the
  key comes from the environment variable the manifest names. The plugin's own code is not run for this.
- **More commands** (Oh My Pi): `/context` (what fills the window), `/tools`, `/retry`, `/btw <question>` (side
  question, not added to history), `/handoff` (summarise and continue in a fresh session), `/loop <n> <prompt>`.
- **`keybindings.json`** (Pi): `<agent-dir>/keybindings.json` reassigns keys using Pi's action names
  (`"app.model.select": "ctrl+k"`), plus `"/command": "key"`. `/hotkeys` shows the result.
- **Gateway channels**: `slack` and `discord` (polling the HTTP APIs, no extra library) next to telegram, http and
  webhook; Hermes platform plugins run unmodified as `"type": "hermes:<name>"` channels through a stand-in for
  Hermes' `gateway` package (text only; ntfy, IRC, Mattermost, SMS and LINE should load, adapters that import more of
  Hermes report what they miss); any `<agent-dir>/channels/*.py` can add a channel type (the slot for Hermes platform / OpenClaw channel
  plugins, whose own adapter classes are not loaded as they are).
- `/diff [staged|all]` (with `workflows`) shows the working-tree changes. `"browser": {"allowed_domains": ["*.example.com"]}` limits where the browser may go.

## Startup time and health

- The window opens as soon as the session, model and built-in tools are ready (about half a second); extensions, plugin hosts and MCP load in the background. A message sent meanwhile runs as soon as they are in.
- Compiled TypeScript for extensions is cached on disk (`OMNI_TS_CACHE=0` turns it off).
- `/extensions slow` ranks extensions by load time and by time spent in their event handlers.
- `/doctor` shows sign-ins, modules, extension failures, Hermes plugins, hooks, MCP and recent warnings on one screen.

## Keeping context small

- `core` adds nothing beyond Pi's prompt and four tool schemas.
- Each module states its cost; `/capabilities` sums them.
- `memory` is hard-capped (3,575 characters total) and snapshotted per session, so the provider's prompt cache stays valid.
- `fetch` pages its output; `task` returns at most 12,000 characters of report and keeps the subagent's tool output out of the parent.
- `skills_budget_chars` shortens skill descriptions in the listing when a shared library gets large; skill bodies are read on demand.
- MCP tools can be deferred behind `tool_search` (existing behaviour, see `PI_PROFILE.md`).

## Writing a capability

```python
# src/pi/caps/hello.py
from ..tools.base import ToolDef, text_result
from . import Capability

def _tools(session):
    return {"hello": ToolDef(name="hello", label="Hello", description="Say hello.",
                             parameters={"type": "object", "properties": {}},
                             execute=lambda _id, p, signal=None, on_update=None, ctx=None: text_result("hello"))}

CAPABILITIES = [Capability("hello", "Hello", "Example module.", tools=_tools)]
```

Add `"hello"` to `_BUILTIN_MODULES` in `src/pi/caps/__init__.py` (or call `caps.register(...)` from your own
Python). A capability may provide `tools`, a `prompt` section, `skill_roots`, a `skill_filter`, and an `available`
check, `commands`, an `after_tool` and `on_prompt` hook, an `unload`, a `gate` (block a tool call with a reason; plan mode uses it) and a `live_prompt` (re-read every request); a module that raises while loading is reported in `/capabilities` and skipped.

## Wave 1 & Wave 2 Harness Integrations

Additional built-in capabilities added beyond the initial table above (76 total across `_BUILTIN_MODULES`; inspect live groupings with `omni capabilities --by-harness`):

| id | Origin | Summary |
|---|---|---|
| `opencode-compat` | OpenCode | JSONC config loader (`opencode.json[c]`), glob permissions + `external_directory` + `doom_loop`, `apply_patch`, `batch`, built-in auto-formatters, `.opencode/` agent discovery, plan allowlist |
| `opencode-snapshot` | OpenCode | Git-independent shadow workspace snapshots (`/undo`, `/redo`, `/init`) |
| `prompt-registry` | Langfuse | Versioned prompt registry (`create`, `compile`, `diff`, environment labels, remote Langfuse sync) alongside Langfuse v4 OTLP/HTTP tracing, `child_span`, multi-tier pricing, LLM-judge evals, and HTML waterfall dashboard (`usage.py`) |
| `model-roles` | Oh My Pi | 16 typed model role assignments (`/fast`, `/slow`, `/modelpreset`, `@role` syntax) |
| `omp-tools` | Oh My Pi | `think`, `security_scan`, and stateful Python/JS execution kernel extensions (`code_exec`) |
| `mnemopi` | Oh My Pi | Local episodic vector memory store with recall/ingest commands |
| `skill-curator` | Hermes | Automated skill extraction, deduplication, and quality scoring over session logs |
| `toolsets` | Hermes | Composable named toolsets with dynamic enable/disable and profile inheritance |
| `repo-map` | Aider | Compact AST/regex structural symbol map (`repo_map` tool & `/map`) ranked by relevance and token budget |
| `auto-verify` | Aider | Post-edit lint/test verification loop (`after_tool` + `/verify`) |
| `worktree` | Claude Code, Codex | Isolated git worktree lifecycle management (`worktree` tool, `/worktree`, and `task(isolation="worktree")`) |
| `console-bridge` | Pi web-ui, OpenClaw | Bidirectional HTTP/SSE/RFC-6455 WebSocket Console Bridge (`console_bridge.py`, `gui_panel`, `/bridge`, `/web`) connecting terminal sessions to Antigravity Web Studio & custom external GUIs |

Plus engine/protocol upgrades across core subsystems:
- **Pi & Studio**: optional `powershell` tool (`tools/powershell.py`), pluggable `*Operations` interfaces & `LocalOperations` (`tools/operations.py`), full lifecycle events & `resources_discover`, `omni import`, Antigravity-style single-page Web Studio (`omni web`, `omni ui`, `/web`, `omni web --attach`) + separate Node extension `plugins/pi/omni-bridge`, and bundled reference skills `skills/skill-generator` & `skills/mcp-generator`.
- **Universal Plugin & Skill Installer**: `omni install`, `omni plugin install|list|remove|marketplace add|list|remove`, and `omni skill install|list|remove` (`universal_installer.py`) auto-detect and install Claude Code plugins/marketplaces, OpenCode plugins, OpenClaw plugins, Hermes plugins, multi-skill repos, and Pi packages from npm, git, `github:owner/repo`, or local paths.
- **Claude Code Deep Parity**: all 11 hook events (`PostToolUseFailure`, `PreCompact`, `SessionEnd`, `SubagentStop`, `Notification`, `PermissionRequest`, etc.), `CLAUDE.local.md`, `${CLAUDE_PLUGIN_ROOT}` expansion in `.mcp.json`, and `allowed-tools` / inline `` !`cmd` `` command expansion.
- **OpenClaw**: deep `api.runtime` proxy, 18 `register*` handlers, 43 lifecycle hooks, SQLite durable ingress queue & routing bindings, WebSocket control plane & reverse-WS nodes, `command-dispatch` skills, `SOUL.md`/`IDENTITY.md` injection, diagnostic `omni trajectory`.
- **Hermes**: 46/46 `VALID_HOOKS` + middleware + `PluginContext`, SQLite FTS5 `session_search`, iterative DSPy/GEPA self-evolution + rubric judge (`evolve.py`), turn-level `/moa`, extended ACP/MCP servers.
- **Temporal**: `durable_engine.py` typed event history, `RetryPolicy`, heartbeats/timeouts, targeted signals/queries/validated updates, durable timers, cancellation scopes + `shielded()`, `ContinueAsNew`, `patched()`, OS cross-process scheduler lock, 6 overlap policies + backfill/jitter/timezone, optional `temporalio` backend (`temporal_backend.py`).
- **Daytona**: `sandbox_backends.py` with `LocalContainerBackend` (hardened flags), `WorktreeBackend`, `DaytonaApiBackend`, declarative `Image` builder, `SnapshotRegistry`, `VolumeService`, CIDR/domain `NetworkPolicy` + `EgressProxyServer`, and `SandboxFS`/`SandboxGit`/`SandboxProcess`/`CodeInterpreter`/`SandboxLSP`.

Key CLI entry points: `omni web [--attach]`, `omni ui`, `omni bridge`, `omni plugin ...`, `omni skill ...`, `omni install`, `omni parity [--markdown]`, `omni serve` / `omni attach`, `omni profile compose`, `omni toggle <id> --profile NAME`, `omni capabilities --by-harness`, `omni node connect|discover`, `omni trajectory`, `omni import <source>`, `omni eval compare`.

## Live parity across the eight harnesses

`python -m src.pi.parity --markdown` verifies **46/46 (100.0%)** checks across all 8 harnesses (76 built-in capabilities, 42 built-in + 66 capability slash commands, 7 core tools + optional `powershell`, 10 profiles):

| Harness | Live Checks | Highlights |
|---|---:|---|
| **Pi** | 7/7 (100.0%) | Core loop, 7+`powershell` tools, `*Operations`, JSONL v3 tree, TUI, Node ESM extension host, MCP + codemode + `tool_search`, packages, OAuth, RPC/Print/JSON modes |
| **Oh My Pi** | 6/6 (100.0%) | 20 core + 3 Wave-2 modules (`model-roles`, `omp-tools`, `mnemopi`), ExtensionAPI/UI/25-event OMP delta, `hashline` (`N*`), `snapcompact`, mid-stream TTSR, Sixel images, foreign importers |
| **OpenClaw** | 7/7 (100.0%) | 10 feature modules + `openclaw-plugins`, deep runtime proxy, `openclaw-sdk.mjs`, 18 `register*` APIs, 43 hooks, SQLite gateway + channels, nodes, `trajectory` |
| **OpenCode** | 6/6 (100.0%) | `opencode-compat` + `opencode-snapshot`, JSONC config merge, permissions/`doom_loop`/`apply_patch`/`batch`/5 formatters, `OpenCodeServer` (`omni serve`/`attach`), 9 JS/TS hooks, `opencode` profile |
| **Hermes** | 5/5 (100.0%) | 12 core + 2 Wave-2 modules (`skill-curator`, `toolsets`), 46/46 `SUPPORTED_HOOKS`, platform bridge, GEPA `evolve.py`, `/moa`, FTS5 `session_search`, ACP/MCP servers |
| **Temporal** | 5/5 (100.0%) | `durable` + `scheduler` + `budget`, `LocalDurableEngine` + `TemporalBackend`, signals/queries/updates/timers/scopes/`ContinueAsNew`/`patched`, 6 scheduler overlap policies + backfill/timezone |
| **Daytona** | 5/5 (100.0%) | `sandbox` + `LocalContainer`/`Worktree`/`DaytonaApi` backends, `Image`/`SnapshotRegistry`/`VolumeService`, `NetworkPolicy` + egress proxy, FS/Git/Process/CodeInterpreter/LSP |
| **Langfuse** | 5/5 (100.0%) | `tracing` + `prompt-registry`, v4 OTLP/HTTP + `child_span` + media + Score Configs, `prompts_registry`, datasets + `llm_judge` + `compare_runs`, multi-tier pricing & interactive HTML waterfall |

Beyond the eight: shell hooks and named agents follow Claude Code's formats, so its hook scripts and `.claude/agents` files can be reused.

## Claude Code live control and model groups

- **Live control (claude-cli backend):** Claude Code gets the `mcp__omni__omni_status`, `omni_command` and `omni_task` tools. Turn them off with `claudeCli.controlTools: false`.
  - Every command Claude runs is shown in the chat as `⚙ Claude ran …`.
  - Model and permission-mode changes apply right away through control requests, with no restart. A permission-mode change asks the user first.
  - `/new`, `/resume`, `/quit`, `/fork`, `/tree`, `/login`, `/logout` and `/clear` are refused.
  - `/reload`, `/profile` and `/compact` run after the current reply.
  - Extra folders from `/add-dir` are passed as `--add-dir`.
- **Resume restores settings:** each conversation records its profile, Claude permission mode, minimal mode and extra folders in an `omni-settings` entry, and restores them on `/resume`. Turn this off with `restoreSettingsOnResume: false`.
- **Model groups:** `/group_models [list|show|create|add|remove|rename|delete] <name> [provider/model ...]`, or run it with no arguments for the picker.
  - Groups are stored in `~/.pi/agent/model-groups.json`.
  - When groups exist, `/model` lists them first, followed by `All providers…`. `/model --all` skips the groups.
  - `group:<name>` works anywhere a model is chosen (task `model`, roles) and picks the group's signed-in models in turn.
