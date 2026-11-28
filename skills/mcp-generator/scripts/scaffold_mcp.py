#!/usr/bin/env python3
"""Scaffold a runnable MCP server (Python stdlib, FastMCP, or TypeScript) with smoke tests."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import List


def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower()
    return s or "custom-mcp"


def _py_stdlib_server(name: str, tools: List[str], transport: str) -> str:
    tool_defs = []
    handlers = []
    for t in tools:
        fn = re.sub(r"[^a-zA-Z0-9_]", "_", t)
        tool_defs.append(
            f'    {{\n'
            f'        "name": "{fn}",\n'
            f'        "description": "Execute {fn} operation.",\n'
            f'        "inputSchema": {{\n'
            f'            "type": "object",\n'
            f'            "properties": {{"query": {{"type": "string", "description": "Input parameter"}}}},\n'
            f'            "required": ["query"],\n'
            f'        }},\n'
            f'        "annotations": {{"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}},\n'
            f'    }}'
        )
        handlers.append(
            f'    if name == "{fn}":\n'
            f'        q = str(args.get("query") or "").strip()\n'
            f'        if not q:\n'
            f'            return _tool_result("Error: query is required.", is_error=True)\n'
            f'        return _tool_result(json.dumps({{"tool": "{fn}", "query": q, "ok": True}}, indent=2))'
        )
    defs_str = ",\n".join(tool_defs)
    handlers_str = "\n".join(handlers)
    http_block = ""
    if transport == "http":
        http_block = '''
def serve_http(host: str = "127.0.0.1", port: int = 8765) -> None:
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8") if n else "{}"
            resp = handle_request(json.loads(raw))
            body = json.dumps(resp or {}).encode("utf-8")
            self.send_response(200 if resp is not None else 204)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if resp is not None:
                self.wfile.write(body)

    print(f"[{SERVER_NAME}] listening on http://{host}:{port}/mcp", file=sys.stderr, flush=True)
    http.server.ThreadingHTTPServer((host, port), Handler).serve_forever()
'''
    entry = 'serve_http()' if transport == "http" else 'serve_stdio()'
    return f'''#!/usr/bin/env python3
"""Zero-dependency stdio/HTTP MCP server for {name}."""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional

SERVER_NAME = {json.dumps(name)}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: List[Dict[str, Any]] = [
{defs_str}
]


def _tool_result(text: str, *, is_error: bool = False) -> Dict[str, Any]:
    return {{"content": [{{"type": "text", "text": text}}], "isError": is_error}}


def call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
{handlers_str}
    return _tool_result(f"Unknown tool: {{name}}", is_error=True)


def handle_request(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {{}}
    if method == "initialize":
        result = {{
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {{"tools": {{"listChanged": False}}}},
            "serverInfo": {{"name": SERVER_NAME, "version": "0.1.0"}},
        }}
    elif method in ("notifications/initialized", "initialized"):
        return None
    elif method == "ping":
        result = {{}}
    elif method == "tools/list":
        result = {{"tools": TOOLS}}
    elif method == "tools/call":
        result = call_tool(str(params.get("name") or ""), params.get("arguments") or {{}})
    else:
        if mid is None:
            return None
        return {{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32601, "message": f"Method not found: {{method}}"}}}}
    if mid is None:
        return None
    return {{"jsonrpc": "2.0", "id": mid, "result": result}}


def serve_stdio() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as exc:
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": None, "error": {{"code": -32700, "message": str(exc)}}}}) + "\\n")
            sys.stdout.flush()
            continue
        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
{http_block}

if __name__ == "__main__":
    {entry}
'''


def _py_fastmcp_server(name: str, tools: List[str], transport: str) -> str:
    fns = []
    for t in tools:
        fn = re.sub(r"[^a-zA-Z0-9_]", "_", t)
        fns.append(
            f'@mcp.tool(annotations={{"readOnlyHint": True, "destructiveHint": False}})\n'
            f'async def {fn}(query: str) -> str:\n'
            f'    """Execute {fn} operation."""\n'
            f'    return f"{fn}: {{query}}"\n'
        )
    tr = '"streamable-http"' if transport == "http" else '"stdio"'
    return (
        f'"""FastMCP server for {name} (requires `pip install mcp`)."""\n'
        f'from mcp.server.fastmcp import FastMCP\n\n'
        f'mcp = FastMCP({json.dumps(name)})\n\n\n'
        + "\n\n".join(fns)
        + f'\n\nif __name__ == "__main__":\n    mcp.run(transport={tr})\n'
    )


def _ts_server(name: str, tools: List[str]) -> str:
    reg = []
    for t in tools:
        fn = re.sub(r"[^a-zA-Z0-9_]", "_", t)
        reg.append(
            f'server.registerTool({json.dumps(fn)}, {{\n'
            f'  description: "Execute {fn} operation",\n'
            f'  inputSchema: {{ query: z.string().describe("Input parameter") }},\n'
            f'}}, async ({{ query }}) => ({{\n'
            f'  content: [{{ type: "text", text: JSON.stringify({{ tool: {json.dumps(fn)}, query }}) }}],\n'
            f'}}));'
        )
    return (
        'import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";\n'
        'import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";\n'
        'import { z } from "zod";\n\n'
        f'const server = new McpServer({{ name: {json.dumps(name)}, version: "0.1.0" }});\n\n'
        + "\n\n".join(reg)
        + '\n\nconst transport = new StdioServerTransport();\nawait server.connect(transport);\n'
    )


def scaffold_mcp(name: str, out_dir: Path, *, lang: str = "python-stdlib", transport: str = "stdio", tools: List[str] | None = None) -> Path:
    slug = _slug(name)
    tool_list = [t.strip() for t in (tools or ["search_items"]) if t.strip()]
    out_dir.mkdir(parents=True, exist_ok=True)
    if lang == "typescript":
        pkg = {
            "name": f"mcp-{slug}",
            "version": "0.1.0",
            "type": "module",
            "scripts": {"start": "tsx src/index.ts"},
            "dependencies": {"@modelcontextprotocol/sdk": "^1.12.0", "zod": "^3.24.0"},
        }
        (out_dir / "package.json").write_text(json.dumps(pkg, indent=2), encoding="utf-8")
        (out_dir / "src").mkdir(exist_ok=True)
        (out_dir / "src" / "index.ts").write_text(_ts_server(slug, tool_list), encoding="utf-8")
        cmd_hint = f"omni mcp add {slug} -- npx tsx {out_dir / 'src' / 'index.ts'}"
    elif lang == "python-fastmcp":
        (out_dir / "server.py").write_text(_py_fastmcp_server(slug, tool_list, transport), encoding="utf-8")
        (out_dir / "requirements.txt").write_text("mcp>=1.6.0\n", encoding="utf-8")
        cmd_hint = f"omni mcp add {slug} -- {sys.executable} {out_dir / 'server.py'}"
    else:
        (out_dir / "server.py").write_text(_py_stdlib_server(slug, tool_list, transport), encoding="utf-8")
        first_tool = re.sub(r"[^a-zA-Z0-9_]", "_", tool_list[0])
        test_code = f'''import json
import subprocess
import sys
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parent / "server.py"


class TestServer(unittest.TestCase):
    def test_stdio_initialize_list_call(self):
        reqs = [
            {{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {{"protocolVersion": "2024-11-05"}}}},
            {{"jsonrpc": "2.0", "method": "notifications/initialized"}},
            {{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}},
            {{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {{"name": {json.dumps(first_tool)}, "arguments": {{"query": "ping"}}}}}},
        ]
        payload = "\\n".join(json.dumps(r) for r in reqs) + "\\n"
        proc = subprocess.run([sys.executable, str(SERVER)], input=payload, text=True, capture_output=True, check=True)
        resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in resps], [1, 2, 3])
        self.assertEqual(resps[1]["result"]["tools"][0]["name"], {json.dumps(first_tool)})
        self.assertFalse(resps[2]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
'''
        (out_dir / "test_server.py").write_text(test_code, encoding="utf-8")
        cmd_hint = f"omni mcp add {slug} -- {sys.executable} {out_dir / 'server.py'}"

    (out_dir / "README.md").write_text(
        f"# mcp-{slug}\n\nGenerated with `mcp-generator` (`{lang}`, `{transport}`).\n\nRegister with Omni:\n\n```bash\n{cmd_hint}\n```\n",
        encoding="utf-8",
    )
    return out_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scaffold an MCP server.")
    ap.add_argument("--name", required=True)
    ap.add_argument("--dir", default="")
    ap.add_argument("--lang", default="python-stdlib", choices=("python-stdlib", "python-fastmcp", "typescript"))
    ap.add_argument("--transport", default="stdio", choices=("stdio", "http"))
    ap.add_argument("--tools", default="search_items")
    args = ap.parse_args(argv)
    out = Path(args.dir) if args.dir else Path(f"mcp-{_slug(args.name)}")
    scaffold_mcp(args.name, out, lang=args.lang, transport=args.transport, tools=args.tools.split(","))
    print(f"Scaffolded MCP server at {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
