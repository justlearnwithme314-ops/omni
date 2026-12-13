import json, sys, unittest
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.pi import resources as res  # noqa: E402
from src.pi.caps.skills import skill_allowed  # noqa: E402
from src.pi.command_sources import CommandSources  # noqa: E402


class T(unittest.TestCase):
    def test_bare_skill_command_and_allowlist(self):
        sk = res.Skill("gamedev-agentic", "d", str(ROOT / "x"), str(ROOT), "user", True)
        s = SimpleNamespace(skills=[sk], shadowed_skills=[], templates=[], shadowed_templates=[], settings={})
        cs = CommandSources(s, include_builtins=False)
        hit = cs.resolve("/gamedev-agentic go", kinds={"skill"})
        self.assertIs(hit.entry.ref, sk)
        self.assertEqual(hit.args, "go")
        self.assertIsNone(cs.resolve("/nope").entry)
        prof = json.loads((ROOT / "profiles" / "gamedev.json").read_text(encoding="utf-8"))
        self.assertTrue(skill_allowed(prof, "gamedev-agentic", ""))
        self.assertTrue(skill_allowed(prof, "x", "Make a Game level"))
        self.assertFalse(skill_allowed(prof, "pdf", "Read PDFs"))
        self.assertTrue(prof["skills"])
        self.assertIn("skills-universal", prof["capabilities"])


if __name__ == "__main__":
    unittest.main()
