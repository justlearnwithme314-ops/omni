"""What you can see of Claude Code's work: a plan through Omni's todo, /changes with full diffs, and diffs in /agents.
Offline."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools"))

from test_capabilities import CapCase  # noqa: E402
from src.pi.ai import claude_cli  # noqa: E402


class ShowPort:
    def __init__(self):
        self.shown, self.notes = [], []

    def show(self, title, lines):
        self.shown.append((title, list(lines)))

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def __getattr__(self, name):
        return lambda *a, **k: None


class TestPlanTool(CapCase):
    def test_claude_code_gets_omnis_todo_when_the_profile_lacks_it(self):
        s = self.session(profile="tcoder")
        s.claude_cli_settings = lambda: {}
        names = [t.name for t in s.claude_bridged_tools()]
        self.assertEqual(names.count("todo"), 1)                                         # never twice
        self.assertIn("mcp__omni__todo", s.claude_prompt_append())
        self.assertIn("keep it current", s.claude_prompt_append())

    def test_it_can_be_turned_off(self):
        if not (ROOT / "profiles" / "pure.json").exists():
            self.skipTest("no pure profile")
        s = self.session(profile="pure")                                               # pure has no todo of its own
        s.claude_cli_settings = lambda: {"planTool": False}
        self.assertNotIn("todo", [t.name for t in s.claude_bridged_tools()])
        self.assertNotIn("mcp__omni__todo", s.claude_prompt_append())

    def test_pure_profile_gets_a_plan_tool(self):
        if not (ROOT / "profiles" / "pure.json").exists():
            self.skipTest("no pure profile")
        s = self.session(profile="pure")
        s.claude_cli_settings = lambda: {}
        self.assertNotIn("todo", s.active_tool_names)
        self.assertIn("todo", [t.name for t in s.claude_bridged_tools()])


class TestChanges(CapCase):
    def setUp(self):
        super().setUp()
        claude_cli.CHANGES.clear()
        self.addCleanup(claude_cli.CHANGES.clear)

    def test_list_and_full_diff(self):
        s = self.session(profile="tcoder")
        key = s.sessions.session_id
        rows = [(" ", 1, "def add(a, b):"), ("-", 2, "    return a+b"), ("+", 2, "    return a + b")]
        claude_cli.record_change(key, {"file": str(Path(s.cwd) / "calc.py"), "tool": "Edit", "added": 1, "removed": 1,
                                       "rows": rows, "agent": "main", "at": 0})
        big = [("+", i, f"line {i}") for i in range(1, 41)]
        claude_cli.record_change(key, {"file": str(Path(s.cwd) / "new.py"), "tool": "Write", "added": 40, "removed": 0,
                                       "rows": big, "agent": "subagent", "at": 0})
        claude_cli.record_change("another-conversation", {"file": "x", "tool": "Edit", "added": 1, "removed": 0, "rows": [], "at": 0})
        from src.pi.commands import Commands
        p = ShowPort()
        Commands(s, p).run("changes", "")
        title, lines = p.shown[-1]
        self.assertEqual(lines[0], "2 file(s) changed, +41 −1 lines, 2 edit(s):")
        self.assertIn("  1. calc.py  +1 −1  (1 edit)", lines)
        self.assertIn("  2. new.py  +40 −0  (1 edit)  (subagent)", lines)
        Commands(s, p).run("changes", "2")
        title, lines = p.shown[-1]
        self.assertEqual(title, "changes: new.py")
        self.assertEqual(sum(1 for l in lines if "line " in l), 40)                       # all of it, not a preview
        Commands(s, p).run("changes", "calc.py")
        self.assertTrue(any("return a + b" in l for l in p.shown[-1][1]))
        Commands(s, p).run("changes", "nope.py")
        self.assertEqual(p.notes[-1][0], "error")

    def test_nothing_yet(self):
        from src.pi.commands import Commands
        p = ShowPort()
        Commands(self.session(profile="tcoder"), p).run("changes", "")
        self.assertIn("No file changes", p.notes[-1][1])


class TestAgentsDiff(unittest.TestCase):
    def test_edit_diff_from_claude_transcript(self):
        import omni_watch as w
        res = {"filePath": "C:/p/calc.py", "structuredPatch": [
            {"oldStart": 5, "oldLines": 2, "newStart": 5, "newLines": 3, "lines": [" def sub(a, b):", "-    return a - b", "+    return abs(a - b)", "+"]}]}
        d = w.edit_diff(res)
        self.assertTrue(d.startswith("C:/p/calc.py  +2 -1\n"))
        self.assertIn("-    6     return a - b", d)
        self.assertIn("+    6     return abs(a - b)", d)
        self.assertIsNone(w.edit_diff({"filePath": "x"}))
        created = w.edit_diff({"type": "create", "filePath": "n.py", "content": "a\nb"})
        self.assertEqual(created, "n.py  +2 -0\n+    1 a\n+    2 b")
        items = w.fmt_claude({"message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
                              "toolUseResult": res}, 100000)
        self.assertEqual(items[0][0], "diff")

    def test_agents_view_folds_and_expands(self):
        from src.pi.tui import agents_view
        pal = {k: "#ffffff" for k in ("accentAlt", "muted", "text", "warning", "dim", "error", "accent", "success")}
        text = "calc.py  +30 -0\n" + "\n".join(f"+{i:>5} x{i}" for i in range(1, 31))
        folded = agents_view.body_lines([("diff", text)], pal, 100, False)
        self.assertEqual(len(folded), 1 + agents_view.DIFF_FOLDED + 1)
        self.assertIn("18 more changed lines (press e to expand)", folded[-1])
        self.assertEqual(len(agents_view.body_lines([("diff", text)], pal, 100, True)), 31)


if __name__ == "__main__":
    unittest.main()
