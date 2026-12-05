"""Switching profile (or /reload) must not leave the old profile's extensions on screen. Offline."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402


class FakeTerm:
    def __init__(self):
        self.titles = []

    def set_title(self, title):
        self.titles.append(title)


class TestProfileSwitchUi(CapCase):
    def app(self, s):
        from src.pi.tui.app import Dialog, InteractiveApp
        a = InteractiveApp.__new__(InteractiveApp)
        a.session, a.term, a.dirty = s, FakeTerm(), False
        a.statuses = {"commander": "commander", "chain": "Chain: plan-build-review", "voice": "● recording"}
        a.widgets = {"__header": (["agent banner"], {"placement": "header"}), "sounds": (["Sounds"], {})}
        a.title, a.working_message, a.working_visible = "π - agent", "thinking hard", False
        a.ext_editor_lines = ["custom editor"]
        panel = Dialog("custom", "", lambda v: None, custom_id="board", overlay=True, lines=["x"])
        a.customs, a.dialogs = {"board": panel}, [panel]
        return a

    def test_reload_clears_what_extensions_drew(self):
        s = self.session(profile="tcoder")
        a = self.app(s)
        a.on_agent_event({"type": "session_shutdown", "reason": "reload"})
        self.assertEqual(a.statuses, {"voice": "● recording"})                       # Omni's own item stays
        self.assertEqual((a.widgets, a.customs, a.dialogs), ({}, {}, []))
        self.assertEqual((a.title, a.working_message, a.working_visible, a.ext_editor_lines), (None, None, True, None))
        self.assertEqual(a.term.titles[-1], f"omni · tcoder — {Path(s.cwd).name}")
        self.assertTrue(a.dirty)

    def test_other_shutdowns_leave_the_screen_alone(self):
        a = self.app(self.session(profile="tcoder"))
        a.on_agent_event({"type": "session_shutdown", "reason": "quit"})
        self.assertIn("commander", a.statuses)

    def test_reload_drops_the_old_extension_warnings(self):
        s = self.session(profile="tcoder")
        s.diagnostics += ["extension pi-multi-account: Error: no native OpenAI", "models.json: something else"]
        s.switch_profile("pure")
        self.assertFalse(any(d.startswith("extension ") for d in s.diagnostics))
        self.assertIn("models.json: something else", s.diagnostics)


if __name__ == "__main__":
    unittest.main()
