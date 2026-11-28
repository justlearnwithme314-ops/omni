# omni-bridge Extension

Separate Pi/Node extension bridging live Omni console events and custom GUI widgets to external apps (Antigravity Web Studio, Electron/Tauri dashboards, VS Code webviews, or custom webhook listeners).

## Environment Variables

- `OMNI_BRIDGE_URL`: Base URL of an active `ConsoleBridgeServer` (e.g. `http://127.0.0.1:8787`)
- `OMNI_BRIDGE_TOKEN`: Access token (`?k=` / `X-Omni-Key`)
- `OMNI_EXTERNAL_GUI_URL`: Optional HTTP endpoint to receive live `tool_execution_end`, `turn_end`, `agent_end`, and `panel_update` JSON events

## External Custom GUI Protocol

1. Discover active bridges in `~/.pi/agent/bridges/<pid>.json` (or `omni bridge list`).
2. Connect a WebSocket to `ws://127.0.0.1:<port>/ws?k=<token>` or SSE to `/api/bridge/events?k=<token>`.
3. Send JSON-RPC methods over WebSocket:
   - `prompt`, `command`, `abort`, `answer`
   - `state`, `register_panel`, `unregister_panel`, `panel_action`
   - `toggle_capability`, `switch_model`, `switch_profile`
