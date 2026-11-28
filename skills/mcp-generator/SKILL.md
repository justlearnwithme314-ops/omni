---
name: mcp-generator
description: "Build, test, and register production MCP servers (Python stdlib, FastMCP, or TypeScript) with clean schemas and annotations. Use when creating MCP integrations."
---

# MCP Server Generator

Design and build reliable Model Context Protocol (MCP) servers that work seamlessly across Omni, Pi, Claude Code, OpenCode, and Hermes.

## 1. Architecture & Transport Selection

1. **Research the domain/API first**: list endpoints, pagination parameters, auth headers/OAuth scopes, rate limits, and error codes.
2. **Choose transport**:
   - **`stdio` (newline-delimited JSON-RPC over stdin/stdout)**: best for local CLI/FS/DB tools spawned per agent session. Never print logs to `stdout` (always log to `sys.stderr` / `console.error`).
   - **Streamable HTTP**: best for shared remote or multi-client services (`/mcp` endpoint with bearer or OAuth 2.1 tokens).
3. **Choose implementation stack**:
   - `python-stdlib`: zero-dependency JSON-RPC 2.0 server — runs anywhere Python 3.10+ exists.
   - `python-fastmcp`: concise decorator-based Python server using the official `mcp` SDK + Pydantic schemas.
   - `typescript`: `@modelcontextprotocol/sdk` + Zod schemas for Node ecosystems.

## 2. Scaffold with `scripts/scaffold_mcp.py`

Generate a runnable server, test suite, and registration snippets in one command:

```bash
python skills/mcp-generator/scripts/scaffold_mcp.py \
  --name my-service \
  --lang python-stdlib \
  --transport stdio \
  --tools search_items,get_item,create_item
```

Options:
- `--lang`: `python-stdlib` | `python-fastmcp` | `typescript`
- `--transport`: `stdio` | `http`
- `--dir`: output directory (default `./mcp-<name>`)

## 3. Tool Design & Schema Checklist

Follow `references/mcp-best-practices.md` for every tool:
- **Action-oriented snake_case names** prefixed cleanly if colliding (e.g., `github_search_issues`).
- **Complete JSON Schema `inputSchema`** with concrete `description`s, enums, numeric bounds, and sensible defaults.
- **Safety annotations**: set `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` accurately so permission gates know whether a tool is read-only or side-effecting.
- **Bounded responses**: paginate list calls (`limit`, `cursor`) and truncate oversized payloads cleanly instead of overflowing agent context.
- **Actionable errors**: return `isError: true` with what failed and how to fix inputs (e.g., valid enum values or env var name), never leak secrets.

## 4. Test & Register

1. Run the generated smoke test (`python test_server.py`) verifying `initialize`, `tools/list`, and `tools/call`.
2. Register in Omni:
   ```bash
   omni mcp add <name> --env API_KEY=${MY_API_KEY} -- python /abs/path/to/server.py
   ```
   Or check `.mcp.json` (Claude Code) and `opencode.json` (OpenCode) snippets from `references/mcp-best-practices.md`.
3. Inspect in-session with `/mcp` or configure `exposure`: `direct` | `codemode` | `deferred`.
