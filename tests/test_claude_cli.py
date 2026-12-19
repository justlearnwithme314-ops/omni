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
import json, os, sys, pathlib
log = pathlib.Path(__file__).with_name("calls.jsonl")
args = sys.argv[1:]
sid = args[args.index("--resume") + 1] if "--resume" in args else "sess-123"
partial = "--include-partial-messages" in args
def out(o): print(json.dumps(o), flush=True)
def turn(prompt):
    images = []
    if isinstance(prompt, list):
        images = [b["source"]["media_type"] for b in prompt if b.get("type") == "image"]
        prompt = "".join(b.get("text", "") for b in prompt if b.get("type") == "text")
    with log.open("a", encoding="utf-8") as f:
        env = {k: os.environ.get(k) for k in ("CLAUDE_CODE_DISABLE_CLAUDE_MDS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "MY_FLAG")}
        settings = args[args.index("--settings") + 1] if "--settings" in args else None
        if settings and os.path.isfile(settings):
            settings = "FILE:" + pathlib.Path(settings).read_text(encoding="utf-8")
        sp = args[args.index("--append-system-prompt-file") + 1] if "--append-system-prompt-file" in args else None
        sp = pathlib.Path(sp).read_text(encoding="utf-8") if sp and os.path.isfile(sp) else sp
        f.write(json.dumps({"args": args, "prompt": prompt, "env": env, "pid": os.getpid(), "settings": settings,
                            "images": images, "system_append": sp}) + "\n")
    if "FAIL-LOGIN" in prompt:
        sys.stderr.write("Invalid API key - please run /login\n"); sys.stderr.flush(); sys.exit(1)
    out({"type": "system", "subtype": "init", "session_id": sid, "tools": ["Read", "Bash"]})
    if "PAUSE" in prompt:
        import time; time.sleep(1.5)
    if "SLOW" in prompt:
        import time; time.sleep(60)
    if "ERROR-RESULT" in prompt:
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "tool denied", "session_id": sid}); return
    if "ACTIVITY" in prompt:            # what Omni shows of a turn: status, tools with results, a subagent
        out({"type": "system", "subtype": "status", "status": "requesting", "session_id": sid})
        out({"type": "system", "subtype": "task_summary", "detail": "Building the game", "session_id": sid})
        out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "a1"}}})
        out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}})
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "I should build first."}}})
        out({"type": "stream_event", "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "name": "Bash"}}})
        out({"type": "assistant", "message": {"id": "a1", "content": [{"type": "thinking", "thinking": "I should build first."},
             {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "make\n  -j8"}}]}})
        out({"type": "control_request", "request_id": "cr1", "request": {"subtype": "hook_callback"}})
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "is_error": True,
             "content": "\nmake: *** No rule to make target\nmore"}]}})
        out({"type": "assistant", "message": {"id": "e0", "content": [{"type": "tool_use", "id": "e1", "name": "Edit",
             "input": {"file_path": "map.c", "old_string": "line three", "new_string": "line THREE"}}]}})
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "updated"}]},
             "tool_use_result": {"filePath": "map.c", "structuredPatch": [{"oldStart": 2, "oldLines": 3, "newStart": 2, "newLines": 3,
                 "lines": [" line two", "-line three", "+line THREE", " line four"]}]}})
        out({"type": "assistant", "message": {"id": "a2", "content": [{"type": "tool_use", "id": "g1", "name": "Agent", "input": {"description": "find the map loader"}}]}})
        out({"type": "assistant", "parent_tool_use_id": "g1", "message": {"id": "s1", "content": [{"type": "text", "text": "Looking at the loader."},
             {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "map.c"}}]}})
        out({"type": "user", "parent_tool_use_id": "g1", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "code"}]}})
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "g1", "content": "map.c:10"}]}})
        out({"type": "assistant", "message": {"id": "a3", "content": [{"type": "text", "text": "The loader is in map.c:10."}]}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "The loader is in map.c:10.", "session_id": sid,
             "usage": {"input_tokens": 1, "output_tokens": 1}}); return
    if "MULTI" in prompt:              # three API calls in one turn: the totals count the context three times
        out({"type": "assistant", "message": {"id": "c3", "content": [{"type": "text", "text": "done"}],
             "usage": {"input_tokens": 2, "cache_read_input_tokens": 120000, "cache_creation_input_tokens": 500, "output_tokens": 40}}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "done", "session_id": sid,
             "usage": {"input_tokens": 6, "cache_read_input_tokens": 350000, "cache_creation_input_tokens": 9000, "output_tokens": 300,
                       "iterations": [{"input_tokens": 2, "cache_read_input_tokens": 120000, "cache_creation_input_tokens": 500, "output_tokens": 40}]},
             "modelUsage": {"claude-haiku-5-5": {"contextWindow": 1000000}, "claude-other": {"contextWindow": 200000}}}); return
    out({"type": "assistant", "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "Let me look."},
         {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.txt"}}]}})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "hello"}]}})
    if partial:
        out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2"}}})
        for piece in ("The file ", "says hello."):
            out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": piece}}})
    out({"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "The file says hello."}]}})
    if partial:
        out({"type": "stream_event", "event": {"type": "message_stop"}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "The file says hello.", "session_id": sid,
         "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 0}})
    out({"type": "system", "subtype": "task_summary", "detail": None, "session_id": sid})   # trails every real result
def compact():
    out({"type": "system", "subtype": "init", "session_id": sid})
    if "--disable-slash-commands" in args:
        out({"type": "result", "subtype": "success", "result": "/compact isn't available in this environment.", "session_id": sid}); return
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "prompt": "/compact", "pid": os.getpid(), "compact": True}) + "\n")
    out({"type": "system", "subtype": "compact_boundary", "session_id": sid})
    out({"type": "result", "subtype": "success", "result": "", "session_id": sid})
if "--input-format" in args:           # kept open: one JSON message per line until stdin closes
    for line in sys.stdin:
        if line.strip():
            d = json.loads(line)
            if d.get("type") == "control_response":   # Omni's answer to a control_request
                with log.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"control_response": d["response"]}) + "\n")
                continue
            c = d["message"]["content"]
            compact() if isinstance(c, str) and c.startswith("/compact") else turn(c)
else:
    turn(sys.stdin.read())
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

    def test_later_turns_go_to_the_same_open_claude(self):
        s = self.session_with()
        s.prompt("first")
        s.prompt("second")
        first, second = self.calls()
        self.assertEqual(first["pid"], second["pid"])                                    # one program, no restart
        self.assertIn("--input-format", first["args"])
        self.assertIn("--include-partial-messages", first["args"])
        self.assertNotIn("--resume", first["args"])
        self.assertEqual(second["prompt"], "second")                                     # only the new message
        self.assertEqual([b["text"] for b in self.assistant(s)["content"] if b["type"] == "text"],
                         ["The file says hello."])                                       # pieces, not doubled

    def test_after_a_restart_the_claude_session_is_resumed(self):
        s = self.session_with()
        s.prompt("first question")
        saved = json.loads((Path(s.agent_dir) / claude_cli.STORE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(saved[s.sessions.session_id]["claude"], "sess-123")
        claude_cli.forget_sessions()                                                     # as after restarting Omni
        s.prompt("follow up")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], "sess-123")
        self.assertEqual(second["prompt"], "follow up")                                  # no transcript needed

    def test_a_new_claude_session_mid_conversation_gets_the_transcript(self):
        s = self.session_with()
        s.prompt("first question")
        claude_cli.forget_sessions()
        (Path(s.agent_dir) / claude_cli.STORE_FILE).unlink()                             # nothing saved to resume
        s.prompt("follow up")
        p = self.calls()[1]["prompt"]
        self.assertIn("User: first question", p)
        self.assertIn("Assistant: The file says hello.", p)
        self.assertTrue(p.endswith("Now: follow up"))

    def test_messages_added_after_yours_do_not_replace_it(self):
        ctx = {"messages": [{"role": "user", "content": "first"}, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                            {"role": "user", "content": "did the changes work?"},
                            {"role": "user", "content": [{"type": "text", "text": "Reminder from an extension."}]}]}
        self.assertEqual(claude_cli.turn_prompt(ctx, resuming=True), "did the changes work?\n\nReminder from an extension.")
        fresh = claude_cli.turn_prompt(ctx, resuming=False)
        self.assertTrue(fresh.endswith("Now: did the changes work?\n\nReminder from an extension."))
        self.assertIn("User: first", fresh)
        self.assertNotIn("User: did the changes", fresh)

    def test_the_compaction_nudge_is_not_sent_to_claude_code(self):
        s = self.session_with()
        gate = {"message": {"customType": "auto-compact-gate", "content": "URGENT: call cycle_memory", "display": False}}
        with unittest.mock.patch.object(s, "emit", side_effect=lambda name, *a, **k: gate if name == "before_agent_start" else None):
            s.prompt("are you there?")
        self.assertEqual(self.calls()[0]["prompt"], "are you there?")
        self.assertFalse(any("auto-compact-gate" in json.dumps(e) for e in s.sessions.entries))

    def test_conversations_that_start_alike_stay_apart(self):
        a, b = self.session_with(), self.session_with()
        a.prompt("hi")
        b.prompt("hi")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertNotIn("--resume", second["args"])

    def test_changed_settings_restart_claude_on_the_same_session(self):
        s = self.session_with()
        s.prompt("first")
        s.set_thinking_level("high")
        s.prompt("second")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], "sess-123")
        self.assertEqual(second["prompt"], "second")

    def test_idle_programs_are_closed(self):
        s = self.session_with(idleMinutes=0)
        s.prompt("first")
        s.prompt("second")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertIn("--resume", second["args"])

    def test_stopping_a_turn_closes_claude_and_the_next_one_resumes(self):
        from src.pi.ai.stream import AbortedError
        work = Path(tempfile.mkdtemp(prefix="omni-claude-stop-"))
        sig = type("Signal", (), {"aborted": False})()
        opts = {"claudeCli": {"path": str(self.exe)}, "cwd": str(work), "agentDir": str(work), "sessionKey": "conv-1"}
        model = {"id": "haiku", "api": "claude-cli", "provider": "claude-cli"}
        list(claude_cli.stream_claude_cli(model, {"messages": [{"role": "user", "content": "first"}]}, opts))
        events = claude_cli.stream_claude_cli(model, {"messages": [{"role": "user", "content": "first"},
                                                                    {"role": "user", "content": "SLOW"}]}, {**opts, "signal": sig})
        self.assertEqual(next(events)["type"], "start")
        sig.aborted = True
        with self.assertRaises(AbortedError):
            list(events)
        self.assertEqual(claude_cli._LIVE, {})
        list(claude_cli.stream_claude_cli(model, {"messages": [{"role": "user", "content": "again"}]}, opts))
        last = self.calls()[-1]
        self.assertEqual(last["args"][last["args"].index("--resume") + 1], "sess-123")

    def test_usage_is_the_last_call_and_the_window_is_claude_codes(self):
        s = self.session_with(compactWindow=0)
        s.prompt("MULTI step")
        m = self.assistant(s)
        self.assertEqual((m["usage"]["input"], m["usage"]["cacheRead"], m["usage"]["cacheWrite"], m["usage"]["output"]),
                         (2, 120000, 500, 40))                                           # what the context holds now
        self.assertEqual(m["turnUsage"], {"input": 6, "output": 300, "cacheRead": 350000, "cacheWrite": 9000})
        self.assertEqual(m["contextWindow"], 1000000)
        u = s.context_usage()
        self.assertEqual(u["contextWindow"], 1000000)
        self.assertLess(u["percent"], 15)                                                # not 35% of 1M, not 175% of 200k
        self.assertEqual(s.totals()["cacheRead"], 350000)                               # totals still count everything

    def test_pasted_images_reach_claude_code(self):
        s = self.session_with()
        s.prompt("what is in this picture?", images=[{"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}])
        call = self.calls()[0]
        self.assertEqual((call["prompt"], call["images"]), ("what is in this picture?", ["image/png"]))
        s.prompt("thanks")
        self.assertEqual(self.calls()[1]["images"], [])                                   # only the new message's

    def test_the_profile_prompt_follows_claude_codes_own(self):
        (Path(self.agent) / "APPEND_SYSTEM.md").write_text("Always answer in English.", encoding="utf-8")
        s = self.session_with(appendSystemPrompt="Be terse.")
        s.prompt("hi")
        call = self.calls()[0]
        self.assertNotIn("--append-system-prompt", call["args"])                          # one file with both
        self.assertTrue(call["system_append"].startswith("Be terse.\n\nAlways answer in English."))
        self.assertIn("mcp__omni__", call["system_append"])                               # tcoder bridges tools
        (Path(self.agent) / "APPEND_SYSTEM.md").write_text("Changed.", encoding="utf-8")
        s.prompt("again")
        self.assertEqual(self.calls()[1]["pid"], call["pid"])          # recorded per conversation: no restart for it
        off = self.session_with(profilePrompt=False, efficiencyNote=False, appendSystemPrompt="Be terse.")
        off.prompt("hi")
        args = self.calls()[2]["args"]
        self.assertEqual(args[args.index("--append-system-prompt") + 1], "Be terse.")
        self.assertNotIn("--append-system-prompt-file", args)

    def test_omni_tools_are_offered_without_a_window(self):
        s = self.session_with()                                                          # tcoder: todo, task, ask, fetch
        s.prompt("hi")
        args = self.calls()[0]["args"]
        self.assertIn("--mcp-config", args)
        self.assertNotIn("--permission-prompt-tool", args)                               # nobody to ask headless
        names = [t.name for t in s.claude_bridged_tools()]
        self.assertTrue({"todo", "fetch"} <= set(names))
        self.assertFalse({"read", "bash", "edit", "write", "codemode", "tool_search"} & set(names))
        off = self.session_with(omniTools=False, controlTools=False)                     # omni_status/command/task off too
        off.prompt("hi")
        self.assertNotIn("--mcp-config", self.calls()[1]["args"])
        some = self.session_with(omniTools=["fetch"])
        self.assertEqual([t.name for t in some.claude_bridged_tools()], ["fetch"])

    def test_a_different_tool_set_restarts_claude_on_the_same_session(self):
        s = self.session_with(omniTools=["todo"])
        s.prompt("first")
        orig = s.settings.get
        s.settings.get = lambda k, d=None: {"path": str(self.exe), "omniTools": ["todo", "fetch"]} if k == "claudeCli" else orig(k, d)
        s.prompt("second")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], "sess-123")

    def test_token_limits_and_the_scout_subagent(self):
        env = claude_cli.build_env({}, {})
        self.assertEqual((env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"],
                          env["BASH_MAX_OUTPUT_LENGTH"], env["MAX_MCP_OUTPUT_TOKENS"]), ("200000", "1", "20000", "10000"))
        self.assertEqual(claude_cli.build_env({"compactWindow": 50000}, {})["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "100000")
        args = claude_cli.build_args("opus", {"scoutModel": "sonnet"}, None)
        agents = json.loads(args[args.index("--agents") + 1])
        self.assertEqual(agents["scout"]["model"], "sonnet")
        self.assertNotIn("--agents", claude_cli.build_args("opus", {"subagents": False}, None))
        s = self.session_with()
        s.prompt("MULTI step")
        self.assertEqual(self.assistant(s)["contextWindow"], 200000)                    # % = how close to compaction
        self.assertIn("scout", self.calls()[0]["system_append"])                        # the efficiency note

    def test_compact_compacts_the_claude_code_session(self):
        s = self.session_with(minimal=True)
        self.assertIsNone(s.compact())                                                   # no Claude Code session yet
        s.prompt("first")
        e = s.compact("keep the plan")
        self.assertIsNotNone(e)
        run = [c for c in self.calls() if c.get("compact")][0]
        self.assertEqual(run["args"][run["args"].index("--resume") + 1], "sess-123")
        self.assertNotIn("--disable-slash-commands", run["args"])                      # /compact needs them
        self.assertEqual(claude_cli._LIVE, {})                                         # next message resumes it
        s.prompt("after")
        last = self.calls()[-1]
        self.assertEqual((last["prompt"], last["args"][last["args"].index("--resume") + 1]), ("after", "sess-123"))
        self.assertFalse(s._should_compact())                                          # never Omni's own compaction

    def test_one_program_per_message_when_not_persistent(self):
        s = self.session_with(persistent=False, partialMessages=False)
        s.prompt("first")
        s.prompt("second")
        first, second = self.calls()
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertNotIn("--include-partial-messages", first["args"])
        self.assertEqual(second["args"][second["args"].index("--resume") + 1], "sess-123")
        self.assertEqual(second["prompt"], "second")
        self.assertEqual(self.assistant(s)["stopReason"], "stop")
        self.assertEqual(claude_cli._LIVE, {})

    def test_settings_become_claude_code_flags(self):
        s = self.session_with(permissionMode="acceptEdits", allowedTools=["Read", "Bash(git log *)"],
                              disallowedTools=["Bash(rm *)"], appendSystemPrompt="Be terse.")
        s.prompt("hi")
        args = self.calls()[0]["args"]
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
        self.assertTrue(self.calls()[0]["system_append"].startswith("Be terse."))
        i = args.index("--allowedTools")
        self.assertEqual(args[i + 1:i + 3], ["Read", "Bash(git log *)"])                # one argument per rule
        self.assertEqual(args[args.index("--disallowedTools") + 1], "Bash(rm *)")

    def test_thinking_level_becomes_effort(self):
        self.assertTrue(all(m["reasoning"] for m in self.session(profile="tcoder").registry.all() if m["provider"] == "claude-cli"))
        for level, effort in (("high", "high"), ("max", "max"), ("minimal", "low"), ("xhigh", "xhigh")):
            args = claude_cli.build_args("sonnet", {}, None, level)
            self.assertEqual(args[args.index("--effort") + 1], effort)
        off = claude_cli.build_args("sonnet", {}, None, "off")      # Claude Code cannot turn thinking off: least effort
        self.assertEqual(off[off.index("--effort") + 1], "low")
        self.assertNotIn("--effort", claude_cli.build_args("sonnet", {}, None, None))
        s = self.session_with()
        s.set_thinking_level("high")
        s.prompt("think hard")
        args = self.calls()[0]["args"]
        self.assertEqual(args[args.index("--effort") + 1], "high")

    def test_minimal_mode(self):
        args = claude_cli.build_args("sonnet", {"minimal": True}, None)
        for flag in ("--disable-slash-commands", "--strict-mcp-config"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--tools") + 1], "Bash,Read,Edit,Write,Glob,Grep,Agent")
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"disableAllHooks": True, "showThinkingSummaries": True})
        self.assertEqual(claude_cli.build_env({"minimal": True}, {})["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")
        kept = claude_cli.build_env({"minimal": True, "claudeMd": True}, {})          # minimal, with the project's CLAUDE.md
        self.assertNotIn("CLAUDE_CODE_DISABLE_CLAUDE_MDS", kept)
        self.assertEqual(kept["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
        plain = claude_cli.build_args("sonnet", {}, None)
        for flag in ("--disable-slash-commands", "--strict-mcp-config", "--tools"):
            self.assertNotIn(flag, plain)
        self.assertEqual(json.loads(plain[plain.index("--settings") + 1]), {"showThinkingSummaries": True})    # thinking text, not empty blocks
        self.assertNotIn("CLAUDE_CODE_DISABLE_CLAUDE_MDS", claude_cli.build_env({}, {}))

    def test_tools_settings_and_env_options(self):
        none = claude_cli.build_args("haiku", {"minimal": True, "tools": ""}, None)
        self.assertEqual(none[none.index("--tools") + 1], "")                        # every built-in tool off
        listed = claude_cli.build_args("haiku", {"tools": ["Read", "Grep"]}, None)
        self.assertEqual(listed[listed.index("--tools") + 1], "Read,Grep")
        merged = claude_cli.build_args("haiku", {"minimal": True, "settings": {"model": "x", "disableAllHooks": False}}, None)
        self.assertEqual(json.loads(merged[merged.index("--settings") + 1]), {"model": "x", "disableAllHooks": False, "showThinkingSummaries": True})  # yours wins
        sp = claude_cli.build_args("haiku", {"systemPrompt": "Only code."}, None)
        self.assertEqual(sp[sp.index("--system-prompt") + 1], "Only code.")
        env = claude_cli.build_env({"env": {"MY_FLAG": 1}, "compactWindow": 0, "bashOutputChars": 0, "mcpOutputTokens": 0,
                                    "backgroundTasks": True}, {"A": "b"})
        self.assertEqual(env, {"A": "b", "MY_FLAG": "1"})                                # every limit can be turned off

    def test_minimal_mode_reaches_the_real_process(self):
        s = self.session_with(minimal=True, env={"MY_FLAG": "yes"})
        s.prompt("hi")
        call = self.calls()[0]
        self.assertIn("--disable-slash-commands", call["args"])
        self.assertEqual(call["env"], {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "MY_FLAG": "yes"})
        i = call["args"].index("--tools")
        self.assertTrue(call["args"][i + 2].startswith("--"))                          # the list ends before the next flag

    def test_every_documented_permission_mode_is_accepted(self):
        for mode in ("default", "acceptEdits", "plan", "auto", "dontAsk", "bypassPermissions"):
            args = claude_cli.build_args("haiku", {"permissionMode": mode}, None)
            self.assertEqual(args[args.index("--permission-mode") + 1], mode)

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
            with unittest.mock.patch.object(claude_cli.shutil, "which", return_value=None), \
                    unittest.mock.patch.object(claude_cli.os.path, "expanduser", return_value=str(self.fake_dir)):
                s.prompt("hi")
        finally:
            if old is not None:
                os.environ["OMNI_CLAUDE_PATH"] = old
        self.assertIn("The claude program was not found", self.assistant(s)["errorMessage"])

    def test_the_native_install_folder_is_found_without_path(self):
        home = Path(tempfile.mkdtemp(prefix="omni-home-"))
        exe = home / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        with unittest.mock.patch.object(claude_cli.shutil, "which", return_value=None), \
                unittest.mock.patch.object(claude_cli.os.path, "expanduser", return_value=str(home)), \
                unittest.mock.patch.dict(os.environ, {"OMNI_CLAUDE_PATH": ""}):
            self.assertEqual(claude_cli.find_claude(), [str(exe)])

    def test_windows_shims_run_through_cmd(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        cmd = claude_cli.find_claude(str(self.exe))
        self.assertEqual(cmd[1:], ["/c", str(self.exe)])
        s = self.session_with(minimal=True)
        s.prompt("hi")
        self.assertEqual(json.loads(self.calls()[0]["settings"].removeprefix("FILE:")), {"disableAllHooks": True, "showThinkingSummaries": True})



class PickPort:
    def __init__(self, pick=None, confirm=True):
        self.pick, self.answer, self.notes, self.selects = pick, confirm, [], []

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def select(self, title, options, initial=None):
        self.selects.append((title, list(options), initial))
        return self.pick

    def confirm(self, title, message=""):
        return self.answer

    def __getattr__(self, name):
        return lambda *a, **k: None


class TestPermissionCommand(CapCase):
    def run_cmd(self, s, args="", **port):
        from src.pi.commands import Commands
        p = PickPort(**port)
        Commands(s, p).run("claude-permissions", args)
        return p

    def saved(self, s):
        return json.loads((Path(s.agent_dir) / "settings.json").read_text(encoding="utf-8")).get("claudeCli", {}).get("permissionMode")

    def test_picker_saves_the_choice(self):
        s = self.session(profile="tcoder")
        p = self.run_cmd(s, pick=1)                                                     # acceptEdits
        title, options, initial = p.selects[0]
        self.assertEqual(initial, 0)                                                    # current: default
        self.assertTrue(options[1].strip().startswith("acceptEdits"))
        self.assertEqual(self.saved(s), "acceptEdits")
        self.assertEqual(s.settings.get("claudeCli")["permissionMode"], "acceptEdits")   # in effect at once
        self.assertEqual(p.notes[-1][0], "success")
        self.assertTrue(self.run_cmd(s, pick=None).selects[0][1][1].startswith("● acceptEdits"))   # marks the current one

    def test_argument_and_errors(self):
        s = self.session(profile="tcoder")
        self.run_cmd(s, "auto")
        self.assertEqual(self.saved(s), "auto")
        self.run_cmd(s, "plan")
        self.assertEqual(self.saved(s), "plan")
        p = self.run_cmd(s, "yolo")
        self.assertEqual(p.notes[-1][0], "error")
        self.assertEqual(self.saved(s), "plan")

    def test_bypass_from_the_picker_asks_first(self):
        s = self.session(profile="tcoder")
        self.run_cmd(s, pick=5, confirm=False)
        self.assertIsNone(self.saved(s) if (Path(s.agent_dir) / "settings.json").exists() else None)
        self.run_cmd(s, pick=5, confirm=True)
        self.assertEqual(self.saved(s), "bypassPermissions")

    def test_claude_minimal_command(self):
        from src.pi.commands import Commands
        s = self.session(profile="tcoder")
        p = PickPort()
        Commands(s, p).run("claude-minimal", "")
        self.assertIn("minimal mode is off", p.notes[-1][1])
        Commands(s, p).run("claude-minimal", "on")
        self.assertIs(json.loads((Path(s.agent_dir) / "settings.json").read_text(encoding="utf-8"))["claudeCli"]["minimal"], True)
        self.assertIn("Tools: Bash,Read,Edit,Write,Glob,Grep,Agent", (Commands(s, p).run("claude-minimal", "status"), p.notes[-1][1])[1])
        Commands(s, p).run("claude-minimal", "off")
        self.assertIs(s.settings.get("claudeCli")["minimal"], False)
        Commands(s, p).run("claude-minimal", "maybe")
        self.assertEqual(p.notes[-1][0], "error")

    def test_other_settings_are_kept(self):
        s = self.session(profile="tcoder")
        s.settings.set_global("claudeCli", {"path": "C:/x/claude.cmd", "allowedTools": ["Read"]})
        self.run_cmd(s, "dontAsk")
        cfg = json.loads((Path(s.agent_dir) / "settings.json").read_text(encoding="utf-8"))["claudeCli"]
        self.assertEqual(cfg, {"path": "C:/x/claude.cmd", "allowedTools": ["Read"], "permissionMode": "dontAsk"})


class TestClaudeCliVisibility(Round):
    """What Omni shows while Claude Code works: its reasoning, each tool with its outcome, subagents, and activity."""

    def test_tools_results_subagents_and_activity(self):
        s = self.session_with()
        acts = []
        s.subscribe(lambda ev: acts.append(ev["assistantMessageEvent"]["activity"]) if ev.get("type") == "message_update"
                    and (ev.get("assistantMessageEvent") or {}).get("type") == "activity" else None)
        s.prompt("ACTIVITY please")
        m = self.assistant(s)
        thoughts = "".join(b.get("thinking", "") for b in m["content"] if b["type"] == "thinking")
        texts = [b["text"] for b in m["content"] if b["type"] == "text"]
        self.assertEqual(texts, ["The loader is in map.c:10."])                   # a subagent's words are not the answer
        self.assertIn("I should build first.\n▸ Bash: make -j8  ✗ ", thoughts)   # its result on the tool's own line
        self.assertIn("make: *** No rule to make target", thoughts)              # first line of the error
        self.assertIn("▸ Agent(general): find the map loader\n", thoughts)
        self.assertIn("▸ Edit: map.c  ✓ ", thoughts)                             # an edit: exact counts and the lines
        self.assertIn(" · +1 −1\n  ┊  2 line two\n  ┊- 3 line three\n  ┊+ 3 line THREE\n  ┊  4 line four\n", thoughts)
        self.assertIn("  ↳ Looking at the loader.\n  ↳ ▸ Read: map.c  ✓ ", thoughts)  # the subagent, indented
        self.assertIn("· 1 line\n", thoughts)                                    # what the tool returned
        phases = [a["phase"] for a in acts]
        for want in ("requesting", "thinking", "preparing", "tool"):
            self.assertIn(want, phases)
        self.assertTrue(any(a["tool"].startswith("Bash: make") and a["toolSince"] for a in acts))
        self.assertTrue(any(a["summary"] == "Building the game" for a in acts))
        self.assertEqual(acts[-1]["tools"], 0)                                   # nothing left running
        answered = [c["control_response"] for c in self.calls() if "control_response" in c]
        self.assertEqual([(a["request_id"], a["subtype"]) for a in answered], [("cr1", "error")])   # never left waiting
        self.assertIn("--forward-subagent-text", self.calls()[0]["args"])

    def test_profile_claude_settings_and_unbridged_context_tools(self):
        (self.profiles / "tgame.json").write_text(json.dumps({
            "name": "tgame", "extends": "lean", "capabilities": ["todo", "checkpoint", "task"],
            "claudeCli": {"omniTools": ["todo", "checkpoint"], "agents": {"dev": {"description": "d", "prompt": "p"}}}}))
        s = self.session(profile="tgame", model="claude-cli/haiku")
        s.settings.get = (lambda orig: (lambda k, d=None: {"path": str(self.exe), "agents": {"mine": {"description": "m", "prompt": "q"}}}
                                        if k == "claudeCli" else orig(k, d)))(s.settings.get)
        cc = s.claude_cli_settings()
        self.assertEqual(cc["path"], str(self.exe))                              # settings.json still applies
        self.assertEqual(set(cc["agents"]), {"dev", "mine"})                     # both sets of subagents
        self.assertEqual([t.name for t in s.claude_bridged_tools()], ["todo"])   # checkpoint edits only Omni's copy
        s.prompt("hi")
        args = self.calls()[0]["args"]
        agents = args[args.index("--agents") + 1]
        agents = json.loads(Path(agents).read_text(encoding="utf-8") if os.path.isfile(agents) else agents)
        self.assertEqual(set(agents), {"scout", "dev", "mine"})

    def test_steering_goes_into_the_running_turn(self):
        import threading, time
        s = self.session_with()
        th = threading.Thread(target=s.prompt, args=("PAUSE one",))
        th.start()
        for _ in range(100):                       # until the turn is running
            if s.is_streaming and claude_cli._LIVE.get(str(s.sessions.session_id)) and \
                    claude_cli._LIVE[str(s.sessions.session_id)].in_turn:
                break
            time.sleep(0.05)
        self.assertTrue(s.steer("also two"))       # written to claude now, not queued for later
        self.assertEqual(s.steer_queue, [])
        th.join(60)
        first, second = self.calls()[:2]
        self.assertEqual((first["prompt"], second["prompt"]), ("PAUSE one", "also two"))
        self.assertEqual(first["pid"], second["pid"])
        m = self.assistant(s)
        thoughts = "".join(b.get("thinking", "") for b in m["content"] if b["type"] == "thinking")
        self.assertIn("↪ continuing with your message", thoughts)   # the turn it started belongs to this answer
        roles = [(e["message"]["role"], e["message"].get("steered")) for e in s.sessions.entries if e["type"] == "message"]
        self.assertEqual(roles[-2:], [("user", True), ("assistant", None)])
        s.prompt("three")                          # nothing left over: the next message gets its own answer
        self.assertEqual(self.calls()[-1]["prompt"], "three")
        self.assertEqual(len(self.calls()), 3)

    def test_steering_without_a_running_turn_is_queued(self):
        s = self.session_with()
        events = []
        s.subscribe(lambda ev: events.append(ev) if ev.get("type") == "queue_update" else None)
        self.assertFalse(s.steer("later"))
        self.assertEqual(len(s.steer_queue), 1)
        self.assertEqual(len(s._take_steering()), 1)
        self.assertEqual(events[-1]["steering"], 0)                 # the window's count goes back down

    def test_the_plan_is_shown_step_by_step(self):
        from src.pi.ai.stream import _Builder
        b = _Builder({"id": "x"})
        f = claude_cli._Feed(b, "")
        todos = [{"content": "Read the loader", "status": "in_progress", "activeForm": "Reading the loader"},
                 {"content": "Write tests", "status": "pending"}, {"content": "Ship", "status": "pending"}]
        evs = f.tool_start({"type": "tool_use", "id": "p1", "name": "TodoWrite", "input": {"todos": todos}}, False)
        first = b.content[-1]["thinking"]
        self.assertIn("☰ plan 0/3 done\n   ▸ 1. Read the loader\n   ☐ 2. Write tests\n   ☐ 3. Ship\n", first)
        self.assertEqual(evs[-1]["activity"]["plan"][0]["status"], "in_progress")
        f.tool_end({"tool_use_id": "p1", "content": "ok"})
        todos[0]["status"], todos[1]["status"] = "completed", "in_progress"
        f.tool_start({"type": "tool_use", "id": "p2", "name": "TodoWrite", "input": {"todos": todos}}, False)
        self.assertIn("☰ plan 1/3 done · ✓ Read the loader · now step 2: Write tests\n", b.content[-1]["thinking"])
        f.tool_start({"type": "tool_use", "id": "p3", "name": "mcp__omni__todo",            # Omni's todo, merged by id
                      "input": {"todos": [{"id": "a", "content": "One", "status": "in_progress"}]}}, False)
        self.assertEqual([t["content"] for t in f.plan], ["One"])

    def test_edits_show_their_diff(self):
        from src.pi.ai.stream import _Builder
        def run(result, args, name="Edit", lines=claude_cli.DIFF_PREVIEW_LINES):
            b = _Builder({"id": "x"})
            f = claude_cli._Feed(b, "", lines)
            f.tool_start({"type": "tool_use", "id": "t", "name": name, "input": args}, False)
            f.tool_end({"tool_use_id": "t", "content": "ok"}, result)
            return b.content[-1]["thinking"]
        patch = {"structuredPatch": [{"oldStart": 10, "oldLines": 3, "newStart": 10, "newLines": 14,
                                      "lines": [" a"] + [f"+new {i}" for i in range(12)] + ["-old", " b"]}]}
        out = run(patch, {"file_path": "x.c", "old_string": "old", "new_string": "new"})
        self.assertIn(" · +12 −1\n", out)
        self.assertIn("  ┊  10 a\n  ┊+ 11 new 0\n", out)
        self.assertIn("  ┊… 3 more changed lines\n", out)                       # 10 shown of 13
        created = run({"type": "create", "content": "x\ny\n", "structuredPatch": []}, {"file_path": "n.c", "content": "x\ny\n"}, "Write")
        self.assertIn(" · +2\n  ┊+ 1 x\n  ┊+ 2 y\n", created)
        fallback = run(None, {"file_path": "x.c", "old_string": "a\nb", "new_string": "a\nB"})   # no patch sent: from the call
        self.assertIn(" · +1 −1\n  ┊-   b\n  ┊+   B\n", fallback)
        counts_only = run(patch, {"file_path": "x.c"}, lines=0)
        self.assertIn(" · +12 −1\n", counts_only)
        self.assertNotIn("┊", counts_only)

    def test_tool_lines_say_what_each_call_does(self):
        L = claude_cli._tool_label
        cwd = os.path.abspath("proj")
        self.assertEqual(L({"name": "Read", "input": {"file_path": os.path.join(cwd, "src", "a.c"), "offset": 10, "limit": 5}}, cwd),
                         "Read: src/a.c:10-14")
        self.assertEqual(L({"name": "Edit", "input": {"file_path": "a.c", "old_string": "x\ny", "new_string": "z"}}), "Edit: a.c")
        self.assertEqual(L({"name": "Bash", "input": {"command": "make\n -j8", "description": "Build"}}), "Bash: make -j8  — Build")
        self.assertEqual(L({"name": "Grep", "input": {"pattern": "load", "path": "src", "glob": "*.c"}}), "Grep: /load/ in src glob=*.c")
        self.assertEqual(L({"name": "mcp__omni__todo", "input": {}}), "omni todo")
        self.assertEqual(claude_cli._result_text({"content": "Exit code 2\nmake: no rule"}), "Exit code 2 · make: no rule")
        self.assertEqual(claude_cli._result_stats("Bash", {"content": "a\nb\n"}), "2 lines of output")

    def test_shipped_gamedev_profile_defines_the_subagents_it_names(self):
        prof = json.loads((ROOT / "profiles" / "gamedev.json").read_text(encoding="utf-8"))
        agents = prof["claudeCli"]["agents"]
        for name in ("sonnet-dev", "haiku-worker", "opus-architect"):
            self.assertIn(name, prof["prompt_append"])
            self.assertTrue(agents[name]["description"] and agents[name]["prompt"] and agents[name]["model"])


class TestTurnActivity(unittest.TestCase):
    """What Claude Code reports besides the model's stream: background tasks, retries, limits, the turn's summary."""

    def feed(self):
        from src.pi.ai.stream import _Builder
        b = _Builder({"id": "x"})
        return b, claude_cli._Feed(b, "")

    def test_background_tasks_retries_limits_and_needs_action(self):
        b, f = self.feed()
        f.system({"subtype": "task_started", "task_id": "t1", "is_backgrounded": True, "description": "npm run dev"})
        self.assertEqual(f.activity_now()["background"], ["npm run dev"])
        f.system({"subtype": "task_started", "task_id": "t2", "is_backgrounded": False, "description": "ls"})
        f.system({"subtype": "api_retry", "attempt": 2, "max_retries": 10, "retry_delay_ms": 4000, "error": "overloaded"})
        self.assertEqual(f.activity_now()["retry"], "API retry 2/10 in 4.0s (overloaded)")
        f.system({"subtype": "thinking_tokens", "estimated_tokens": 240})
        self.assertEqual(f.activity_now()["thinkTokens"], 240)
        f.system({"subtype": "task_notification", "task_id": "t1", "status": "completed"})
        self.assertEqual(f.activity_now()["background"], [])
        self.assertEqual(f.rate_limit({"status": "allowed", "rateLimitType": "five_hour",
                                       "unifiedWindows": {"five_hour": {"utilization": 0.4}}}), [])
        f.rate_limit({"status": "allowed", "rateLimitType": "five_hour", "unifiedWindows": {"five_hour": {"utilization": 0.93}}})
        self.assertEqual(f.rate_limit({"status": "rejected", "rateLimitType": "five_hour"}), [])   # once a turn
        f.system({"subtype": "post_turn_summary", "needs_action": "Restart the dev server."})
        f.system({"subtype": "post_turn_summary", "needs_action": ""})
        text = b.content[-1]["thinking"]
        self.assertIn("⧗ background: npm run dev\n", text)
        self.assertNotIn("background: ls", text)                                  # foreground tasks are tool lines
        self.assertIn("↻ API retry 2/10 in 4.0s (overloaded)\n", text)
        self.assertIn("✓ background done: npm run dev · ", text)
        self.assertIn("⚠ Claude 5-hour limit 93% used\n", text)
        self.assertIn("⚑ needs you: Restart the dev server.\n", text)

    def test_the_turn_summary_counts_tools_edits_failures_and_cost(self):
        _b, f = self.feed()
        patch = {"filePath": "a.c", "structuredPatch": [{"oldStart": 1, "oldLines": 1, "newStart": 1, "newLines": 2,
                                                          "lines": ["-x", "+y", "+z"]}]}
        for i, (name, args, res, err) in enumerate([
                ("Edit", {"file_path": "a.c"}, patch, False), ("Edit", {"file_path": "a.c"}, patch, False),
                ("Read", {"file_path": "b.c"}, None, True), ("Bash", {"command": "make"}, None, False),
                ("mcp__omni__todo", {"action": "list"}, None, False)]):
            f.tool_start({"type": "tool_use", "id": str(i), "name": name, "input": args}, False)
            f.tool_end({"tool_use_id": str(i), "content": "ok", "is_error": err}, res)
        f.result({"num_turns": 4, "total_cost_usd": 0.0123, "usage": {"output_tokens": 1520},
                  "permission_denials": [{"tool_name": "Write"}]})
        line = f.summary_line()
        self.assertIn(" · 4 model calls · 5 tools: 2 Edit, 1 Bash, 1 Read, 1 todo · 1 file +4 −2 · 1 failed · "
                      "1 denied (Write) · 1.5k tokens out · $0.0123", line)
        self.assertEqual(f.activity_now()["edits"], [1, 4, 2])
        self.assertEqual(f.activity_now()["done"], 5)

    def test_a_finished_answer_carries_its_summary(self):
        from src.pi.tui.blocks import AssistantBlock, RenderCtx
        from src.pi.tui.theme import palette_for
        from src.pi.tui.text import strip
        m = {"role": "assistant", "content": [{"type": "text", "text": "Done."}],
             "turnSummary": "3.1s · 2 tools: 1 Edit, 1 Read · 1 file +4 −2"}
        lines = [strip(x) for x in AssistantBlock(m).lines(80, RenderCtx(palette_for("omni"), "omni", False, True))]
        self.assertIn("■ 3.1s · 2 tools: 1 Edit, 1 Read · 1 file +4 −2", lines)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
