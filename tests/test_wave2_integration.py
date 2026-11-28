"""Wave 2 integration tests: capability wiring, per-profile overlays, presets, Pi hooks, and CLI routing."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import caps as capmod, launcher  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.profiles import compose_profile, write_profile_overlay  # noqa: E402
from src.pi.tools import create_all_tools  # noqa: E402


class ShowPort(Port):
    def __init__(self, answers=None):
        super().__init__(answers=answers)
        self.shown = []

    def show(self, title, lines):
        self.shown.append((title, list(lines)))


class TestWave2Integration(CapCase):
    def test_wave2_capabilities_registered_and_core_stays_minimal(self):
        builtins = capmod.load_builtin()
        for cid in ("model-roles", "omp-tools", "mnemopi", "toolsets", "skill-curator"):
            self.assertIn(cid, builtins)
        core = self.session(profile="core")
        self.assertEqual(core.active_tool_names, ["read", "bash", "edit", "write"])
        self.assertEqual(core.caps.enabled, [])
        self.assertEqual(sorted(create_all_tools(str(self.dir))), ["bash", "edit", "find", "grep", "ls", "read", "write"])
        self.assertIn("powershell", create_all_tools(str(self.dir), include_optional=True))

    def test_per_profile_overlay_and_preset_composition(self):
        write_profile_overlay(self.agent, "lean", {"todo": True})
        s_lean = self.session(profile="lean")
        s_core = self.session(profile="core")
        self.assertIn("todo", s_lean.caps.enabled)
        self.assertNotIn("todo", s_core.caps.enabled)

        prof = compose_profile("mix-test", base="lean", presets=["temporal", "langfuse"], save=True, overwrite=True)
        self.assertTrue({"durable", "scheduler", "budget", "tracing", "prompt-registry"} <= set(prof["capabilities"]))
        s_mix = self.session(profile="mix-test")
        self.assertIn("durable", s_mix.caps.enabled)
        self.assertIn("tracing", s_mix.caps.enabled)

    def test_resources_discover_at_role_command_dispatch_and_user_bash_ops(self):
        ext_skills = self.dir / "ext-skills" / "hello-ext"
        ext_skills.mkdir(parents=True)
        (ext_skills / "SKILL.md").write_text("---\nname: hello-ext\ndescription: discovered skill\n---\nHello\n", encoding="utf-8")

        s = self.session(profile="lean")
        s._apply_discovered_resources({"skillPaths": [str(self.dir / "ext-skills")]})
        self.assertIn("hello-ext", [k.name for k in s.skills])

        # @role model resolution
        (self.profiles / "roled2.json").write_text(json.dumps({
            "name": "roled2", "extends": "lean", "model_roles": {"smol": "faux/faux-2"}
        }))
        s_role = self.session(profile="roled2", model="@smol")
        self.assertEqual(s_role.model["id"], "faux-2")

        # command-dispatch skill in prompt()
        dskill = self.dir / "disp" / "ping-tool"
        dskill.mkdir(parents=True)
        (dskill / "SKILL.md").write_text(
            "---\nname: ping-tool\ndescription: run ls\ncommand-dispatch: tool\ncommand-tool: ls\n---\nignored\n",
            encoding="utf-8",
        )
        s_disp = self.session(profile="lean", skills=[str(self.dir / "disp")])
        notices = []
        s_disp.subscribe(lambda ev: notices.append(ev) if ev.get("type") == "notice" else None)
        s_disp.prompt("/skill:ping-tool")
        self.assertTrue(any("a.txt" in str(n.get("message", "")) for n in notices))

        # custom bash_operations
        class FakeBashOps:
            def exec(self, command, cwd, **kw):
                return {"output": f"custom:{command}", "exitCode": 0, "cancelled": False}

        s.bash_operations = FakeBashOps()
        msg = s.user_bash("echo 1")
        self.assertEqual(msg["output"], "custom:echo 1")

    def test_launcher_cli_routes_and_commands(self):
        with patch("src.pi.parity.cli", return_value=0) as mock_par, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["parity", "--json"])
            self.assertEqual(ctx.exception.code, 0)
            mock_par.assert_called_once_with(["--json"])

        with patch("src.pi.importers.cli", return_value=0) as mock_imp, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["import", "cursor"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_imp.call_args[0][0], ["cursor"])

        with patch("src.pi.trajectory.cli", return_value=0) as mock_tr, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["trajectory", "list"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_tr.call_args[0][0], ["list"])

        with patch("src.pi.node_server.cli", return_value=0) as mock_node, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["node", "connect", "ws://127.0.0.1:18790"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_node.call_args[0][0][0], "connect")

        from src.pi import profiles as profmod, resources as resmod
        real_ag, real_act = resmod.agent_dir, profmod.active_profile_name
        resmod.agent_dir = lambda: self.agent
        profmod.active_profile_name = lambda: "core"
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.assertTrue(launcher.capability_command(["toggle", "--profile", "lean", "ask", "on"]))
                self.assertTrue(launcher.capability_command(["capabilities", "--by-harness"]))
                self.assertTrue(launcher.profile_command(["profile", "compose", "w2mix", "--from", "lean", "--presets", "daytona"]))
        finally:
            resmod.agent_dir, profmod.active_profile_name = real_ag, real_act
        self.assertIn("profile 'lean' only", out.getvalue())
        self.assertIn("[Daytona]", out.getvalue())
        self.assertIn("composed w2mix", out.getvalue())

        s = self.session(profile="lean")
        port = ShowPort()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("capabilities", "--by-harness"))
        self.assertTrue(cmds.run("parity", "--json"))
        self.assertEqual([t for t, _ in port.shown], ["capabilities", "parity"])


if __name__ == "__main__":
    unittest.main()
