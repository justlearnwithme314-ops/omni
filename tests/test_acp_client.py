"""OpenCode (ACP) as an Omni model and subagent, against a fake ACP agent."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _isolation  # noqa: E402,F401
from src.pi.ai import acp_client  # noqa: E402

FAKE = r'''
import json, sys, time, os
LOG = os.environ.get("FAKE_ACP_LOG")
def log(m):
    if LOG:
        open(LOG, "a", encoding="utf-8").write(json.dumps(m) + "\n")
def out(m):
    sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
def upd(sid, u):
    out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
CONFIG = [{"id": "model", "category": "model", "currentValue": "opencode/a",
           "options": [{"value": "opencode/a", "name": "OpenCode / Model A"}, {"value": "opencode/b", "name": "OpenCode / Model B"}]},
          {"id": "effort", "category": "thought_level", "currentValue": "default",
           "options": [{"value": v} for v in ("low", "high", "max", "default")]}]
steered = []
pending_prompt = None
def handle(m):
    global pending_prompt
    log(m)
    meth, p, rid = m.get("method"), m.get("params") or {}, m.get("id")
    if meth == "initialize":
        out({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True,
             "sessionCapabilities": {"resume": {}}}, "_meta": {"steering": {"supported": True}}}})
    elif meth == "session/new":
        out({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "ses_new", "configOptions": CONFIG}})
    elif meth == "session/resume":
        if p.get("sessionId") == "ses_new":
            out({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": CONFIG}})
        else:
            out({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "no such session"}})
    elif meth == "session/set_config_option":
        for o in CONFIG:
            if o["id"] == p["configId"]:
                o["currentValue"] = p["value"]
        out({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": CONFIG}})
    elif meth == "_session/steering":
        steered.append(p["prompt"][0]["text"])
        out({"jsonrpc": "2.0", "id": rid, "result": {"outcome": "injected"}})
    elif meth == "session/prompt":
        sid = p["sessionId"]; text = p["prompt"][0]["text"]
        upd(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Let me look."}})
        upd(sid, {"sessionUpdate": "plan", "entries": [{"content": "Read a.py", "status": "completed", "priority": "high"},
                                                       {"content": "Fix x", "status": "in_progress", "priority": "high"}]})
        upd(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "name": "read", "title": "read", "kind": "read", "status": "pending", "rawInput": {}})
        upd(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "in_progress", "rawInput": {"path": "a.py"}})
        upd(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed",
                  "content": [{"type": "content", "content": {"type": "text", "text": "1: x = 1\n2: y = 2"}}]})
        if "PERMISSION" in text:
            out({"jsonrpc": "2.0", "id": "perm1", "method": "session/request_permission", "params": {"sessionId": sid,
                 "toolCall": {"toolCallId": "t9", "title": "rm -rf build", "kind": "execute", "rawInput": {"command": "rm -rf build"}},
                 "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow"},
                             {"optionId": "always", "kind": "allow_always", "name": "Always"},
                             {"optionId": "no", "kind": "reject_once", "name": "Reject"}]}})
            reply = json.loads(sys.stdin.readline()); log(reply)
        if "SLOW" in text:
            upd(sid, {"sessionUpdate": "tool_call", "toolCallId": "t2", "name": "shell", "title": "sleep 2", "kind": "execute",
                      "status": "in_progress", "rawInput": {"command": "sleep 2"}})
            t0 = time.time()
            import select, threading
            while time.time() - t0 < 2.0:      # read steering requests while the "command" runs
                line = sys.stdin.readline() if False else None
                time.sleep(0.05)
            upd(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t2", "status": "completed",
                      "content": [{"type": "content", "content": {"type": "text", "text": "(no output, exit code 0)"}}]})
        upd(sid, {"sessionUpdate": "tool_call", "toolCallId": "t3", "name": "edit", "title": "edit", "kind": "edit", "status": "pending"})
        upd(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t3", "status": "in_progress",
                  "rawInput": {"path": "a.py", "oldString": "x = 1", "newString": "x = 2"}})
        upd(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t3", "status": "completed",
                  "content": [{"type": "content", "content": {"type": "text", "text": "Edited a.py"}}],
                  "rawOutput": {"metadata": {"files": [{"file": "a.py", "patch": "--- a.py\n+++ a.py\n@@ -1,2 +1,2 @@\n-x = 1\n+x = 2\n y = 2\n"}]}}})
        upd("ses_child", {"sessionUpdate": "tool_call", "toolCallId": "c1", "name": "grep", "status": "in_progress", "rawInput": {"pattern": "TODO"}})
        upd("ses_child", {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Found 3 TODOs."}})
        upd(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done"}})
        upd(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": (" - steered: " + steered[-1]) if steered else "."}})
        upd(sid, {"sessionUpdate": "usage_update", "used": 9000, "size": 128000, "cost": {"amount": 0.0021, "currency": "USD"}})
        out({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 5000, "outputTokens": 80,
             "thoughtTokens": 20, "cachedReadTokens": 4000}}})
import threading, queue
q = queue.Queue()
def reader():
    for line in sys.stdin:
        if line.strip():
            q.put(json.loads(line))
    q.put(None)
# the prompt handler blocks; steering must still be answered meanwhile, so requests other than prompts run on this thread
def run_prompt(m):
    handle(m)
for line in iter(sys.stdin.readline, ""):
    if not line.strip():
        continue
    m = json.loads(line)
    if m.get("method") == "session/prompt" and "SLOW" in m["params"]["prompt"][0]["text"]:
        t = threading.Thread(target=run_prompt, args=(m,)); t.start()
        continue
    handle(m)
'''


class AcpCase(unittest.TestCase):
    def setUp(self):
        acp_client.close_all()
        self.dir = tempfile.mkdtemp()
        self.fake = Path(self.dir) / "fake_acp.py"
        self.fake.write_text(FAKE, encoding="utf-8")
        self.log = Path(self.dir) / "log.jsonl"
        os.environ["FAKE_ACP_LOG"] = str(self.log)
        self.settings = {"command": [sys.executable, str(self.fake)], "permissions": "allow"}

    def tearDown(self):
        acp_client.close_all()
        os.environ.pop("FAKE_ACP_LOG", None)

    def logged(self):
        return [json.loads(l) for l in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def run_turn(self, text, model="opencode/b", key="conv1", **extra):
        model_d = acp_client.catalog_entry("opencode-cli", model)
        opts = {"cwd": self.dir, "sessionKey": key, "agentDir": self.dir, "acpSettings": dict(self.settings), **extra}
        evs = list(acp_client.stream_acp(model_d, {"messages": [{"role": "user", "content": text}]}, opts))
        return evs, evs[-1]["message"]


class TestAcpProvider(AcpCase):
    def test_a_turn_streams_activity_diff_plan_subagent_usage_and_summary(self):
        evs, msg = self.run_turn("fix it", reasoning="high")
        thinking = "".join(b.get("thinking", "") for b in msg["content"] if b["type"] == "thinking")
        text = "".join(b.get("text", "") for b in msg["content"] if b["type"] == "text")
        self.assertEqual(text, "Done.")
        self.assertIn("Let me look.", thinking)
        self.assertIn("☰ plan 1/2 done\n   ✓ 1. Read a.py\n   ▸ 2. Fix x\n", thinking)
        self.assertIn("▸ Read: a.py  ✓ ", thinking)
        self.assertIn(" · 2 lines\n", thinking)
        self.assertIn("▸ Edit: a.py  ✓ ", thinking)
        self.assertIn(" · +1 −1\n  ┊- 1 x = 1\n  ┊+ 1 x = 2\n  ┊  2 y = 2\n", thinking)
        self.assertIn("  ↳ ▸ Grep: /TODO/", thinking)                         # OpenCode's subagent, indented
        self.assertIn("  ↳ Found 3 TODOs.\n", thinking)
        self.assertEqual(msg["contextWindow"], 128000)
        self.assertEqual(msg["usage"]["cacheRead"], 4000)
        self.assertEqual(msg["usage"]["output"], 100)
        self.assertEqual(msg["usage"]["input"], 9000 - 4000 - 100)            # what the context holds now
        self.assertIn("3 tools: 1 Edit, 1 Grep, 1 Read · 1 file +1 −1 · 100 tokens out · $0.0021", msg["turnSummary"])
        self.assertTrue(any(e["type"] == "activity" for e in evs))
        sent = self.logged()
        cfg = [(m["params"]["configId"], m["params"]["value"]) for m in sent if m.get("method") == "session/set_config_option"]
        self.assertEqual(cfg, [("model", "opencode/b"), ("effort", "high")])
        cache = json.loads((Path(self.dir) / "model-catalog-cache.json").read_text(encoding="utf-8"))
        self.assertEqual([m["id"] for m in cache["opencode-cli"]["models"]], ["opencode/a", "opencode/b"])
        self.assertEqual(cache["opencode-cli"]["models"][0]["name"], "Model A via OpenCode")

    def test_one_program_per_conversation_and_the_session_resumes_after_a_restart(self):
        self.run_turn("one")
        self.run_turn("two")
        sent = self.logged()
        self.assertEqual(sum(1 for m in sent if m.get("method") == "initialize"), 1)    # kept open
        self.assertEqual(sum(1 for m in sent if m.get("method") == "session/new"), 1)
        prompts = [m["params"]["prompt"][0]["text"] for m in sent if m.get("method") == "session/prompt"]
        self.assertEqual(prompts, ["one", "two"])
        acp_client.close_all()                                                   # Omni restarts
        self.run_turn("three")
        sent = self.logged()
        self.assertEqual([m["params"]["sessionId"] for m in sent if m.get("method") == "session/resume"], ["ses_new"])
        self.assertEqual(sum(1 for m in sent if m.get("method") == "session/new"), 1)

    def test_permission_questions_are_answered_by_policy_or_by_you(self):
        self.run_turn("PERMISSION please")
        reply = next(m for m in self.logged() if m.get("id") == "perm1" and "result" in m)
        self.assertEqual(reply["result"]["outcome"], {"outcome": "selected", "optionId": "once"})
        acp_client.close_all()
        self.log.unlink()
        asked = []

        def approver(title, args, kind):
            asked.append((title, args.get("command"), kind))
            return {"behavior": "deny"}
        self.settings["permissions"] = "ask"
        self.run_turn("PERMISSION again", key="conv2", acpApprover=approver)
        self.assertEqual(asked, [("rm -rf build", "rm -rf build", "execute")])
        reply = next(m for m in self.logged() if m.get("id") == "perm1" and "result" in m)
        self.assertEqual(reply["result"]["outcome"]["optionId"], "no")

    def test_steering_goes_into_the_running_turn(self):
        import threading
        res = {}

        def go():
            res["evs"], res["msg"] = self.run_turn("SLOW job", key="steer1")
        t = threading.Thread(target=go)
        t.start()
        deadline = time.time() + 10
        ok = False
        while time.time() < deadline and not ok:
            time.sleep(0.2)
            ok = acp_client.steer_live("opencode-cli", "steer1", "use BANANA")
        t.join(20)
        self.assertTrue(ok)
        text = "".join(b.get("text", "") for b in res["msg"]["content"] if b["type"] == "text")
        self.assertEqual(text, "Done - steered: use BANANA")
        thinking = "".join(b.get("thinking", "") for b in res["msg"]["content"] if b["type"] == "thinking")
        self.assertIn("✉ OpenCode got your message\n", thinking)
        self.assertFalse(acp_client.steer_live("opencode-cli", "steer1", "too late"))   # nothing running: queue it

    def test_run_task_is_a_fresh_one_off_session(self):
        res = acp_client.run_task("opencode-cli", "opencode/a", "do a job", self.dir, settings=self.settings)
        self.assertEqual(res["text"], "Done.")
        self.assertIn("1 file +1 −1", res["summary"])
        self.assertEqual(acp_client._LIVE, {})                                   # nothing kept open

    def test_helpers(self):
        b = acp_client.tool_block({"toolCallId": "x", "name": "shell", "title": "npm test", "rawInput": {}})
        self.assertEqual((b["name"], b["input"]["command"]), ("Bash", "npm test"))
        b = acp_client.tool_block({"toolCallId": "x", "name": "grep", "rawInput": {"pattern": "a", "include": "*.py"}})
        self.assertEqual(b["input"], {"pattern": "a", "glob": "*.py"})
        hunks = acp_client._hunks("@@ -3,2 +3,3 @@\n a\n-b\n+c\n+d\n")
        self.assertEqual(hunks, [{"oldStart": 3, "oldLines": 2, "newStart": 3, "newLines": 3, "lines": [" a", "-b", "+c", "+d"]}])
        r = acp_client.edit_result({"content": [{"type": "diff", "path": "n.py", "oldText": None, "newText": "a\nb\n"}]})
        self.assertEqual(r["filePath"], "n.py")
        self.assertEqual(r["structuredPatch"][0]["lines"], ["+a", "+b"])


class TestOpencodeInOmni(AcpCase):
    def session(self, **settings):
        from src.pi.agent import AgentSession, SessionOptions
        ad = tempfile.mkdtemp()
        Path(ad, "settings.json").write_text(json.dumps({"opencodeCli": dict(self.settings, **settings)}))
        s = AgentSession(SessionOptions(cwd=self.dir, model="opencode-cli/opencode/a", agent_dir=ad, no_extensions=True))
        s.start()
        return s

    def test_omni_runs_a_turn_with_an_opencode_model(self):
        s = self.session()
        self.assertEqual((s.model["provider"], s.model["id"], s.model["api"]), ("opencode-cli", "opencode/a", "acp"))
        s.prompt("hello")
        msgs = [m for m in s.messages() if m.get("role") == "assistant"] if hasattr(s, "messages") else \
            [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message" and e["message"]["role"] == "assistant"]
        self.assertEqual("".join(b.get("text", "") for b in msgs[-1]["content"] if b["type"] == "text"), "Done.")
        self.assertTrue(msgs[-1].get("turnSummary"))

    def test_opencode_task_tool(self):
        from src.pi import caps
        caps.load_builtin()
        tool = caps.CAPABILITIES["opencode"].tools(self.session())["opencode_task"]
        updates = []
        res = tool.execute("id1", {"prompt": "do a job", "model": "opencode-cli/opencode/a"}, on_update=updates.append)
        text = res["content"][0]["text"]
        self.assertTrue(text.startswith("Done."))
        self.assertIn("— OpenCode (opencode/a)", text)
        self.assertIn("▸ Edit: a.py", text)
        self.assertEqual(res["details"]["model"], "opencode/a")


if __name__ == "__main__":
    unittest.main()
