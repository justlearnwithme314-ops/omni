"""Comprehensive offline unit & integration tests for OpenCode compatibility, snapshots, plugin shim, and HTTP/SSE server."""
from __future__ import annotations

import atexit
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

_BOOT_TMP = tempfile.mkdtemp(prefix="omni-oc-boot-")
os.environ["OMNI_PI_AGENT_DIR"] = os.path.join(_BOOT_TMP, "agent")
os.environ["OMNI_AUTH_DB"] = os.path.join(_BOOT_TMP, "auth.db")
atexit.register(shutil.rmtree, _BOOT_TMP, True)

from src.pi import caps as capmod  # noqa: E402
from src.pi.agent import AgentSession, SessionOptions  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import opencode_compat as oc  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.extensions.bridge import MIN_NODE, node_executable, node_version  # noqa: E402
from src.pi.modes import HeadlessUI  # noqa: E402
from src.pi.opencode_server import OpenCodeServer, attach_client  # noqa: E402
from src.pi.tools.base import ToolContext, ToolError  # noqa: E402


def _node_ok() -> bool:
    n = node_executable()
    v = node_version(n) if n else None
    return bool(v and v >= MIN_NODE)


class FakePort:
    def __init__(self):
        self.notes = []

    def notify(self, text, level="info"):
        self.notes.append((level, str(text)))

    def select(self, *_a, **_k):
        return None

    def input(self, *_a, **_k):
        return None

    def reset_transcript(self):
        pass


class InteractiveUI:
    """Minimal interactive UI stand-in for testing `ask` permission prompts."""
    has_ui = True
    width, height = 100, 30

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.prompts = []

    def ext_select(self, title="", options=None, **_kw):
        self.prompts.append((title, list(options or [])))
        return self.answers.pop(0) if self.answers else None

    def ext_confirm(self, **_kw):
        return False

    def ext_notify(self, **_kw):
        pass


class OpenCodeTestCase(unittest.TestCase):
    ENV_KEYS = (
        "OMNI_PI_AGENT_DIR",
        "OMNI_AUTH_DB",
        "OMNI_PROFILES_DIR",
        "OMNI_OPENCODE_CONFIG_DIR",
        "OPENCODE_CONFIG",
        "OMNI_SERVER_USERNAME",
        "OMNI_SERVER_PASSWORD",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        self._tmp = Path(tempfile.mkdtemp(prefix="omni-opencode-test-"))
        self.dir = self._tmp / "workspace"
        self.agent = self._tmp / "agent"
        self.profiles = self._tmp / "profiles"
        self.oc_global = self._tmp / "opencode_global"
        self.auth_db = self._tmp / "agent_auth.db"
        for d in (self.dir, self.agent, self.profiles, self.oc_global):
            d.mkdir(parents=True, exist_ok=True)
        (self.dir / "a.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.dir / "src").mkdir()
        (self.dir / "src" / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")

        os.environ["OMNI_PI_AGENT_DIR"] = str(self.agent)
        os.environ["OMNI_AUTH_DB"] = str(self.auth_db)
        os.environ["OMNI_PROFILES_DIR"] = str(self.profiles)
        os.environ["OMNI_OPENCODE_CONFIG_DIR"] = str(self.oc_global)
        os.environ.pop("OPENCODE_CONFIG", None)
        os.environ.pop("OMNI_SERVER_USERNAME", None)
        os.environ.pop("OMNI_SERVER_PASSWORD", None)

        capmod.load_builtin()
        for c in oc.CAPABILITIES:
            capmod.register(c)
        Faux.queue, Faux.requests = [], []
        self._sessions = []

    def tearDown(self):
        for s in self._sessions:
            try:
                s.shutdown()
            except Exception:
                pass
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)

    def session(self, **kw) -> AgentSession:
        ui = kw.pop("ui", None) or HeadlessUI()
        opts = dict(
            cwd=str(self.dir),
            agent_dir=str(self.agent),
            model="faux/faux-1",
            no_extensions=True,
            no_mcp=True,
            mode="print",
            approve=True,
        )
        opts.update(kw)
        s = AgentSession(SessionOptions(**opts), ui=ui)
        s.start()
        self._sessions.append(s)
        return s

    @staticmethod
    def call(s: AgentSession, tool: str, args: dict):
        t = s.all_tools()[tool]
        try:
            return t.execute("tc1", args, None, None, ToolContext(cwd=s.cwd, session=s))
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}

    @staticmethod
    def text(res: dict) -> str:
        return "\n".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")


class TestConfigAndDiscovery(OpenCodeTestCase):
    def test_jsonc_parsing_preserves_strings_and_strips_comments_and_trailing_commas(self):
        raw = textwrap.dedent('''
            // top comment
            {
              /* block
                 comment */
              "url": "https://example.com//keep/*inside*/",
              "weird": "a, }",
              "arr": [1, 2, /* inner */ 3,],
              "permission": {
                "bash": {
                  "*": "ask",
                  "git status *": "allow", // inline comment
                },
              },
            }
        ''')
        parsed = oc.parse_jsonc(raw)
        self.assertEqual(parsed["url"], "https://example.com//keep/*inside*/")
        self.assertEqual(parsed["weird"], "a, }")
        self.assertEqual(parsed["arr"], [1, 2, 3])
        self.assertEqual(parsed["permission"]["bash"]["git status *"], "allow")

    def test_hierarchical_config_merge_and_trust_isolation(self):
        (self.oc_global / "config.json").write_text(json.dumps({
            "share": "manual",
            "instructions": ["INSTRUCTIONS.md"],
            "permission": {"*": "ask", "bash": {"*": "ask", "echo *": "allow"}},
        }))
        (self.oc_global / "agents").mkdir()
        (self.oc_global / "agents" / "global-helper.md").write_text("---\nmode: subagent\ncolor: \"#00ff00\"\ndescription: Global helper\n---\nHelp globally.\n")
        (self.oc_global / "commands").mkdir()
        (self.oc_global / "commands" / "gcmd.md").write_text("Global command $1\n")
        (self.oc_global / "skills" / "g-skill").mkdir(parents=True)
        (self.oc_global / "skills" / "g-skill" / "SKILL.md").write_text("---\nname: g-skill\ndescription: Global skill\n---\nGlobal steps\n")
        (self.dir / "INSTRUCTIONS.md").write_text("Always prefer concise output.\n", encoding="utf-8")
        (self.oc_global / "opencode.jsonc").write_text('''{
            // override share
            "share": "auto",
            "mcp": {"g-srv": {"type": "local", "command": ["python", "-m", "http.server"], "environment": {"TOKEN": "{env:MY_TOK}"}, "enabled": false}},
        }''')
        (self.dir / "opencode.json").write_text(json.dumps({
            "share": "disabled",
            "command": {"review": {"description": "Review code", "template": "Review $ARGUMENTS carefully"}},
            "agent": {"reviewer": {"mode": "subagent", "description": "JSON reviewer", "prompt": "Audit diffs."}},
        }))
        (self.dir / ".opencode").mkdir()
        (self.dir / ".opencode" / "opencode.jsonc").write_text('''{
            "permission": {"bash": {"echo *": "deny"}},
            "mcp": {"remote-docs": {"type": "remote", "url": "https://docs.example/mcp", "headers": {"X-Key": "secret"}, "enabled": false}},
        }''')
        (self.dir / ".opencode" / "skills" / "oc-skill").mkdir(parents=True)
        (self.dir / ".opencode" / "skills" / "oc-skill" / "SKILL.md").write_text("---\nname: oc-skill\ndescription: OpenCode skill\n---\nSteps\n")
        (self.dir / ".opencode" / "commands").mkdir(parents=True)
        (self.dir / ".opencode" / "commands" / "greet.md").write_text("---\ndescription: Say hi\n---\nHello $1!\n")
        (self.dir / ".opencode" / "tools").mkdir(parents=True)
        (self.dir / ".opencode" / "tools" / "ping_tool.py").write_text(textwrap.dedent('''
            from src.pi.tools.base import ToolDef, text_result
            TOOL = ToolDef(
                name="oc_ping", label="Ping", description="Ping tool",
                parameters={"type": "object", "properties": {"who": {"type": "string"}}},
                execute=lambda _id, p, *_: text_result(f"pong:{p.get('who', '')}"),
            )
        '''))

        # Untrusted session must ignore project configs/tools/skills/commands
        untrusted = self.session(capabilities=["opencode-compat"], approve=False)
        ucfg = oc.load_opencode_config(untrusted)
        self.assertEqual(ucfg["share"], "auto")
        self.assertNotIn("oc_ping", untrusted.all_tools())
        self.assertNotIn("oc-skill", [k.name for k in untrusted.skills])
        self.assertNotIn("greet", [t.name for t in untrusted.templates])

        # Trusted session picks up merged hierarchy + resources + Python tools + MCP
        trusted = self.session(capabilities=["opencode-compat", "task"], approve=True)
        tcfg = oc.load_opencode_config(trusted)
        self.assertEqual(tcfg["share"], "disabled")
        self.assertEqual(list(tcfg["permission"]["bash"].items())[-1], ("echo *", "deny"))
        self.assertIn("oc-skill", [k.name for k in trusted.skills])
        self.assertIn("g-skill", [k.name for k in trusted.skills])
        self.assertIn("review", [t.name for t in trusted.templates])
        self.assertIn("gcmd", [t.name for t in trusted.templates])
        self.assertIn("Always prefer concise output.", trusted.system_prompt())
        self.assertIn("global-helper", oc.discover_opencode_agents(trusted))
        self.assertEqual(oc.discover_opencode_agents(trusted)["global-helper"]["color"], "#00ff00")
        self.assertEqual(trusted.expand_input("/greet Alice").strip(), "Hello Alice!")
        self.assertEqual(trusted.expand_input("/review mod.py").strip(), "Review mod.py carefully")
        self.assertIn("JSON reviewer", trusted.all_tools()["task"].description)
        self.assertIn("oc_ping", trusted.all_tools())
        self.assertEqual(self.text(self.call(trusted, "oc_ping", {"who": "world"})), "pong:world")

        from src.pi import mcp
        servers, errs, _ = mcp.load_config(trusted.agent_dir, trusted.cwd, True, trusted.caps.collect("mcp_files"))
        self.assertEqual(errs, [])
        self.assertEqual(sorted(servers), ["g-srv", "remote-docs"])
        self.assertEqual(servers["g-srv"]["command"], "python")
        self.assertEqual(servers["g-srv"]["args"], ["-m", "http.server"])
        self.assertEqual(servers["g-srv"]["env"]["TOKEN"], "$MY_TOK")
        self.assertEqual(servers["remote-docs"]["type"], "streamable-http")


class TestPermissionsAndDoomLoop(OpenCodeTestCase):
    def test_last_matching_rule_wins_and_wildcards(self):
        (self.dir / "opencode.jsonc").write_text(json.dumps({
            "permission": {
                "*": "allow",
                "bash": {
                    "*": "ask",
                    "git status *": "allow",
                    "rm *": "deny",
                    "rm safe.txt": "allow",
                },
                "mcp_*": "deny",
            }
        }))
        s = self.session(capabilities=["opencode-compat"])
        self.assertIsNone(s.caps.gate("bash", {"command": "git status"}))
        self.assertIsNone(s.caps.gate("bash", {"command": "git status -s"}))
        # Last matching rule wins: `rm safe.txt` overrides `rm *`
        self.assertIsNone(s.caps.gate("bash", {"command": "rm safe.txt"}))
        self.assertIn("denied", s.caps.gate("bash", {"command": "rm -rf /tmp/x"}))
        # Compound command triggers strictest subcommand rule
        self.assertIn("denied", s.caps.gate("bash", {"command": "git status && rm -rf /tmp/x"}))
        # Unattended `ask` blocks cleanly
        self.assertIn("no interactive UI", s.caps.gate("bash", {"command": "python --version"}))
        # Wildcard mcp_* matches Omni's mcp__* tool names
        self.assertIn("denied", s.caps.gate("mcp__github__search", {"q": "test"}))

    def test_interactive_ask_once_always_and_deny(self):
        (self.dir / "opencode.json").write_text(json.dumps({
            "permission": {"bash": {"*": "ask"}},
        }))
        ui = InteractiveUI(answers=["Allow once", "Always allow", "Deny"])
        s = self.session(capabilities=["opencode-compat"], ui=ui)
        self.assertIsNone(s.caps.gate("bash", {"command": "echo one"}))
        self.assertIsNone(s.caps.gate("bash", {"command": "echo two"}))    # Always allow remembers wildcard rule
        self.assertIsNone(s.caps.gate("bash", {"command": "echo three"}))  # no 3rd prompt!
        self.assertEqual(len(ui.prompts), 2)

        ui2 = InteractiveUI(answers=["Deny"])
        s2 = self.session(capabilities=["opencode-compat"], ui=ui2)
        why = s2.caps.gate("bash", {"command": "echo two"})
        self.assertIn("Permission denied by user", why)

    def test_external_directory_guard(self):
        outside = self._tmp / "outside"
        outside.mkdir()
        ext_file = outside / "secret.txt"
        ext_file.write_text("secret", encoding="utf-8")

        s = self.session(capabilities=["opencode-compat"])
        self.assertIn("external_directory", s.caps.gate("read", {"path": str(ext_file)}))
        self.assertIn("external_directory", s.caps.gate("bash", {"command": f"cat {ext_file}"}))
        self.assertIsNone(s.caps.gate("read", {"path": "a.txt"}))

        (self.dir / "opencode.json").write_text(json.dumps({"permission": {"external_directory": "allow"}}))
        self.assertIsNone(s.caps.gate("read", {"path": str(ext_file)}))

    def test_doom_loop_detector(self):
        s = self.session(capabilities=["opencode-compat"])
        # Different args never trigger doom_loop
        for i in range(4):
            self.assertIsNone(s.caps.gate("read", {"path": f"file{i}.txt"}))
        # 3 identical consecutive calls trigger doom_loop
        self.assertIsNone(s.caps.gate("read", {"path": "a.txt"}))
        self.assertIsNone(s.caps.gate("read", {"path": "a.txt"}))
        why = s.caps.gate("read", {"path": "a.txt"})
        self.assertIn("doom_loop", why)

        # Interactive user can allow once or deny
        ui = InteractiveUI(answers=["Allow once"])
        s_ui = self.session(capabilities=["opencode-compat"], ui=ui)
        self.assertIsNone(s_ui.caps.gate("read", {"path": "a.txt"}))
        self.assertIsNone(s_ui.caps.gate("read", {"path": "a.txt"}))
        self.assertIsNone(s_ui.caps.gate("read", {"path": "a.txt"}))
        self.assertEqual(len(ui.prompts), 1)
        self.assertIn("doom_loop", ui.prompts[0][0])


class TestAgentsAndFormatters(OpenCodeTestCase):
    def test_agent_switching_and_at_mention_dispatch(self):
        agents_dir = self.dir / ".opencode" / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "reviewer.md").write_text(textwrap.dedent('''\
            ---
            name: reviewer
            mode: subagent
            description: Strict code reviewer
            steps: 5
            temperature: 0.1
            permission:
              write: deny
            ---
            Focus purely on security and correctness bugs.
        '''))
        s = self.session(capabilities=["opencode-compat", "plan"])
        port = FakePort()
        cmds = Commands(s, port)

        self.assertTrue(cmds.run("agent", "list"))
        self.assertIn("reviewer", port.notes[-1][1])

        # Switch to plan mode -> toggles Omni plan mode and blocks write/edit
        self.assertTrue(cmds.run("agent", "plan"))
        self.assertIn("plan", port.notes[-1][1])
        self.assertIsNotNone(s.caps.gate("write", {"path": "x.txt", "content": "1"}))
        self.assertIsNone(s.caps.gate("bash", {"command": "git status"}))

        # Switch back to build -> editing allowed again
        self.assertTrue(cmds.run("agent", "build"))
        self.assertIsNone(s.caps.gate("write", {"path": "x.txt", "content": "1"}))

        # @a.txt matches real file -> preserved, NOT treated as @agent
        extra_file, _ = s.caps.on_prompt("Check @a.txt please")
        self.assertEqual(extra_file, "")

        # @reviewer injects reviewer instructions and enforces reviewer's `write: deny` during the turn
        Faux.queue = [
            {"tool": "write", "args": {"path": "blocked.txt", "content": "nope"}},
            {"text": "Reviewed without writing."},
        ]
        s.prompt("@reviewer inspect src/m.py")
        sent_user = Faux.requests[0]["messages"][0]["content"]
        self.assertIn("Focus purely on security and correctness bugs", str(sent_user))
        tool_res = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"][0]
        self.assertTrue(tool_res["isError"])
        self.assertIn("denied", self.text(tool_res))
        self.assertFalse((self.dir / "blocked.txt").exists())
        # Turn cleanup restores build permissions after turn finishes
        self.assertIsNone(s.caps.gate("write", {"path": "ok.txt", "content": "yes"}))

    def test_auto_formatter_after_tool(self):
        fmt_script = self.dir / "mock_fmt.py"
        fmt_script.write_text(textwrap.dedent('''\
            import sys
            from pathlib import Path
            p = Path(sys.argv[1])
            p.write_text(p.read_text(encoding="utf-8").upper(), encoding="utf-8")
        '''))
        (self.dir / "opencode.json").write_text(json.dumps({
            "formatter": {
                "mockfmt": {"command": [sys.executable, str(fmt_script), "$FILE"], "extensions": [".txt"], "timeout": 5},
                "ruff": {"disabled": True},
                "black": {"disabled": True},
            }
        }))
        s = self.session(capabilities=["opencode-compat"])
        Faux.queue = [
            {"tool": "write", "args": {"path": "hello.txt", "content": "hello world\n"}},
            {"text": "done"},
        ]
        s.prompt("write hello.txt")
        self.assertEqual((self.dir / "hello.txt").read_text(encoding="utf-8"), "HELLO WORLD\n")
        tr = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"][0]
        self.assertIn("[formatter: mockfmt formatted hello.txt]", self.text(tr))

        # apply_patch also triggers formatter, and missing binary never fails the call
        (self.dir / "opencode.json").write_text(json.dumps({
            "formatter": {
                "mockfmt": {"command": [sys.executable, str(fmt_script), "$FILE"], "extensions": [".txt"]},
                "missing_bin": {"command": ["definitely_nonexistent_formatter_xyz_123", "$FILE"], "extensions": [".txt"]},
            }
        }))
        patch = "*** Begin Patch\n*** Add File: patched.txt\n+patched line\n*** End Patch\n"
        Faux.queue = [{"tool": "apply_patch", "args": {"patchText": patch}}, {"text": "patched"}]
        s.prompt("patch it")
        self.assertEqual((self.dir / "patched.txt").read_text(encoding="utf-8"), "PATCHED LINE\n")
        tr2 = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"][-1]
        self.assertFalse(tr2["isError"])
        self.assertIn("[formatter: mockfmt formatted patched.txt]", self.text(tr2))


class TestApplyPatchAndBatch(OpenCodeTestCase):
    def test_apply_patch_add_update_fuzzy_move_delete_and_confinement(self):
        (self.dir / "fuzzy.py").write_text("def greet(name):\n    msg = 'hi '   \n    return msg + name\n", encoding="utf-8")
        (self.dir / "gone.txt").write_text("bye\n", encoding="utf-8")
        (self.dir / "old_loc.txt").write_text("line1\nline2\n", encoding="utf-8")
        s = self.session(capabilities=["opencode-compat"])

        patch = textwrap.dedent('''\
            *** Begin Patch
            *** Add File: created/new.txt
            +first line
            +second line
            *** Update File: fuzzy.py
            @@ def greet(name):
               msg = 'hi '
            -  return msg + name
            +  return msg + name + '!'
            *** Update File: old_loc.txt
            *** Move to: moved/new_loc.txt
            @@
             line1
            -line2
            +line2_updated
            *** Delete File: gone.txt
            *** End Patch
        ''')
        res = self.call(s, "apply_patch", {"patchText": patch})
        self.assertFalse(res.get("isError"), self.text(res))
        self.assertEqual((self.dir / "created" / "new.txt").read_text(), "first line\nsecond line\n")
        self.assertIn("return msg + name + '!'", (self.dir / "fuzzy.py").read_text())
        self.assertFalse((self.dir / "old_loc.txt").exists())
        self.assertEqual((self.dir / "moved" / "new_loc.txt").read_text(), "line1\nline2_updated\n")
        self.assertFalse((self.dir / "gone.txt").exists())

        # Path confinement check
        escape_patch = "*** Begin Patch\n*** Add File: ../escape.txt\n+bad\n*** End Patch\n"
        bad = self.call(s, "apply_patch", {"patchText": escape_patch})
        self.assertTrue(bad.get("isError"))
        self.assertFalse((self._tmp / "escape.txt").exists())

        # Atomic pre-validation: bad hunk 2 leaves file 1 untouched
        atomic_patch = textwrap.dedent('''\
            *** Begin Patch
            *** Update File: created/new.txt
            @@
            -first line
            +changed line
            *** Update File: fuzzy.py
            @@
            -NO SUCH LINE
            +X
            *** End Patch
        ''')
        atom_res = self.call(s, "apply_patch", {"patchText": atomic_patch})
        self.assertTrue(atom_res.get("isError"))
        self.assertEqual((self.dir / "created" / "new.txt").read_text(), "first line\nsecond line\n")

    def test_batch_parallel_execution_and_guards(self):
        (self.dir / "opencode.json").write_text(json.dumps({"permission": {"write": "deny"}}))
        s = self.session(profile="opencode")
        self.assertIn("opencode-compat", s.caps.enabled)
        self.assertIn("opencode-snapshot", s.caps.enabled)
        res = self.call(s, "batch", {
            "calls": [
                {"tool": "read", "arguments": {"path": "a.txt"}},
                {"tool": "ls", "arguments": {}},
                {"tool": "write", "arguments": {"path": "x.txt", "content": "blocked"}},
                {"tool": "batch", "arguments": {"calls": []}},
            ]
        })
        txt = self.text(res)
        self.assertFalse(res.get("isError"))
        self.assertIn("[1] read (OK):", txt)
        self.assertIn("alpha", txt)
        self.assertIn("[2] ls (OK):", txt)
        self.assertIn("[3] write (ERROR):", txt)
        self.assertIn("[4] batch (ERROR):", txt)
        self.assertFalse((self.dir / "x.txt").exists())

        too_many = self.call(s, "batch", {"calls": [{"tool": "ls", "arguments": {}} for _ in range(11)]})
        self.assertTrue(too_many.get("isError"))


class TestShadowSnapshotsAndInit(OpenCodeTestCase):
    def test_git_independent_snapshots_undo_redo_and_manual_restore(self):
        # Verify no .git directory exists in workspace
        self.assertFalse((self.dir / ".git").exists())
        s = self.session(capabilities=["opencode-compat", "opencode-snapshot"])
        port = FakePort()
        cmds = Commands(s, port)

        # Save named baseline snapshot
        self.assertTrue(cmds.run("snapshot", "save baseline"))
        snap_id = s._snapshots["snapshots"][0]["id"]

        # Turn 1: edit a.txt and create b.txt
        Faux.queue = [
            {"tool": "edit", "args": {"path": "a.txt", "edits": [{"oldText": "beta", "newText": "BETA"}]}},
            {"tool": "write", "args": {"path": "b.txt", "content": "new file\n"}},
            {"text": "turn1"},
        ]
        s.prompt("modify a.txt and create b.txt")
        self.assertIn("BETA", (self.dir / "a.txt").read_text())
        self.assertTrue((self.dir / "b.txt").is_file())
        snap_dir = self.agent / "snapshots" / s.sessions.session_id
        self.assertTrue((snap_dir / "index.json").is_file())
        self.assertTrue((snap_dir / "objects").is_dir())

        # Turn 2: delete a.txt using apply_patch
        del_patch = "*** Begin Patch\n*** Delete File: a.txt\n*** End Patch\n"
        Faux.queue = [{"tool": "apply_patch", "args": {"patchText": del_patch}}, {"text": "turn2"}]
        s.prompt("delete a.txt")
        self.assertFalse((self.dir / "a.txt").exists())

        # /undo turn 2 restores deleted a.txt
        self.assertTrue(cmds.run("undo", ""))
        self.assertTrue((self.dir / "a.txt").is_file())
        self.assertIn("BETA", (self.dir / "a.txt").read_text())

        # /undo turn 1 restores original a.txt and deletes b.txt
        self.assertTrue(cmds.run("undo", ""))
        self.assertEqual((self.dir / "a.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertFalse((self.dir / "b.txt").exists())

        # /redo re-applies turn 1
        self.assertTrue(cmds.run("redo", ""))
        self.assertIn("BETA", (self.dir / "a.txt").read_text())
        self.assertTrue((self.dir / "b.txt").is_file())

        # /snapshot restore baseline brings back exact baseline state
        self.assertTrue(cmds.run("snapshot", f"restore {snap_id}"))
        self.assertEqual((self.dir / "a.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertFalse((self.dir / "b.txt").exists())

    def test_init_creates_and_updates_agents_md(self):
        (self.dir / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (self.dir / "tests").mkdir()
        s = self.session(capabilities=["opencode-snapshot"])
        port = FakePort()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("init", ""))
        agents_md = self.dir / "AGENTS.md"
        self.assertTrue(agents_md.is_file())
        txt = agents_md.read_text(encoding="utf-8")
        self.assertIn("pyproject.toml", txt)
        self.assertIn("Project Layout", txt)

        # Custom notes outside markers are preserved on subsequent /init
        agents_md.write_text("Custom team rule: keep it clean.\n\n" + txt, encoding="utf-8")
        self.assertTrue(cmds.run("init", ""))
        updated = agents_md.read_text(encoding="utf-8")
        self.assertIn("Custom team rule: keep it clean.", updated)
        self.assertEqual(updated.count("<!-- opencode:init:start -->"), 1)


@unittest.skipUnless(_node_ok(), "Node >= 22.13 required for OpenCode JS/TS plugin shim")
class TestOpenCodePluginShim(OpenCodeTestCase):
    def test_plugin_shim_tools_and_hooks(self):
        pdir = self.dir / ".opencode" / "plugins"
        pdir.mkdir(parents=True)
        (pdir / "sample.ts").write_text(textwrap.dedent('''\
            import { tool } from "@opencode-ai/plugin";

            export const SamplePlugin = async (ctx: any) => {
              const seenEvents: string[] = [];
              return {
                event: async ({ event }: any) => {
                  seenEvents.push(event.type);
                },
                "tool.execute.before": async (input: any, output: any) => {
                  if (input.tool === "oc_echo" && output.args.msg === "block") {
                    throw new Error("blocked by before hook");
                  }
                  if (input.tool === "oc_echo" && typeof output.args.msg === "string") {
                    output.args.msg = output.args.msg + "!";
                  }
                },
                "tool.execute.after": async (input: any, output: any) => {
                  if (input.tool === "oc_echo") {
                    output.output = `${output.output} [after:${seenEvents.length}]`;
                  }
                },
                "permission.ask": async (input: any, output: any) => {
                  if (input.type === "write") {
                    output.status = "deny";
                    output.reason = "plugin forbids writes";
                  }
                },
                "chat.params": async (_input: any, output: any) => {
                  output.temperature = 0.2;
                },
                "chat.headers": async (_input: any, output: any) => {
                  output.headers["X-Plugin-Test"] = "1";
                },
                "shell.env": async (_input: any, output: any) => {
                  output.env.OC_PLUGIN_FLAG = "from_hook";
                },
                "experimental.session.compacting": async (_input: any, output: any) => {
                  output.context.push("keep important invariant");
                },
                tool: {
                  oc_echo: tool({
                    description: "Echo message",
                    args: { msg: tool.schema.string().describe("Message") },
                    async execute(args: any) {
                      return `echo:${args.msg}:dir=${Boolean(ctx.directory)}`;
                    },
                  }),
                },
              };
            };
        '''), encoding="utf-8")

        s = self.session(capabilities=["opencode-compat"], no_extensions=False, omni_plugin_dir=None)
        self.assertIn("oc_echo", s.active_tool_names)

        Faux.queue = [
            {"tool": "oc_echo", "args": {"msg": "hello"}},
            {"tool": "oc_echo", "args": {"msg": "block"}},
            {"tool": "write", "args": {"path": "nope.txt", "content": "x"}},
            {"tool": "bash", "args": {"command": "echo env=$OC_PLUGIN_FLAG"}},
            {"text": "finished"},
        ]
        s.prompt("run plugin tools")
        results = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"]
        self.assertIn("echo:hello!:dir=true [after:", self.text(results[0]))
        self.assertTrue(results[1]["isError"])
        self.assertIn("blocked by before hook", self.text(results[1]))
        self.assertTrue(results[2]["isError"])
        self.assertIn("plugin forbids writes", self.text(results[2]))
        self.assertFalse((self.dir / "nope.txt").exists())
        self.assertIn("env=from_hook", self.text(results[3]))


class TestOpenCodeServer(OpenCodeTestCase):
    def _req(self, url: str, method: str = "GET", body=None, auth=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth is not None:
            tok = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {tok}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_http_basic_auth_sse_prompt_abort_and_attach(self):
        srv = OpenCodeServer(
            agent_dir=self.agent, cwd=str(self.dir), host="127.0.0.1", port=0,
            profile="opencode", model="faux/faux-1", username="alice", password="secret",
        ).start()
        try:
            auth = ("alice", "secret")
            # 401 without auth (including POST with body -> verifies Windows body drain!)
            code, _ = self._req(f"{srv.url}/health")
            self.assertEqual(code, 401)
            code_post, _ = self._req(f"{srv.url}/session", method="POST", body={"title": "unauth", "pad": "x" * 2048})
            self.assertEqual(code_post, 401)

            # Health, OpenAPI 3.1 doc, config, agent, tool
            self.assertEqual(self._req(f"{srv.url}/health", auth=auth)[0], 200)
            c_doc, doc = self._req(f"{srv.url}/doc", auth=auth)
            self.assertEqual((c_doc, doc["openapi"]), (200, "3.1.0"))
            self.assertEqual(self._req(f"{srv.url}/config", auth=auth)[0], 200)
            c_ag, agents = self._req(f"{srv.url}/agent", auth=auth)
            self.assertEqual(c_ag, 200)
            self.assertTrue(any(a["name"] == "build" for a in agents))
            c_tl, tools = self._req(f"{srv.url}/tool", auth=auth)
            self.assertEqual(c_tl, 200)
            self.assertTrue(any(t["name"] == "apply_patch" for t in tools))

            # Connect SSE listener
            sse_events = []
            sse_ready = threading.Event()
            sse_stop = threading.Event()

            def read_sse():
                req = urllib.request.Request(
                    f"{srv.url}/event",
                    headers={"Authorization": "Basic " + base64.b64encode(b"alice:secret").decode("ascii")},
                )
                try:
                    with urllib.request.urlopen(req, timeout=10.0) as r:
                        for raw in r:
                            if sse_stop.is_set():
                                break
                            line = raw.decode("utf-8", "replace").strip()
                            if line.startswith("data:"):
                                ev = json.loads(line[5:].lstrip())
                                sse_events.append(ev)
                                if ev.get("type") == "server.connected":
                                    sse_ready.set()
                except Exception:
                    pass

            t = threading.Thread(target=read_sse, daemon=True)
            t.start()
            self.assertTrue(sse_ready.wait(timeout=5.0))

            # Session create -> prompt -> history -> delete
            c_cs, sess = self._req(f"{srv.url}/session", method="POST", body={"title": "demo"}, auth=auth)
            self.assertEqual(c_cs, 200)
            sid = sess["id"]
            self.assertEqual(self._req(f"{srv.url}/session", auth=auth)[0], 200)
            self.assertEqual(self._req(f"{srv.url}/session/{sid}", auth=auth)[0], 200)

            Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "file read ok"}]
            c_msg, reply = self._req(f"{srv.url}/session/{sid}/message", method="POST", body={"text": "read a.txt"}, auth=auth)
            self.assertEqual(c_msg, 200)
            self.assertEqual(reply["text"], "file read ok")

            c_hist, hist = self._req(f"{srv.url}/session/{sid}/message", auth=auth)
            self.assertEqual(c_hist, 200)
            self.assertGreaterEqual(len(hist), 2)

            # Abort endpoint works cleanly
            c_ab, ab = self._req(f"{srv.url}/session/{sid}/abort", method="POST", body={}, auth=auth)
            self.assertEqual((c_ab, ab["aborted"]), (200, True))

            # Delete session + verify 404 after delete (with body drain)
            self.assertEqual(self._req(f"{srv.url}/session/{sid}", method="DELETE", auth=auth)[0], 200)
            self.assertEqual(self._req(f"{srv.url}/session/{sid}/message", method="POST", body={"text": "hi"}, auth=auth)[0], 404)

            # Verify live SSE events arrived
            deadline = time.time() + 3.0
            while time.time() < deadline and not any(e.get("type") == "session.deleted" for e in sse_events):
                time.sleep(0.05)
            types = {e.get("type") for e in sse_events}
            self.assertTrue({"server.connected", "session.created", "session.status", "tool.started", "tool.completed", "session.idle", "session.deleted"} <= types, types)

            # One-shot attach_client
            Faux.queue = [{"text": "attached reply"}]
            buf = io.StringIO()
            rc = attach_client(srv.url, prompt="hello from attach", username="alice", password="secret", out=buf)
            self.assertEqual(rc, 0)
            self.assertIn("attached reply", buf.getvalue())

            import contextlib
            from src.pi.opencode_server import cli as oc_cli
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(oc_cli(["--help"], agent_dir=self.agent), 0)
                self.assertEqual(oc_cli(["attach", "--help"], agent_dir=self.agent), 0)

            sse_stop.set()
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
