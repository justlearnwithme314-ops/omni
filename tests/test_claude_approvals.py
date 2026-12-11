"""Claude Code's permission questions answered in Omni's window (--permission-prompt-tool). Offline."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi.ai import claude_approval_mcp as mcp, claude_cli  # noqa: E402

SCRIPT = ROOT / "src" / "pi" / "ai" / "claude_approval_mcp.py"


class TestMcpServer(unittest.TestCase):
    def test_protocol(self):
        init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["approve"])
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"], -32601)
        with mock.patch.dict(os.environ, {"OMNI_APPROVAL_URL": ""}):
            other = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "other"}})
        self.assertTrue(other["result"]["isError"])                                  # Omni's tools need Omni
        bad = mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {}})
        self.assertEqual(bad["error"]["code"], -32602)

    def test_without_omni_it_denies(self):
        with mock.patch.dict(os.environ, {"OMNI_APPROVAL_URL": ""}):
            r = mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                            "params": {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "ls"}}}})
        self.assertEqual(json.loads(r["result"]["content"][0]["text"])["behavior"], "deny")

    def test_round_trip_through_omni(self):
        asked = []

        def approver(tool, tool_input):
            asked.append((tool, tool_input))
            return {"behavior": "allow"} if tool_input.get("command") == "make" else {"behavior": "deny", "message": "no"}
        args = claude_cli.approval_args("TOKEN-1")
        claude_cli._approval_server.approvers["TOKEN-1"] = approver
        self.addCleanup(claude_cli._approval_server.approvers.pop, "TOKEN-1", None)
        cfg = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["omni"]
        self.assertEqual(args[args.index("--permission-prompt-tool") + 1], "mcp__omni__approve")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "host")
        self.assertTrue(Path(cfg["args"][0]).samefile(SCRIPT))
        with mock.patch.dict(os.environ, cfg["env"]):
            allow = mcp.ask_omni({"tool_name": "Bash", "input": {"command": "make"}})
            deny = mcp.ask_omni({"tool_name": "Bash", "input": {"command": "rm -rf /"}})
        self.assertEqual(allow, {"behavior": "allow", "updatedInput": {"command": "make"}})      # the input goes back unchanged
        self.assertEqual(deny, {"behavior": "deny", "message": "no"})
        self.assertEqual(asked[0], ("Bash", {"command": "make"}))
        with mock.patch.dict(os.environ, {**cfg["env"], "OMNI_APPROVAL_TOKEN": "wrong"}):
            self.assertEqual(mcp.ask_omni({"tool_name": "Bash", "input": {}})["behavior"], "deny")

    def test_the_script_speaks_stdio(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        out = subprocess.run([sys.executable, str(SCRIPT)], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                             capture_output=True, text=True, timeout=30).stdout
        replies = [json.loads(line) for line in out.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2])


class TestOmniToolsForClaude(CapCase):
    def test_round_trip_through_the_mcp_script(self):
        from src.pi.agent import _ClaudeToolBridge
        from src.pi.tools.base import ToolDef
        s = self.session(profile="tcoder")
        seen = []

        def run(_id, params, _signal, _update, _ctx):
            seen.append(params)
            return {"content": [{"type": "text", "text": f"echo: {params.get('text')}"}]}
        echo = ToolDef(name="echo", label="echo", description="Echo text back.",
                       parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                       execute=run)
        s.claude_bridged_tools = lambda: [echo]
        args = claude_cli.approval_args("TOKEN-T", ask=False)
        self.assertNotIn("--permission-prompt-tool", args)
        claude_cli._approval_server.bridges["TOKEN-T"] = _ClaudeToolBridge(s)
        self.addCleanup(claude_cli._approval_server.forget, "TOKEN-T")
        env = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["omni"]["env"]
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "hi"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "echo", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read", "arguments": {"path": "x"}}}]
        proc = subprocess.Popen([sys.executable, str(SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                env={**os.environ, **env})
        for m in msgs:                                                   # calls answer on their own threads
            proc.stdin.write(json.dumps(m) + "\n")
        proc.stdin.flush()
        replies = {}
        while len(replies) < 5:
            r = json.loads(proc.stdout.readline())
            replies[r["id"]] = r
        proc.stdin.close()
        proc.wait(timeout=30)
        proc.stdout.close()
        tools = replies[2]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["approve", "echo"])
        self.assertEqual(tools[1]["inputSchema"]["required"], ["text"])
        self.assertEqual(replies[3]["result"], {"content": [{"type": "text", "text": "echo: hi"}], "isError": False})
        self.assertTrue(replies[4]["result"]["isError"])                    # Omni's own validation ran
        self.assertIn("missing", replies[4]["result"]["content"][0]["text"])
        self.assertTrue(replies[5]["result"]["isError"])                    # only the offered tools
        self.assertEqual(seen, [{"text": "hi"}])


class TestAskingInOmni(CapCase):
    def test_choices_and_session_memory(self):
        s = self.session(profile="tcoder")
        answers = []

        class UI:
            has_ui = True

            def ext_select(self, title="", options=None, **_):
                answers.append(title)
                return options[pick[0]]
        pick = [0]
        s.ui = UI()
        self.assertEqual(s._claude_approve("Bash", {"command": "make test"}), {"behavior": "allow"})
        self.assertEqual(answers[-1], "Claude Code wants to use Bash: make test")
        pick[0] = 2
        self.assertEqual(s._claude_approve("Bash", {"command": "rm x"})["behavior"], "deny")
        pick[0] = 1
        self.assertEqual(s._claude_approve("Write", {"file_path": "a.txt"}), {"behavior": "allow"})
        n = len(answers)
        self.assertEqual(s._claude_approve("Write", {"file_path": "b.txt"}), {"behavior": "allow"})   # remembered
        self.assertEqual(len(answers), n)
        s.ui.ext_select = lambda **_: None                                                  # window closed / cancelled
        self.assertEqual(s._claude_approve("Bash", {"command": "ls"})["behavior"], "deny")

    def test_only_offered_when_there_is_a_window(self):
        captured = {}
        s = self.session(profile="tcoder", model="claude-cli/haiku")
        with mock.patch("src.pi.agent.ai_stream", side_effect=lambda m, c, o: (captured.update(o), iter(()))[1]):
            s.prompt("hi")
        self.assertNotIn("claudeApprover", captured)                                      # headless: no one to ask
        s.ui = type("UI", (), {"has_ui": True, "__getattr__": lambda self, n: (lambda *a, **k: None)})()
        with mock.patch("src.pi.agent.ai_stream", side_effect=lambda m, c, o: (captured.update(o), iter(()))[1]):
            s.prompt("hi again")
        self.assertTrue(callable(captured.get("claudeApprover")))


if __name__ == "__main__":
    unittest.main()
