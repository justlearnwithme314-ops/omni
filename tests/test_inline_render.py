"""Regular (inline) TUI mode redraws by diff: a spinner tick rewrites one row instead of erasing and repainting the whole
live area, which made the terminal flicker while the agent worked. Offline; a small terminal emulator checks the result."""
import random
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import _isolation  # noqa: F401,E402  (must come before any src import)
sys.path.insert(0, str(ROOT))

from src.pi.tui.app import inline_update  # noqa: E402

CSI = re.compile(r"\x1b\[([?0-9;]*)([A-Za-z])")


class VT:
    """Just enough of a terminal: autowrap with a pending-wrap column, scrolling into history, cursor moves, ED and EL."""

    def __init__(self, cols=24, rows=8):
        self.cols, self.rows = cols, rows
        self.screen = [" " * cols for _ in range(rows)]
        self.history = []
        self.x = self.y = 0
        self.pending = False

    def _lf(self):
        if self.y == self.rows - 1:
            self.history.append(self.screen.pop(0))
            self.screen.append(" " * self.cols)
        else:
            self.y += 1

    def feed(self, s):
        i = 0
        while i < len(s):
            m = CSI.match(s, i)
            if m:
                p, f = m.groups()
                n = int(p) if p.isdigit() else 1
                if f == "A":
                    self.y = max(0, self.y - n)
                elif f == "B":
                    self.y = min(self.rows - 1, self.y + n)
                elif f == "H":
                    self.x = self.y = 0
                elif f == "J" and p == "2":
                    self.screen = [" " * self.cols for _ in range(self.rows)]
                elif f == "J":
                    self.screen[self.y] = self.screen[self.y][:self.x].ljust(self.cols)
                    for r in range(self.y + 1, self.rows):
                        self.screen[r] = " " * self.cols
                elif f == "K":
                    self.screen[self.y] = self.screen[self.y][:self.x].ljust(self.cols)
                if f in "ABHJK":
                    self.pending = False
                i = m.end()
                continue
            c = s[i]
            i += 1
            if c == "\r":
                self.x, self.pending = 0, False
            elif c == "\n":
                self.pending = False
                self._lf()
            else:
                if self.pending:
                    self.x, self.pending = 0, False
                    self._lf()
                row = self.screen[self.y]
                self.screen[self.y] = row[:self.x] + c + row[self.x + 1:]
                if self.x == self.cols - 1:
                    self.pending = True
                else:
                    self.x += 1

    def shown(self):
        """Everything printed so far: history, then the screen down to the cursor's row."""
        return self.history + self.screen[: self.y + 1]


class Inline:
    """Drives inline_update the way InteractiveApp.render_regular does."""

    def __init__(self, vt):
        self.vt, self.prev, self.height = vt, [], 0
        self.done = list(vt.shown())[:-1]  # what the shell printed before the UI started

    def draw(self, frame, commit=(), known=True):
        w = self.vt.cols
        frame = [l.ljust(w)[:w] for l in frame]
        out = inline_update(self.prev if known else [], self.height, [l.ljust(w)[:w] + "\r\n" for l in commit], frame)
        self.vt.feed("\x1b[?2026h" + out + "\x1b[?2026l" if out else "")
        self.prev, self.height = frame, len(frame)
        self.done += [l.ljust(w)[:w] for l in commit]
        return out

    def check(self, test):
        test.assertEqual(self.vt.shown(), self.done + self.prev)
        test.assertTrue(all(not r.strip() for r in self.vt.screen[self.vt.y + 1:]), "stale rows left below the live area")


class InlineUpdateTests(unittest.TestCase):
    def ui(self, cols=24, rows=8):
        vt = VT(cols, rows)
        vt.feed("$ omni\r\n")
        return Inline(vt)

    def test_spinner_tick_rewrites_one_row_and_erases_nothing(self):
        ui = self.ui()
        ui.draw(["live 1", "live 2", "⠋ working", "╭─ > ─╮", "╰─────╯", "~/proj  git:main"])
        out = ui.draw(["live 1", "live 2", "⠙ working", "╭─ > ─╮", "╰─────╯", "~/proj  git:main"])
        ui.check(self)
        self.assertIn("⠙ working", out)
        self.assertNotIn("\x1b[J", out)
        self.assertNotIn("\x1b[K", out)
        for row in ("live 1", "live 2", "╭─ > ─╮", "~/proj"):
            self.assertNotIn(row, out)

    def test_nothing_changed_writes_nothing(self):
        ui = self.ui()
        frame = ["a", "b", "status", "editor"]
        ui.draw(frame)
        self.assertEqual(ui.draw(frame), "")
        ui.check(self)

    def test_finished_rows_move_to_history_without_resending_the_rest(self):
        ui = self.ui()
        ui.draw(["block line 1", "block line 2", "status", "editor"])
        out = ui.draw(["status", "editor"], commit=["block line 1", "block line 2"])
        ui.check(self)
        self.assertNotIn("status", out)
        self.assertNotIn("editor", out)
        self.assertNotIn("\x1b[J", out)  # same height overall: nothing to clear

    def test_growth_past_the_bottom_scrolls_and_shrinking_clears(self):
        ui = self.ui(rows=6)
        ui.draw(["s", "e"])
        for k in range(1, 9):  # the live area grows until it fills the screen, then keeps sliding
            ui.draw([f"line {i}" for i in range(max(0, k - 3), k)] + ["s", "e"])
            ui.check(self)
        ui.draw(["s", "e"], commit=[f"line {i}" for i in range(8)])
        ui.check(self)
        self.assertEqual(ui.vt.shown()[-10:-2], [f"line {i}".ljust(24) for i in range(8)])

    def test_committing_more_than_a_screen(self):
        ui = self.ui(rows=5)
        ui.draw(["x", "s", "e"])
        ui.draw(["s", "e"], commit=[f"row {i}" for i in range(30)])
        ui.check(self)

    def test_unknown_screen_is_redrawn_clean(self):
        ui = self.ui()
        ui.draw(["a", "b", "c", "s", "e"])
        ui.draw(["s", "e"], known=False)  # after a resize or theme change
        ui.check(self)
        ui.draw(["z", "s", "e"])
        ui.check(self)

    def test_random_sequences_keep_the_screen_exact(self):
        rnd = random.Random(1234)
        for cols, rows in ((24, 8), (30, 5), (12, 12)):
            ui = self.ui(cols, rows)
            frame = ["s", "e"]
            for step in range(400):
                n = rnd.randint(1, rows)
                frame = [rnd.choice([frame[i] if i < len(frame) else "", f"r{rnd.randint(0, 9)}"]) for i in range(n)]
                commit = [f"c{step}.{i}" for i in range(rnd.choice([0, 0, 0, 1, 2, rows + 3]))]
                ui.draw(frame, commit, known=rnd.random() > 0.05)
                ui.check(self)


class FakeTerm:
    size = (80, 24)

    def __init__(self):
        self.out = []

    def write(self, s):
        self.out.append(s)

    def flush(self):
        pass

    def take(self):
        s, self.out = "".join(self.out), []
        return s


class RegularModeAppTests(unittest.TestCase):
    def test_working_spinner_does_not_repaint_the_transcript(self):
        from src.pi.agent import SessionOptions
        from src.pi.tui.app import InteractiveApp
        from src.pi.tui.blocks import AssistantBlock
        app = InteractiveApp(SessionOptions(cwd=tempfile.mkdtemp(), model="faux/faux-1", no_extensions=True,
                                            agent_dir=tempfile.mkdtemp()))
        app.term, app.regular, (app.width, app.height) = FakeTerm(), True, FakeTerm.size
        app.render()
        app.term.take()
        # a Claude Code turn: every tool call streams in as one more line of the same, still-running, block
        tools = "".join(f"▸ Bash: sleep 60 #{i}\n" for i in range(60))
        b = AssistantBlock({"role": "assistant", "content": [{"type": "thinking", "thinking": tools}]})
        b.streaming, app.current, app.working, app.show_thinking = True, b, True, True
        app.blocks.append(b)
        app.render()
        first = app.term.take()
        self.assertIn("sleep 60 #59", first)
        self.assertIn("sleep 60 #0", first)    # the finished head reaches the scrollback while the turn still runs
        for _ in range(3):
            time.sleep(0.11)  # next spinner frame
            app.render()
            tick = app.term.take()
            self.assertNotIn("\x1b[J", tick)
            self.assertNotIn("Bash", tick)
            self.assertLess(len(tick), 600)
        b.streaming, app.current, app.working = False, None, False
        b.touch()
        app.render()
        app.term.take()
        self.assertEqual(app.committed, len(b.lines(app.width - 4, app.render_ctx())))


    def test_status_bar_shows_elapsed_time_and_the_running_tool(self):
        from src.pi.agent import SessionOptions
        from src.pi.tui.app import InteractiveApp
        from src.pi.tui.text import strip
        app = InteractiveApp(SessionOptions(cwd=tempfile.mkdtemp(), model="faux/faux-1", no_extensions=True,
                                            agent_dir=tempfile.mkdtemp()))
        now = time.time()
        app.working, app.run_started, app.last_event_at = True, now - 83, now - 1
        app.activity = {"phase": "tool", "tool": "Bash: make -j8", "toolSince": now - 45, "tools": 2, "summary": "Building"}
        line = strip(app.working_status(now))
        self.assertIn("working 1m23s", line)
        self.assertIn("▸ Bash: make -j8 45s +1 more", line)
        self.assertIn("Building", line)
        app.activity, app.last_event_at = {"phase": "requesting", "since": now - 40, "tool": ""}, now - 40
        line = strip(app.working_status(now))
        self.assertIn("waiting for the model 40s", line)
        self.assertIn("no output for 40s", line)                     # quiet with no tool running: say so
        app.activity = None
        app.running_tools = {"t1": ("$ npm test", now - 5)}           # Omni's own tools (other models)
        self.assertIn("▸ $ npm test 5s", strip(app.working_status(now)))


if __name__ == "__main__":
    unittest.main()
