# Skill Frontmatter & Layout Matrix Across Harnesses

| Field | Omni / Pi | Claude Code | OpenClaw | Hermes | OpenCode |
|---|---|---|---|---|---|
| `name` | Required, kebab-case (`<=64`) | Required | Required | Required | Required |
| `description` | Required (`<=1024` chars) | Required | Required | Required | Required |
| `platforms` | Honored by `skills-universal` | Ignored | Ignored | `[macos, linux, windows]` | Ignored |
| `metadata.openclaw` | Gating (`os`, `requires.bins`, `anyBins`, `env`, `config`, `always`, `install`) | Ignored | Required for gating | Ignored | Ignored |
| `user-invocable` | Controls `/` command visibility | Ignored | Boolean | Ignored | Ignored |
| `command-dispatch` | `"tool"` + `command-tool` + `arg-mode` | Ignored | Dispatches directly to tool | Ignored | Ignored |
| `disable-model-invocation` | Hides skill from system prompt | Supported | Ignored | Ignored | Supported |
| `allowed-tools` | Honored in command notes | Supported | Ignored | Ignored | Permissions |

## Discovery Directories Checked by Omni

- Core Pi: `<agent-dir>/skills/`, `~/.agents/skills/`, trusted `<cwd>/.pi/skills/`, trusted `<cwd>/.agents/skills/`
- Universal (`skills-universal` enabled): `~/.claude/skills/`, `~/.hermes/skills/`, `~/.openclaw/skills/`, `~/.openclaw/workspace/skills/`, `~/.omp/agent/skills/`, `~/.codex/skills/`, `~/.config/opencode/skills/`, `~/.cursor/skills/`, plus trusted project equivalents and bundled `<repo>/skills/`
