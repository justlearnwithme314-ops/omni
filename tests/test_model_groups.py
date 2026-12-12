import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi import model_groups as mg  # noqa: E402
from src.pi.agent import _ClaudeControl  # noqa: E402
from src.pi.ai import claude_cli  # noqa: E402


class ShowPort(Port):
    def show(self, title, lines):
        self.notes.append(("show", title + "\n" + "\n".join(lines)))


class ModelGroups(CapCase):
    def _two(self, s):
        ms = [m for m in s.registry.all() if s.auth.has_auth(m["provider"])][:2]
        self.assertEqual(len(ms), 2)
        return [f"{m['provider']}/{m['id']}" for m in ms]

    def test_create_list_and_resolve_round_robin(self):
        s = self.session()
        a, b = self._two(s)
        Commands(s, ShowPort()).run("group_models", f"create Mine {a} {b}")
        self.assertEqual(mg.load_groups(s), {"Mine": [a, b]})
        got = [f"{m['provider']}/{m['id']}" for m in (mg.resolve_group(s, "group:mine") for _ in range(3))]
        self.assertEqual(got, [a, b, a])
        from src.pi.caps.task import resolve_model_choice
        self.assertIsNotNone(resolve_model_choice(s, "group:Mine"))
        from src.pi.model_roles import resolve_role
        self.assertIsNotNone(resolve_role(s, "group:Mine"))

    def test_a_failed_model_falls_back_to_its_group(self):
        s = self.session()
        a, b = self._two(s)
        mg.save_groups({"Mine": [a, b]}, s)
        failed = s.registry.find(*a.split("/", 1))
        nxt = s._next_fallback(failed, [])
        self.assertEqual(f"{nxt['provider']}/{nxt['id']}", b)
        self.assertIsNone(s._next_fallback(failed, [b]))
        s.settings.set_global("groupFallback", False)
        self.assertIsNone(s._next_fallback(failed, []))

    def test_unknown_models_are_refused_and_groups_can_be_renamed_and_deleted(self):
        s = self.session()
        p = ShowPort()
        Commands(s, p).run("group_models", "create G nope/nothing")
        self.assertEqual(mg.load_groups(s), {})
        a, _ = self._two(s)
        Commands(s, p).run("group_models", f"create G {a}")
        Commands(s, p).run("group_models", "rename G H")
        self.assertEqual(list(mg.load_groups(s)), ["H"])
        Commands(s, p).run("group_models", "delete H")
        self.assertEqual(mg.load_groups(s), {})

    def test_model_picker_shows_groups_then_all_providers(self):
        s = self.session()
        a, b = self._two(s)
        mg.save_groups({"Mine": [a, b]}, s)
        p = Port(answers=[0, 1])        # the group, then its second model
        Commands(s, p).run("model", "")
        self.assertEqual(p.selects[0][1][-1].strip(), mg.ALL_PROVIDERS)
        self.assertIn("Mine", p.selects[0][1][0])
        self.assertIn(f"{s.model['provider']}/{s.model['id']}", (a, b))


class ClaudeControl(CapCase):
    def test_status_and_commands_show_in_chat(self):
        s = self.session()
        s.command_port = ShowPort()
        c = _ClaudeControl(s)
        self.assertIn("model:", c({"action": "status"})["text"])
        r = c({"action": "command", "command": "/thinking high"})
        self.assertFalse(r.get("isError"))
        self.assertTrue(any("Claude ran /thinking high" in t for _, t in s.command_port.notes))
        self.assertTrue(c({"action": "command", "command": "/new"})["isError"])

    def test_without_window_commands_are_refused(self):
        s = self.session()
        self.assertTrue(_ClaudeControl(s)({"action": "command", "command": "/thinking"})["isError"])

    def test_settings_are_recorded_and_restored_on_resume(self):
        s = self.session()
        s._extra_dirs = [str(ROOT)]
        s._record_claude_settings()
        s._record_claude_settings()   # unchanged: no second entry
        snaps = [e for e in s.sessions.get_branch() if e.get("customType") == "omni-settings"]
        self.assertEqual(len(snaps), 1)
        s._extra_dirs = []
        s._restore_claude_settings()
        self.assertEqual(s._extra_dirs, [str(ROOT)])


class ClaudeUsage(unittest.TestCase):
    def test_rate_limit_windows_become_footer_rows(self):
        import tempfile
        d = tempfile.mkdtemp()
        claude_cli.record_rate_limit({"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.18, "resetsAt": 1000 + 2 * 3600 + 300, "status": "allowed"},
            "seven_day": {"utilization": 0.38, "resetsAt": 500, "status": "allowed"}}}, d)
        claude_cli.RATE_LIMIT.clear()                     # read back from the saved file, as after a restart
        rows = claude_cli.usage_summary(d, now=1000)
        self.assertEqual(rows[0], ("5h", 0.18, "2h05m", "allowed"))
        self.assertEqual(rows[1][:3], ("7d", 0.0, ""))   # that window already reset


class HotFields(unittest.TestCase):
    def test_model_and_mode_do_not_force_a_restart(self):
        a = ["claude", "-p", "--model", "opus", "--permission-mode", "plan"]
        b = ["claude", "-p", "--model", "sonnet", "--permission-mode", "default"]
        self.assertEqual(claude_cli._without_hot(a), claude_cli._without_hot(b))
        self.assertEqual(claude_cli._hot_fields(b), {"model": "sonnet", "mode": "default"})

    def test_control_tools_only_with_flag(self):
        from src.pi.ai import claude_approval_mcp as m
        os.environ.pop("OMNI_CONTROL", None)
        self.assertEqual(m.control_tools(), [])
        os.environ["OMNI_CONTROL"] = "1"
        try:
            self.assertEqual({t["name"] for t in m.control_tools()}, {"omni_status", "omni_command", "omni_task"})
        finally:
            os.environ.pop("OMNI_CONTROL", None)


if __name__ == "__main__":
    unittest.main()
