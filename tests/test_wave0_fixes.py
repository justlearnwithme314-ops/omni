"""Regression tests for Wave 0 critical bug fixes and stabilization. Offline."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import caps as capmod  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import plan as plancap, polish  # noqa: E402
from src.pi.command_sources import CommandSources  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.profiles import describe_profile  # noqa: E402


class TestWave0Fixes(CapCase):
    def test_tui_command_sources_include_capability_commands(self):
        s = self.session(capabilities=["budget", "tracing", "board", "persona"])
        cs = CommandSources(s)
        names = {e.name for e in cs.entries()}
        for expected in ("budget", "trace", "rate", "board", "persona"):
            self.assertIn(expected, names)
            res = cs.resolve(f"/{expected}")
            self.assertTrue(res.candidates, f"/{expected} should resolve")
            self.assertEqual(res.entry.kind, "omni")
        comp_labels = {c["label"] for c in cs.completions("bud")}
        self.assertIn("/budget", comp_labels)
        port = Port()
        self.assertTrue(Commands(s, port).run("budget", ""))
        self.assertIn("tool calls this run", port.notes[-1][1])

    def test_plan_mode_blocks_unsafe_parallel_tasks(self):
        s = self.session(capabilities=["plan", "task"])
        plancap.set_mode(s, True)
        # Top-level read_only=True must NOT bypass plan mode when a batch item is writable
        r_bad = self.call(s, "task", {
            "read_only": True,
            "tasks": [{"prompt": "read", "read_only": True}, {"prompt": "write", "read_only": False}],
        })
        # Note: CapCase.call invokes tool.execute directly; test via _run_tool gate pipeline too
        gate_msg = s.caps.gate("task", {
            "read_only": True,
            "tasks": [{"prompt": "read", "read_only": True}, {"prompt": "write", "read_only": False}],
        })
        self.assertIsNotNone(gate_msg)
        self.assertIn("read_only: true", gate_msg)
        self.assertIsNone(s.caps.gate("task", {"tasks": [{"prompt": "a", "read_only": True}]}))
        self.assertFalse(r_bad.get("_unused", False))

    def test_subagent_inherits_guardrails_roles_shutdown_and_totals(self):
        # 1) approvals blocks dangerous bash inside subagent
        s = self.session(capabilities=["task", "approvals", "budget"], tools="read,bash,edit,write,grep,find,ls")
        Faux.queue = [
            {"tool": "task", "args": {"prompt": "Delete temp files.", "read_only": False}},
            {"tool": "bash", "args": {"command": "rm -rf ./tmp"}},
            {"text": "Blocked by approvals."},
            {"text": "Parent done."},
        ]
        s.prompt("clean up")
        self.assertTrue(any("needs the user's approval" in r or "Blocked:" in r
                            for r in [json.dumps(Faux.requests[2]["messages"])]))
        totals = s.totals()
        self.assertGreaterEqual(totals["toolCalls"], 2)  # 1 parent task + 1 child bash call
        self.assertGreater(totals["input"], 0)

        # 2) named agent frontmatter `model: smol` resolves via model_roles, and child.shutdown() runs
        agents_dir = self.agent / "agents"
        agents_dir.mkdir(exist_ok=True)
        (agents_dir / "helper.md").write_text("---\nname: helper\nmodel: smol\ntools: read\n---\nHelp concisely.\n", encoding="utf-8")
        (self.profiles / "roled.json").write_text(json.dumps({
            "name": "roled", "extends": "lean", "capabilities": ["task"],
            "model_roles": {"smol": "faux/faux-2"},
        }))
        s2 = self.session(profile="roled")
        shutdowns = []
        from src.pi.agent import AgentSession
        orig_shutdown = AgentSession.shutdown

        def spy_shutdown(inst):
            shutdowns.append(inst)
            return orig_shutdown(inst)

        Faux.queue = [
            {"tool": "task", "args": {"agent": "helper", "prompt": "Say hi."}},
            {"text": "Hi from helper."},
            {"text": "Done."},
        ]
        with patch.object(AgentSession, "shutdown", spy_shutdown):
            s2.prompt("use helper")
        self.assertGreaterEqual(len(shutdowns), 1)
        self.assertEqual(shutdowns[-1].model["id"], "faux-2")

        # 3) sandbox bash is inherited by subagents
        fake = self.dir / "fake_rt.py"
        fake.write_text(
            "import json, sys\n"
            "a = sys.argv[1:]\n"
            "open(sys.argv[0] + '.log', 'a').write(json.dumps(a) + '\\n')\n"
            "if a[0] == 'exec': sys.stdout.write('SANDBOXED:' + a[-1])\n",
            encoding="utf-8",
        )
        old_rt = os.environ.get("OMNI_SANDBOX_RUNTIME")
        os.environ["OMNI_SANDBOX_RUNTIME"] = f'"{sys.executable}" "{fake}"'
        try:
            s3 = self.session(capabilities=["task", "sandbox"])
            Faux.queue = [
                {"tool": "task", "args": {"prompt": "Run echo ok", "read_only": False}},
                {"tool": "bash", "args": {"command": "echo ok"}},
                {"text": "Ran in sandbox."},
                {"text": "Finished."},
            ]
            s3.prompt("sandboxed subtask")
            log_lines = Path(str(fake) + ".log").read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("exec" in json.loads(line) for line in log_lines))
        finally:
            if old_rt is None:
                os.environ.pop("OMNI_SANDBOX_RUNTIME", None)
            else:
                os.environ["OMNI_SANDBOX_RUNTIME"] = old_rt

    def test_profile_edit_save_and_describe_preserve_all_keys(self):
        custom_path = self.profiles / "customx.json"
        custom_path.write_text(json.dumps({
            "name": "customx",
            "extends": "lean",
            "description": "Custom X",
            "capabilities": ["budget", "advisor", "lsp", "voice"],
            "budget": {"run_tool_calls": 25},
            "advisor": {"every": 4},
            "lsp": {"timeout": 12},
            "voice": {"provider": "os"},
        }))
        desc = "\n".join(describe_profile("customx"))
        for k in ("budget:", "advisor:", "lsp:", "voice:"):
            self.assertIn(k, desc)
        s = self.session(profile="customx")
        # Wizard edit: step 1 immediately finishes ("continue")
        rows = sorted(capmod.load_builtin().values(), key=lambda c: (c.is_on is not None, c.group != "feature", c.id))
        port = Port(answers=[len(rows)])
        cmds = Commands(s, port)
        cmds.cmd_profile("edit customx")
        updated = json.loads(custom_path.read_text(encoding="utf-8"))
        self.assertEqual(updated.get("budget"), {"run_tool_calls": 25})
        self.assertEqual(updated.get("advisor"), {"every": 4})
        self.assertEqual(updated.get("lsp"), {"timeout": 12})
        self.assertEqual(updated.get("voice"), {"provider": "os"})

    def test_node_pair_routing_and_doctor_host_caps_and_acp_commit_confirm(self):
        from src.pi import launcher
        with patch("src.pi.node_server.cli", return_value=0) as mock_node, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["node", "pair", "box", "https://127.0.0.1:9", "ABCD1234"])
            self.assertEqual(ctx.exception.code, 0)
            mock_node.assert_called_once()
            self.assertEqual(mock_node.call_args[0][0][:2], ["pair", "box"])

        s = self.session(capabilities=["tracing", "durable"])
        lines = "\n".join(Commands(s, Port()).doctor_lines())
        self.assertIn("Modules (2 on", lines)
        self.assertIn("tracing", lines)
        self.assertIn("durable", lines)

        # AcpUI-like object only exposes ext_confirm (not confirm)
        class OnlyExtConfirm:
            has_ui = True

            def ext_confirm(self, title="", message=""):
                return False

        s_commit = self.session(capabilities=["commit"])
        s_commit.ui = OnlyExtConfirm()
        with patch("src.pi.caps.polish._git", side_effect=[(0, "true"), (0, "diff --git a b\n+x")]), \
             patch("src.pi.caps.polish.commit_message", return_value="feat: test"):
            msg = polish._commit_command(s_commit, "")
        self.assertIn("Not committed", msg)

    def test_topological_capability_loading_and_cmd_keys(self):
        order = []
        capmod.register(capmod.Capability("dep-child", "Child", "needs dep-parent", requires=["dep-parent"],
                                          prompt=lambda _s: (order.append("child"), "")[1]))
        capmod.register(capmod.Capability("dep-parent", "Parent", "base",
                                          prompt=lambda _s: (order.append("parent"), "")[1]))
        try:
            s = self.session(capabilities=["dep-child", "dep-parent"])
            self.assertEqual(order, ["parent", "child"])
            self.assertEqual(s.caps.enabled, ["dep-parent", "dep-child"])
        finally:
            capmod.unregister("dep-child")
            capmod.unregister("dep-parent")

        from src.cli import cmd_keys
        from src.providers.keyring import Keyring
        tmp_db = Path(tempfile.mkdtemp(prefix="omni-keys-")) / "auth.db"
        kr = Keyring(db_path=tmp_db)
        kr.add_key("openai", "sk-test-123", priority=5)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_keys(NS(provider=None), kr)
        self.assertIn("openai", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
