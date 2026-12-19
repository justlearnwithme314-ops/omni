"""The optional skill library: off by default, switched on by name, offered to every model (Claude Code included)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _isolation  # noqa: E402,F401
from src.pi import skill_library as lib  # noqa: E402
from src.pi.agent import AgentSession, SessionOptions  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.resources import load_skill_file  # noqa: E402


class Port:
    def __init__(self):
        self.notes = []

    def notify(self, msg, level="info"):
        self.notes.append((level, msg))

    def __getattr__(self, name):
        return lambda *a, **k: None


class TestSkillLibrary(unittest.TestCase):
    def session(self, profile, settings=None, **kw):
        ad = tempfile.mkdtemp()
        Path(ad, "settings.json").write_text(json.dumps(settings or {}))
        s = AgentSession(SessionOptions(cwd=tempfile.mkdtemp(), model="faux/faux-1", agent_dir=ad, profile=profile,
                                        no_extensions=True, **kw))
        s.start()
        return s, ad

    def test_every_library_skill_is_valid_and_model_agnostic(self):
        names = [n for n, _d, _p in lib.available()]
        self.assertGreaterEqual(len(names), 12)
        for name, desc, path in lib.available():
            diag = []
            sk = load_skill_file(path / "SKILL.md", "path", diag)
            self.assertIsNotNone(sk, diag)
            self.assertEqual(sk.name, path.name)            # the folder is the name /skills enable takes
            self.assertGreater(len(desc), 60)
            body = (path / "SKILL.md").read_text(encoding="utf-8")
            for claude_only in ("mcp__Claude_Browser", "mcp__claude-in-chrome", "ToolSearch", "show_widget"):
                self.assertNotIn(claude_only, body, f"{name} names a Claude-app-only tool")

    def test_off_by_default_and_on_by_name_even_where_skills_allow_or_the_profile_hides_skills(self):
        s, _ = self.session("gamedev")
        self.assertNotIn("pdf", [k.name for k in s.skills])
        s, _ = self.session("gamedev", {"skillLibrary": ["pdf"]})          # gamedev's skills_allow is game-only
        self.assertIn("pdf", [k.name for k in s.skills])
        self.assertIn("skill-library", s.system_prompt())
        s, _ = self.session("pure", {"skillLibrary": "all"})               # pure turns skills off
        self.assertEqual(len(s.skills), len(lib.available()))
        s, _ = self.session("pure", {"skillLibrary": "all"}, no_skills=True)   # --no-skills still wins
        self.assertEqual(s.skills, [])

    def test_the_skills_command_switches_them_and_saves_it(self):
        s, ad = self.session("pure")
        port = Port()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("skills", "enable pdf debug nope"))
        self.assertEqual(json.loads(Path(ad, "settings.json").read_text())["skillLibrary"], ["debug", "pdf"])
        self.assertEqual(sorted(k.name for k in s.skills), ["debug", "pdf"])       # live, no restart
        self.assertTrue(any(l == "error" and "nope" in m for l, m in port.notes))
        cmds.run("skills", "library")
        listing = port.notes[-1][1]
        self.assertIn("✓ pdf", listing)
        self.assertIn("  xlsx", listing)
        cmds.run("skills", "enable all")
        self.assertEqual(json.loads(Path(ad, "settings.json").read_text())["skillLibrary"], "all")
        cmds.run("skills", "disable all")
        self.assertEqual(s.skills, [])
        cmds.run("skills", "")
        self.assertIn("No skills loaded", port.notes[-1][1])

    def test_claude_code_gets_the_skills_it_would_not_find_itself(self):
        s, _ = self.session("pure", {"skillLibrary": ["pdf"]})
        self.assertIn(str(lib.LIBRARY / "pdf" / "SKILL.md"), s.claude_prompt_append())
        self.assertIn("Use the Read tool", s.claude_prompt_append())

    def test_claude_app_synced_skills_are_left_out_unless_asked_for(self):
        from src.pi import resources as res
        home = Path(tempfile.mkdtemp()) / ".claude" / "skills"
        for sub in ("mine", "synced/abc/chrome-browser"):
            (home / sub).mkdir(parents=True)
            (home / sub / "SKILL.md").write_text(f"---\nname: {Path(sub).name}\ndescription: d\n---\nx\n")
        try:
            res.CLAUDE_APP_SKILLS = False
            names = [k.name for k in res.discover_skills(tempfile.mkdtemp(), Path("/nonexistent"), False, [str(home)], [])]
            self.assertEqual(names, ["mine"])
            res.CLAUDE_APP_SKILLS = True
            names = [k.name for k in res.discover_skills(tempfile.mkdtemp(), Path("/nonexistent"), False, [str(home)], [])]
            self.assertEqual(sorted(names), ["chrome-browser", "mine"])
        finally:
            res.CLAUDE_APP_SKILLS = False

    def test_set_enabled(self):
        v, changed, unknown = lib.set_enabled(["pdf"], ["xlsx", "pdf", "zzz"], True)
        self.assertEqual((v, changed, unknown), (["pdf", "xlsx"], ["xlsx"], ["zzz"]))
        v, changed, _ = lib.set_enabled("all", ["pdf"], False)
        self.assertNotIn("pdf", v)
        self.assertIn("xlsx", v)


if __name__ == "__main__":
    unittest.main()
