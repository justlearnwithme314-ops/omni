"""/btw as a real side question with claude-cli, background-job errors reported as themselves, and visible approval
decisions. Offline, with the stand-in `claude` from test_claude_cli."""
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from test_claude_cli import Round  # noqa: E402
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


class TestBtwWithClaudeCli(Round):
    def test_btw_is_a_one_off_call_without_tools(self):
        from src.pi.commands import Commands
        s = self.session_with()
        s.prompt("first question")                                                       # the conversation's own program
        kept = set(claude_cli._LIVE)
        port = ShowPort()
        Commands(s, port).run("btw", "what did I ask?")
        side = self.calls()[-1]
        args = side["args"]
        self.assertEqual(args[args.index("--tools") + 1], "")                              # no tools at all
        self.assertIn("--system-prompt-file", args)                                      # Omni's side-question prompt
        self.assertIn("--disable-slash-commands", args)
        for flag in ("--permission-prompt-tool", "--resume", "--append-system-prompt-file"):
            self.assertNotIn(flag, args)
        self.assertIn("SIDE QUESTION: what did I ask?", side["prompt"])
        self.assertEqual(set(claude_cli._LIVE), kept)                                     # nothing new kept open
        self.assertEqual(port.shown[-1][0], "btw")
        first = self.calls()[0]["args"]
        self.assertNotIn("--system-prompt-file", first)                                  # normal turns are unchanged
        self.assertNotEqual(first[first.index("--tools") + 1] if "--tools" in first else None, "")


class TestBackgroundJobErrors(CapCase):
    def test_the_real_error_is_reported(self):
        from src.pi.tui.app import InteractiveApp
        a = InteractiveApp.__new__(InteractiveApp)
        posted, done = [], threading.Event()
        a.post = lambda fn: (posted.append(fn), done.set())
        a.notify = lambda text, level="info": a.__dict__.setdefault("notes", []).append((level, text))

        def boom():
            raise RuntimeError("the build failed")
        a.in_worker(boom)
        self.assertTrue(done.wait(5))
        posted[0]()                                                                     # runs later, on the UI thread
        self.assertEqual(a.notes, [("error", "RuntimeError: the build failed")])


class TestApprovalDecisionsAreShown(CapCase):
    def ask(self, s, pick):
        notes = []
        s._notify = lambda ev: notes.append(ev)

        class UI:
            has_ui = True

            def ext_select(self, title="", options=None, **_):
                return options[pick] if pick is not None else None
        s.ui = UI()
        return s._claude_approve("Bash", {"command": "make"}), [n["message"] for n in notes if n.get("type") == "notice"]

    def test_each_choice_is_announced(self):
        s = self.session(profile="tcoder")
        r, notes = self.ask(s, 0)
        self.assertEqual((r, notes), ({"behavior": "allow"}, ["Claude Code permission - allowed once: Bash: make"]))
        r, notes = self.ask(s, 2)
        self.assertEqual(r["behavior"], "deny")
        self.assertIn("denied by you", notes[0])

    def test_a_closed_question_is_not_reported_as_a_denial(self):
        s = self.session(profile="tcoder")
        r, notes = self.ask(s, None)
        self.assertEqual(r["behavior"], "deny")
        self.assertIn("closed the permission question", r["message"])
        self.assertIn("Do not treat this as a denial", r["message"])
        self.assertIn("question closed without an answer", notes[0])


if __name__ == "__main__":
    unittest.main()
