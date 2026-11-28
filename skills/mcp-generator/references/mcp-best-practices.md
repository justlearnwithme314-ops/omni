# MCP Server Best Practices & Config Matrix

## Tool Quality Checklist

1. **Tool Names**: `service_action` in `snake_case` (e.g. `linear_list_issues`). Avoid generic `search` or `get`.
2. **Input Schemas**: Set `"additionalProperties": false` where strict, provide descriptions on every property, and declare bounds (`minimum`, `maximum`, `default`).
3. **Annotations**:
   - `readOnlyHint: true` for read/query tools
   - `destructiveHint: true` for deletes/mutations
   - `idempotentHint: true` for safe retries
   - `openWorldHint: true` for external internet/API calls
4. **Stdout Hygiene (`stdio`)**: Never write debug logs to stdout; stdout is reserved strictly for JSON-RPC 2.0 newline-delimited frames. Write diagnostics to stderr.

## Harness Registration Snippets

### Omni / Pi (`<agent-dir>/mcp.json` or `.mcp.json`)

```json
{
  "mcpServers": {
    "my-service": {
      "command": "python",
      "args": ["/abs/path/to/server.py"],
      "env": { "API_KEY": "${MY_SERVICE_API_KEY}" },
      "exposure": "direct"
    }
  }
}
```

### Claude Code (`.mcp.json`)

```json
{
  "mcpServers": {
    "my-service": {
      "command": "python",
      "args": ["${CLAUDE_PLUGIN_ROOT}/server.py"]
    }
  }
}
```

### OpenCode (`opencode.json`)

```jsonc
{
  "mcp": {
    "my-service": {
      "type": "local",
      "command": ["python", "/abs/path/to/server.py"],
      "environment": { "API_KEY": "{env:MY_SERVICE_API_KEY}" }
    }
  }
}
```
