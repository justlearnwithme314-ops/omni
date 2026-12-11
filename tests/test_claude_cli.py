"""The claude-cli provider: Omni runs the official `claude` program and shows its answer. Offline, with a stand-in."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi.ai import claude_cli  # noqa: E402

FAKE = r'''
import json, sys, pathlib
log = pathlib.Path(__file__).with_name("calls.jsonl")
prompt = sys.stdin.read()
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "prompt": prompt}) + "\n")
if "FAIL-LOGIN" in prompt:
    sys.stderr.write("Invalid API key - please run /login\n"); sys.exit(1)
sid = args[args.index("--resume") + 1] if "--resume" in args else "sess-123"
def out(o): print(json.dumps(o), flush=True)
out({"type": "system", "subtype": "init", "session_id": sid, "tools": ["Read", "Bash"]})
if "ERROR-RESULT" in prompt:
    out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "tool denied", "session_id": sid}); sys.exit(0)
out({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "Let me look."},
     {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.txt"}}]}})
out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "hello"}]}})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "The file says hello."}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": "The file says hello.", "session_id": sid,
     "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 0}})
'''


class Round(CapCase):
    def setUp(self):
        super().setUp()
        self.fake_dir = Path(tempfile.mkdtemp(prefix="omni-fake-claude-"))
        (self.fake_dir / "fake_claude.py").write_text(FAKE, encoding="utf-8")
        if os.name == "nt":
            self.exe = self.fake_dir / "claude.cmd"
            self.exe.write_text(f'@"{sys.executable}" "{self.fake_dir / "fake_claude.py"}" %*\n', encoding="utf-8")
        else:
            self.exe = self.fake_dir / "claude"
            self.exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.fake_dir / "fake_claude.py"}" "$@"\n')
            self.exe.chmod(0o755)
        claude_cli.forget_sessions()
        self.addCleanup(claude_cli.forget_sessions)

    def calls(self):
        p = self.fake_dir / "calls.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def session_with(self, **cfg):
        s = self.session(profile="tcoder", model="claude-cli/haiku")
        s.settings.get = (lambda orig: (lambda k, d=None: {"path": str(self.exe), **cfg} if k == "claudeCli" else orig(k, d)))(s.settings.get)
        return s

    def assistant(self, s):
        return [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "assistant"][-1]


class TestClaudeCli(Round):
    def test_a_turn_runs_claude_and_shows_its_answer(self):
        s = self.session_with()
        self.assertEqual(s.model["provider"], "claude-cli")
        s.prompt("what is in a.txt?")
        m = self.assistant(s)
        self.assertEqual(m["stopReason"], "stop")
        texts = [b["text"] for b in m["content"] if b["type"] == "text"]
        thoughts = "".join(b.get("thinking", "") for b in m["content"] if b["type"] == "thinking")
        self.assertEqual(texts, ["The file says hello."])
        self.assertIn("Let me look.", thoughts)
        self.assertIn("▸ Read: a.txt", thoughts)                                         # its tools, shown as thinking
        self.assertEqual((m["usage"]["input"], m["usage"]["output"], m["usage"]["cacheRead"]), (12, 7, 3))
        call = self.calls()[0]
        self.assertEqual(call["prompt"], "what is in a.txt?")
        self.assertEqual(call["args"][:6], ["-p", "--output-format", "stream-json", "--verbose", "--model", "haiku"])
        self.assertNotIn("--dangerously-skip-permissions", call["args"])
        self.assertNotIn("--resume", call["args"])

    def test_later_turns_resume_the_same_claude_session(self):
        s = self.session_with()
        s.prompt("first")
        s.prompt("second")
        second = self.calls()[1]
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], "sess-123")
        self.assertEqual(second["prompt"], "second")                                     # only the new message

    def test_a_new_claude_session_mid_conversation_gets_the_transcript(self):
        s = self.session_with()
        s.prompt("first question")
        claude_cli.forget_sessions()                                                     # as after restarting Omni
        s.prompt("follow up")
        p = self.calls()[1]["prompt"]
        self.assertIn("User: first question", p)
        self.assertIn("Assistant: The file says hello.", p)
        self.assertTrue(p.endswith("Now: follow up"))

    def test_settings_become_claude_code_flags(self):
        s = self.session_with(permissionMode="acceptEdits", allowedTools=["Read", "Grep"], appendSystemPrompt="Be terse.")
        s.prompt("hi")
        args = self.calls()[0]["args"]
        for flag, value in (("--permission-mode", "acceptEdits"), ("--allowedTools", "Read,Grep"), ("--append-system-prompt", "Be terse.")):
            self.assertEqual(args[args.index(flag) + 1], value)

    def test_errors_are_reported(self):
        s = self.session_with()
        s.prompt("ERROR-RESULT please")
        m = self.assistant(s)
        self.assertEqual((m["stopReason"], m["errorMessage"]), ("error", "Claude Code: tool denied"))
        s.prompt("FAIL-LOGIN")
        m = self.assistant(s)
        self.assertEqual(m["stopReason"], "error")
        self.assertIn("run `claude` in a terminal once to sign in", m["errorMessage"])
        bad = self.session_with(permissionMode="yolo")
        bad.prompt("hi")
        self.assertIn("permissionMode must be one of", self.assistant(bad)["errorMessage"])

    def test_missing_claude(self):
        s = self.session(profile="tcoder", model="claude-cli/sonnet")
        s.settings.get = (lambda orig: (lambda k, d=None: {"path": str(self.fake_dir / "nope.exe")} if k == "claudeCli" else orig(k, d)))(s.settings.get)
        old = os.environ.pop("OMNI_CLAUDE_PATH", None)
        try:
            with unittest.mock.patch.object(claude_cli.shutil, "which", return_value=None):
                s.prompt("hi")
        finally:
            if old is not None:
                os.environ["OMNI_CLAUDE_PATH"] = old
        self.assertIn("The claude program was not found", self.assistant(s)["errorMessage"])

    def test_windows_shims_run_through_cmd(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        cmd = claude_cli.find_claude(str(self.exe))
        self.assertEqual(cmd[1:], ["/c", str(self.exe)])


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
