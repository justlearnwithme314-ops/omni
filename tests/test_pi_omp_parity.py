"""Comprehensive offline parity tests for all 14 Pi & Oh My Pi (OMP) subsystems."""
from __future__ import annotations

import base64
import http.server
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.parse
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _isolation  # noqa: E402, F401
from src.pi import caps as capmod  # noqa: E402
from src.pi import importers, mcp, mcp_oauth, model_roles  # noqa: E402
from src.pi.agent import AgentSession, SessionOptions  # noqa: E402
from src.pi.ai import AbortSignal, Faux  # noqa: E402
from src.pi.ai.auth import AuthStorage  # noqa: E402
from src.pi.caps import code_exec, github, lsp, mnemopi, omp_tools, rules  # noqa: E402
from src.pi.caps import model_roles as model_roles_cap  # noqa: E402
from src.pi.commands import Commands, builtin_names  # noqa: E402
from src.pi.modes import HeadlessUI, RpcUI, run_rpc  # noqa: E402
from src.pi.session import SessionManager  # noqa: E402
from src.pi.tools.base import ToolContext, ToolError  # noqa: E402
from src.pi.tools.operations import (  # noqa: E402
    BashOperations,
    EditOperations,
    FindOperations,
    GrepOperations,
    LocalOperations,
    LsOperations,
    OperationsBundle,
    ReadOperations,
    WriteOperations,
    create_tools_with_operations,
    run_user_bash,
)
from src.pi.tools.powershell import MAX_BYTES as PS_MAX_BYTES, MAX_LINES as PS_MAX_LINES, powershell_tool  # noqa: E402
from src.pi.tui import inline_images, keybindings  # noqa: E402

# Register new capabilities alongside built-ins without modifying shared coordinator files
capmod.load_builtin()
for _mod in (model_roles_cap, omp_tools, mnemopi, lsp):
    for _c in _mod.CAPABILITIES:
        capmod.register(_c)


def _make_png(w: int, h: int, rgb: bytes = b"\xff\x00\x00") -> bytes:
    raw = b"".join(b"\x00" + (rgb * w) for _ in range(h))

    def chunk(t: bytes, b: bytes) -> bytes:
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class ParityCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="omni-parity-ws-"))
        self.agent = Path(tempfile.mkdtemp(prefix="omni-parity-agent-"))
        self.profiles = Path(tempfile.mkdtemp(prefix="omni-parity-prof-"))
        self._env_saved = {
            k: os.environ.get(k)
            for k in ("OMNI_PI_AGENT_DIR", "OMNI_AUTH_DB", "OMNI_PROFILES_DIR")
        }
        os.environ["OMNI_PI_AGENT_DIR"] = str(self.agent)
        os.environ["OMNI_AUTH_DB"] = str(self.agent / "agent_auth.db")
        os.environ["OMNI_PROFILES_DIR"] = str(self.profiles)
        (self.dir / "a.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.dir / "src").mkdir()
        (self.dir / "src" / "app.py").write_text(
            "class Greeter:\n    def greet(self, name):\n        return f'hello {name}'\n",
            encoding="utf-8",
        )
        Faux.queue, Faux.requests = [], []
        self._sessions: list[AgentSession] = []

    def tearDown(self):
        for s in self._sessions:
            try:
                s.shutdown()
            except Exception:
                pass
        for k, v in self._env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.agent, ignore_errors=True)
        shutil.rmtree(self.profiles, ignore_errors=True)

    def session(self, **kw) -> AgentSession:
        opts = dict(
            cwd=str(self.dir),
            model="faux/faux-1",
            no_extensions=True,
            mode="print",
            agent_dir=str(self.agent),
            no_mcp=True,
        )
        opts.update(kw)
        s = AgentSession(SessionOptions(**opts), ui=HeadlessUI())
        s.start()
        self._sessions.append(s)
        return s

    def call(self, s: AgentSession, tool_name: str, args: dict):
        t = s.all_tools()[tool_name]
        try:
            return t.execute("call_1", args, None, None, ToolContext(cwd=s.cwd, session=s))
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}

    @staticmethod
    def text(res: dict) -> str:
        return res["content"][0]["text"]


class _Port:
    def __init__(self):
        self.notes = []
        self.shown = []

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def show(self, title, lines):
        self.shown.append((title, list(lines)))

    def select(self, title, options, initial=None):
        return None

    def confirm(self, title, message):
        return False

    def input(self, title, placeholder="", secret=False):
        return None

    def reset_transcript(self):
        pass


# ============================================================================== 1. PowerShell
class TestPowerShellTool(ParityCase):
    def test_powershell_streaming_abort_truncation_and_missing(self):
        self.assertEqual((PS_MAX_LINES, PS_MAX_BYTES), (2000, 50 * 1024))
        fake = self.dir / "fake_pwsh.py"
        fake.write_text(textwrap.dedent("""
            import sys, time
            cmd = sys.argv[-1]
            if cmd == "hello":
                print("line1"); print("line2")
            elif cmd == "fail":
                print("bad"); sys.exit(7)
            elif cmd == "big":
                for i in range(2500):
                    print(f"row-{i}")
            elif cmd == "sleep":
                time.sleep(5)
        """), encoding="utf-8")
        old = os.environ.get("OMNI_POWERSHELL")
        os.environ["OMNI_POWERSHELL"] = f'"{sys.executable}" "{fake}"'
        try:
            tool = powershell_tool(str(self.dir))
            self.assertEqual(tool.name, "powershell")
            updates = []
            r = tool.execute("1", {"command": "hello"}, on_update=updates.append)
            self.assertIn("line1\nline2", self.text(r))
            self.assertTrue(updates)

            bad = tool.execute("2", {"command": "fail"})
            self.assertTrue(bad.get("isError"))
            self.assertIn("Command exited with code 7", self.text(bad))

            big = tool.execute("3", {"command": "big"})
            self.assertIn("Showing lines 501-2500 of 2500", self.text(big))
            spill = big["details"]["fullOutputPath"]
            self.assertTrue(spill and os.path.isfile(spill))
            try:
                os.remove(spill)
            except OSError:
                pass

            sig = AbortSignal()
            threading.Timer(0.15, sig.abort).start()
            with self.assertRaisesRegex(ToolError, "Command aborted"):
                tool.execute("4", {"command": "sleep"}, signal=sig)

            with self.assertRaisesRegex(ToolError, "timed out"):
                tool.execute("5", {"command": "sleep", "timeout": 0.2})
        finally:
            if old is None:
                os.environ.pop("OMNI_POWERSHELL", None)
            else:
                os.environ["OMNI_POWERSHELL"] = old

        with mock.patch("src.pi.tools.powershell.find_powershell", return_value=None):
            with self.assertRaisesRegex(ToolError, "PowerShell"):
                powershell_tool(str(self.dir)).execute("6", {"command": "echo hi"})


# ============================================================================== 2. Operations
class TestOperations(ParityCase):
    def test_local_and_custom_operations_bundle(self):
        local = LocalOperations(str(self.dir))
        for proto in (BashOperations, ReadOperations, WriteOperations, EditOperations, GrepOperations, FindOperations, LsOperations):
            self.assertIsInstance(local, proto)

        bundle = OperationsBundle.local(str(self.dir))
        tools = bundle.create_tools(str(self.dir))
        self.assertIn("alpha", self.text(tools["read"].execute("1", {"path": "a.txt"})))

        # Custom in-memory/virtual overrides
        mem_files = {"/mem/note.txt": "hello world\nsecond line\n"}

        class FakeBash:
            def exec(self, command, cwd, **kw):
                if kw.get("on_data"):
                    kw["on_data"](b"streamed:")
                return {"output": f"custom:{command}", "exitCode": 0, "cancelled": False, "timedOut": False}

        class FakeRead:
            def read_file(self, p):
                return mem_files[p].encode("utf-8")

            def access(self, p):
                if p not in mem_files:
                    raise FileNotFoundError(p)

            def detect_image_mime_type(self, p):
                return None

            def is_directory(self, p):
                return False

        custom = bundle.with_overrides(bash=FakeBash(), read=FakeRead())
        ctools = create_tools_with_operations("/mem", custom)
        self.assertEqual(self.text(ctools["bash"].execute("1", {"command": "uname"})), "custom:uname")
        self.assertEqual(self.text(ctools["read"].execute("2", {"path": "/mem/note.txt"})), "hello world\nsecond line")
        ub = run_user_bash("id", "/mem", operations=custom.bash)
        self.assertEqual(ub["output"], "custom:id")


# ============================================================================== 3. Model Roles
class TestModelRoles(ParityCase):
    def test_16_roles_resolution_presets_and_commands(self):
        self.assertEqual(len(model_roles.MODEL_ROLES), 16)
        self.assertEqual(
            model_roles.MODEL_ROLES,
            ("default", "smol", "slow", "vision", "plan", "commit", "tiny", "memory",
             "task", "advisor", "widget", "image", "web", "speech", "dictation", "judge"),
        )
        s0 = self.session(capabilities=["model-roles"])
        self.assertEqual(model_roles.role_prompt_summary(s0), "")
        self.assertNotIn("Configured model roles", s0.system_prompt())
        self.assertIsNone(model_roles.resolve_role(s0, "@smol"))

        (self.agent / "settings.json").write_text(json.dumps({
            "modelRoles": {"smol": "faux/faux-1:low", "slow": "anthropic/claude-opus-5-5:high"},
            "modelPresets": {
                "speed": {"default": "faux/faux-1", "smol": "faux/faux-1:minimal", "thinking": "low"},
                "deep": {"roles": {"default": "faux/faux-1", "slow": "faux/faux-1:max"}, "thinking": "high"},
            },
        }), encoding="utf-8")
        (self.profiles / "mr.json").write_text(json.dumps({
            "name": "mr",
            "extends": "lean",
            "capabilities": ["model-roles"],
            "model_roles": {"judge": "@smol"},
        }), encoding="utf-8")

        s = self.session(profile="mr")
        self.assertIn("@smol: faux/faux-1:low", s.system_prompt())
        self.assertEqual(model_roles.resolve_role(s, "@smol")["_thinking"], "low")
        self.assertEqual(model_roles.resolve_role(s, "@smol:high")["_thinking"], "high")
        self.assertEqual(model_roles.resolve_role(s, "@judge")["_role"], "smol")

        model_roles.set_role(s, "commit", "faux/faux-1:minimal")
        self.assertEqual(model_roles.list_roles(s)["commit"], "faux/faux-1:minimal")

        port = _Port()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("fast", ""))
        self.assertEqual(s.thinking_level, "low")
        self.assertTrue(cmds.run("effort", "high"))
        self.assertEqual(s.thinking_level, "high")
        self.assertTrue(cmds.run("modelpreset", "speed"))
        self.assertEqual(s.thinking_level, "low")
        self.assertTrue(cmds.run("slow", "@slow:max"))
        self.assertEqual(s.thinking_level, "max")


# ============================================================================== 4. OMP Tools & Slash Commands
class TestOmpTools(ParityCase):
    def test_think_security_scan_jfind_and_autoresearch(self):
        (self.dir / "vuln.py").write_text(textwrap.dedent("""
            import subprocess, yaml
            API_KEY = "sk-live-secret-token-123456789012345"
            def run_user(cmd, doc):
                eval(cmd)
                subprocess.run(cmd, shell=True)
                yaml.load(doc)
        """), encoding="utf-8")
        (self.dir / "bench.py").write_text("print('accuracy: 0.875')\n", encoding="utf-8")

        s = self.session(capabilities=["omp-tools", "todo"])
        # think
        r_think = self.call(s, "think", {"thought": "Check edge cases first", "category": "plan"})
        self.assertFalse(r_think.get("isError"))
        self.assertEqual(len(s._think_log), 1)

        # security_scan
        r_sec = self.call(s, "security_scan", {})
        rules_hit = {f["rule"] for f in r_sec["details"]["findings"]}
        self.assertTrue({"api-token-prefix", "eval-exec", "shell-injection", "unsafe-yaml"} <= rules_hit)

        # jfind
        r_jf = self.call(s, "jfind", {"query": "Greeter"})
        self.assertGreater(r_jf["details"]["count"], 0)
        self.assertEqual(r_jf["details"]["results"][0]["tier"], "ast_def")

        # autoresearch
        r_init = self.call(s, "init_experiment", {"name": "Acc Study", "metric_name": "accuracy", "direction": "maximize", "baseline": 0.8})
        self.assertFalse(r_init.get("isError"))
        r_run = self.call(s, "run_experiment", {"command": f'"{sys.executable}" bench.py'})
        self.assertEqual(r_run["details"]["metric"], 0.875)
        self.assertTrue(r_run["details"]["logged"]["is_best"])
        r_log = self.call(s, "log_experiment", {"metric_value": 0.91, "status": "keep", "description": "tuned"})
        self.assertTrue(r_log["details"]["is_best"])
        r_notes = self.call(s, "update_notes", {"notes": "Observed +11% lift", "section": "Findings"})
        self.assertTrue(Path(r_notes["details"]["path"]).is_file())

    def test_slash_commands_and_no_builtin_collision(self):
        s = self.session(capabilities=["omp-tools", "todo", "mnemopi"])
        cap_cmds = set(s.caps.commands())
        self.assertEqual(cap_cmds & set(builtin_names()), set())
        port = _Port()
        cmds = Commands(s, port)
        Faux.queue = [{"text": "first reply"}]
        s.prompt("hello world")
        for name, arg in (
            ("todo", "add ship tests"),
            ("todo", ""),
            ("goal", "Finish parity"),
            ("vibe", "concise"),
            ("pin", "last"),
            ("tan", "explore idea"),
            ("tan", "list"),
            ("tan", "back"),
            ("add-dir", "src"),
            ("dirs", ""),
            ("remove-dir", "src"),
            ("branch", "list"),
            ("stats", ""),
            ("queue", "steer stay focused"),
            ("queue", ""),
            ("memory", ""),
            ("seance", ""),
            ("skills", ""),
            ("agents", ""),
            ("agents", "named"),
            ("shake", "elide"),
            ("unpin", "all"),
            ("clear", ""),
            ("fresh", ""),
        ):
            self.assertTrue(cmds.run(name, arg), f"/{name} failed to dispatch")


# ============================================================================== 5. Mnemopi
class TestMnemopi(ParityCase):
    def test_retain_recall_weibull_mmr_reflect_edit_learn(self):
        s = self.session(capabilities=["mnemopi"])
        r1 = self.call(s, "memory_retain", {
            "content": "PostgreSQL connection pool max_size is 32 in production",
            "kind": "fact",
            "tags": ["postgres", "db"],
            "importance": 0.9,
            "triples": [{"subject": "postgres", "predicate": "max_pool", "object": "32"}],
        })
        r2 = self.call(s, "memory_retain", {
            "content": "PostgreSQL connection pool max_size is 32 in production staging mirror",
            "kind": "episode",
            "tags": ["postgres"],
            "importance": 0.4,
        })
        r3 = self.call(s, "memory_retain", {
            "content": "Redis cache eviction uses volatile-lru policy for sessions",
            "kind": "fact",
            "tags": ["redis"],
            "importance": 0.8,
        })
        self.assertTrue((self.agent / "mnemopi.sqlite").is_file())
        self.assertEqual(len(r1["details"]["simhash"]), 32)

        # Weibull decay monotonically decreases with age
        self.assertAlmostEqual(mnemopi.weibull_decay(0), 1.0)
        self.assertGreater(mnemopi.weibull_decay(86400), mnemopi.weibull_decay(86400 * 60))

        # Recall with hybrid + MMR
        rec = self.call(s, "memory_recall", {"query": "postgres max_pool", "limit": 2, "mmr_lambda": 0.5})
        self.assertEqual(rec["details"]["count"], 2)
        self.assertEqual(rec["details"]["results"][0]["id"], r1["details"]["id"])

        # Learn + reflect + edit
        lr = self.call(s, "learn", {"lesson": "Always run migrations inside a transaction", "context": "alembic"})
        self.assertFalse(lr.get("isError"))
        rf = self.call(s, "memory_reflect", {"consolidate": True})
        self.assertIsNotNone(rf["details"]["reflection_id"])
        ed = self.call(s, "memory_edit", {"id": r3["details"]["id"], "action": "update", "content": "Redis uses allkeys-lru"})
        self.assertEqual(ed["details"]["content"], "Redis uses allkeys-lru")
        dl = self.call(s, "memory_edit", {"id": r2["details"]["id"], "action": "delete"})
        self.assertEqual(dl["details"]["action"], "delete")

        port = _Port()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("mnemopi", "stats"))
        self.assertIn("memories", port.notes[-1][1])
        self.assertTrue(cmds.run("mnemopi", "search postgres"))
        self.assertTrue(cmds.run("mnemopi", "clear"))
        self.assertEqual(mnemopi.stats(s)["memories"], 0)


# ============================================================================== 6. Rules (Mid-stream TTSR & Judge)
class TestRulesUpgraded(ParityCase):
    def test_midstream_ttsr_aborts_and_steers_and_judge_and_bundled(self):
        rd = self.agent / "rules"
        rd.mkdir()
        (rd / "no-eval.md").write_text(
            "---\nname: no-eval\ncondition: \"\\\\beval\\\\(\"\nstream_abort: true\n---\nNever call eval().\n",
            encoding="utf-8",
        )
        (rd / "polite-judge.md").write_text(
            "---\nname: polite-judge\nquestion: \"Did the assistant include rude slang?\"\n---\nKeep tone professional.\n",
            encoding="utf-8",
        )
        (self.profiles / "rb.json").write_text(json.dumps({
            "name": "rb",
            "extends": "lean",
            "capabilities": ["rules"],
            "rules": {"bundled": True, "stream_abort": True},
        }), encoding="utf-8")

        s = self.session(profile="rb")
        names = {r["name"] for r in rules._state(s)["rules"]}
        self.assertTrue({"no-eval", "polite-judge", "no-secrets-in-output", "no-destructive-root-rm"} <= names)

        events = []
        s.subscribe(events.append)
        # Long text (>16 chars so multiple chunks in Faux) triggering mid-stream abort on first chunk
        Faux.queue = [{"text": "Let us run eval(x) right now and then keep talking for many more chunks."}]
        s.prompt("compute")
        self.assertTrue(any(ev.get("type") == "ttsr_triggered" and ev.get("rule") == "no-eval" for ev in events))
        self.assertTrue(getattr(s, "_ttsr_aborted", False))
        self.assertTrue(any("no-eval" in str(m["content"]) for m in s.steer_queue))
        s.dequeue_all()

        # Judge rule evaluation
        Faux.queue = [{"text": '{"triggered": true, "reason": "used slang"}'}]
        trig, reason = rules.evaluate_judge_rule(s, {"name": "polite-judge", "question": "rude?", "body": "be polite"}, "yo dude")
        self.assertTrue(trig)
        self.assertEqual(reason, "used slang")


# ============================================================================== 7. Code Exec Persistent REPL
class TestCodeExecRepl(ParityCase):
    def test_persistent_python_and_js_repl(self):
        s = self.session(capabilities=["code-exec"])
        self.addCleanup(code_exec._unload, s)
        r1 = self.call(s, "execute_code", {"code": "x = 21", "session_id": "py1"})
        self.assertFalse(r1.get("isError"))
        r2 = self.call(s, "execute_code", {"code": "x * 2", "session_id": "py1"})
        self.assertEqual(self.text(r2), "42")

        # Error preserves worker
        bad = self.call(s, "execute_code", {"code": "1 / 0", "session_id": "py1"})
        self.assertTrue(bad.get("isError"))
        r3 = self.call(s, "execute_code", {"code": "x + 1", "session_id": "py1"})
        self.assertEqual(self.text(r3), "22")

        # Reset clears state
        r4 = self.call(s, "execute_code", {"code": "print('x' in globals())", "session_id": "py1", "reset": True})
        self.assertEqual(self.text(r4), "False")

        # Timeout kills worker cleanly
        to = self.call(s, "execute_code", {"code": "import time; time.sleep(5)", "session_id": "py1", "timeout": 1})
        self.assertIn("Timed out", self.text(to))

        if shutil.which("node"):
            j1 = self.call(s, "execute_code", {"code": "let a = 10;", "language": "js", "session_id": "js1"})
            self.assertFalse(j1.get("isError"))
            j2 = self.call(s, "execute_code", {"code": "a + 5", "language": "js", "session_id": "js1"})
            self.assertEqual(self.text(j2), "15")
            j3 = self.call(s, "execute_code", {"code": "typeof a", "language": "js", "session_id": "js1", "reset": True})
            self.assertEqual(self.text(j3), "undefined")


# ============================================================================== 8. GitHub & GitLab Extended
class TestGithubExtended(ParityCase):
    def test_actions_gitlab_and_cache_invalidation(self):
        github.clear_cache()
        fake_gh = self.dir / "fake_gh.py"
        fake_gh.write_text(textwrap.dedent("""
            import base64, json, sys
            a = sys.argv[1:]
            open(sys.argv[0] + ".log", "a").write(json.dumps(a) + "\\n")
            if a[0] == "api" and "contents/" in a[1]:
                print(json.dumps({"encoding": "base64", "content": base64.b64encode(b"print('from gh')").decode()}))
            else:
                print("GH " + " ".join(a))
        """), encoding="utf-8")
        fake_glab = self.dir / "fake_glab.py"
        fake_glab.write_text('import sys; print("GLAB " + " ".join(sys.argv[1:]))\n', encoding="utf-8")

        old_gh, old_glab = os.environ.get("OMNI_GH"), os.environ.get("OMNI_GLAB")
        os.environ["OMNI_GH"] = f'"{sys.executable}" "{fake_gh}"'
        os.environ["OMNI_GLAB"] = f'"{sys.executable}" "{fake_glab}"'
        try:
            s = self.session(capabilities=["github"])
            # file_read decodes base64
            fr = self.call(s, "github", {"action": "file_read", "path": "src/main.py", "repo": "o/r", "ref": "main"})
            self.assertEqual(self.text(fr), "print('from gh')")

            # cache hit on repeat read
            fr2 = self.call(s, "github", {"action": "file_read", "path": "src/main.py", "repo": "o/r", "ref": "main"})
            self.assertTrue(fr2["details"]["cached"])

            # search actions & run_watch
            self.assertEqual(self.text(self.call(s, "github", {"action": "search_prs", "query": "fix", "state": "open"})),
                             "GH search prs fix --limit 20 --state open")
            self.assertEqual(self.text(self.call(s, "github", {"action": "search_code", "query": "def f", "language": "python"})),
                             "GH search code def f --limit 20 --language python")
            self.assertEqual(self.text(self.call(s, "github", {"action": "search_commits", "query": "init", "author": "alice"})),
                             "GH search commits init --limit 20 --author alice")
            self.assertEqual(self.text(self.call(s, "github", {"action": "search_repos", "query": "omni"})),
                             "GH search repos omni --limit 20")
            self.assertEqual(self.text(self.call(s, "github", {"action": "run_watch", "number": "42", "exit_status": True})),
                             "GH run watch 42 --exit-status")

            # write action invalidates cache
            pc = self.call(s, "github", {"action": "pr_create", "title": "Add feat", "body": "desc", "draft": True})
            self.assertIn("GH pr create --title Add feat", self.text(pc))
            fr3 = self.call(s, "github", {"action": "file_read", "path": "src/main.py", "repo": "o/r", "ref": "main"})
            self.assertFalse(fr3["details"]["cached"])

            co = self.call(s, "github", {"action": "pr_checkout", "number": "9", "branch": "pr-9"})
            self.assertIn("GH pr checkout 9 --branch pr-9", self.text(co))

            # GitLab MR actions
            self.assertEqual(self.text(self.call(s, "github", {"action": "mr_list", "limit": 5})),
                             "GLAB mr list --per-page 5 --state open")
            self.assertEqual(self.text(self.call(s, "github", {"action": "mr_view", "number": "11"})),
                             "GLAB mr view 11 --comments")
            self.assertEqual(self.text(self.call(s, "github", {"action": "mr_diff", "number": "11"})),
                             "GLAB mr diff 11")
            self.assertIn("GLAB mr create --title Fix MR", self.text(self.call(s, "github", {"action": "mr_create", "title": "Fix MR"})))

            # pr_push with real bare git remote
            remote = self.dir / "remote.git"
            work = self.dir / "repo"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=work, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=work, check=True, capture_output=True)
            (work / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "f.txt"], cwd=work, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=work, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=work, check=True, capture_output=True)
            s_git = self.session(capabilities=["github"], cwd=str(work))
            pr_p = self.call(s_git, "github", {"action": "pr_push", "remote": "origin", "branch": "main"})
            self.assertFalse(pr_p.get("isError"), self.text(pr_p))
        finally:
            github.clear_cache()
            for k, v in (("OMNI_GH", old_gh), ("OMNI_GLAB", old_glab)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


# ============================================================================== 9. LSP Extended
class TestLspExtended(ParityCase):
    def test_new_actions_and_writethrough(self):
        fake = self.dir / "fake_lsp2.py"
        fake.write_text(textwrap.dedent('''
            import json, sys
            inp, out = sys.stdin.buffer, sys.stdout.buffer
            docs = {}
            def send(msg):
                b = json.dumps(msg).encode("utf-8")
                out.write(b"Content-Length: %d\\r\\n\\r\\n" % len(b) + b); out.flush()
            def read():
                n = 0
                while True:
                    l = inp.readline()
                    if not l: return None
                    l = l.strip()
                    if not l: break
                    if l.lower().startswith(b"content-length:"): n = int(l.split(b":")[1])
                return json.loads(inp.read(n).decode("utf-8"))
            def pub(uri):
                diags = []
                for i, ln in enumerate(docs[uri].splitlines()):
                    if "ERR" in ln:
                        diags.append({"range": {"start": {"line": i, "character": 0}, "end": {"line": i, "character": 3}},
                                      "severity": 1, "source": "wt", "message": "found ERR"})
                send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": diags}})
            while True:
                msg = read()
                if msg is None: break
                m, p, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
                uri = (p.get("textDocument") or {}).get("uri")
                res = None
                if m == "initialize":
                    res = {"capabilities": {"textDocumentSync": 1, "typeDefinitionProvider": True, "implementationProvider": True}}
                elif m == "textDocument/didOpen":
                    docs[uri] = p["textDocument"]["text"]; pub(uri)
                elif m == "textDocument/didChange":
                    docs[uri] = p["contentChanges"][0]["text"]; pub(uri)
                elif m == "textDocument/typeDefinition":
                    res = [{"uri": uri, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}}]
                elif m == "textDocument/implementation":
                    res = [{"uri": uri, "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 9}}}]
                elif m == "workspace/willRenameFiles":
                    old_u = p["files"][0]["oldUri"]
                    res = {"changes": {old_u: [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "# moved\\n"}]}}
                elif m == "custom/ping":
                    res = {"pong": p.get("val", 1)}
                elif m == "exit":
                    break
                if rid is not None and m is not None:
                    send({"jsonrpc": "2.0", "id": rid, "result": res})
        '''), encoding="utf-8")

        (self.profiles / "lsp2.json").write_text(json.dumps({
            "name": "lsp2",
            "extends": "lean",
            "capabilities": ["lsp"],
            "lsp": {"py": [sys.executable, str(fake)], "writethrough": True, "writethrough_wait": 1.0},
        }), encoding="utf-8")
        s = self.session(profile="lsp2")
        self.addCleanup(lsp._unload, s)

        td = self.call(s, "lsp", {"action": "type_definition", "path": "src/app.py", "line": 2, "symbol": "greet"})
        self.assertIn("type definition(s)", self.text(td))
        im = self.call(s, "lsp", {"action": "implementation", "path": "src/app.py", "line": 2, "symbol": "greet"})
        self.assertIn("implementation(s)", self.text(im))
        cp = self.call(s, "lsp", {"action": "capabilities", "path": "src/app.py"})
        self.assertTrue(cp["details"]["capabilities"]["py"]["typeDefinitionProvider"])
        rq = self.call(s, "lsp", {"action": "request", "method": "custom/ping", "params": {"val": 99}})
        self.assertEqual(rq["details"]["result"], {"pong": 99})

        # rename_file
        rf = self.call(s, "lsp", {"action": "rename_file", "path": "src/app.py", "new_path": "src/app_moved.py"})
        self.assertFalse(rf.get("isError"), self.text(rf))
        self.assertFalse((self.dir / "src" / "app.py").exists())
        self.assertTrue((self.dir / "src" / "app_moved.py").read_text(encoding="utf-8").startswith("# moved\n"))

        # reload
        rl = self.call(s, "lsp", {"action": "reload", "path": "src/app_moved.py"})
        self.assertIn("Reloaded py", self.text(rl))

        # post-edit writethrough via agent tool pipeline
        Faux.queue = [{"tool": "write", "args": {"path": "src/app_moved.py", "content": "x = 1  # ERR\n"}}, {"text": "fixed"}]
        s.prompt("write file")
        trs = [e["message"] for e in s.sessions.entries if e.get("type") == "message" and e["message"].get("role") == "toolResult"]
        joined = "\n".join(b.get("text", "") for b in trs[-1]["content"])
        self.assertIn("LSP writethrough diagnostics", joined)
        self.assertIn("found ERR", joined)


# ============================================================================== 10. Keybindings
class TestKeybindingsExpanded(ParityCase):
    def test_89_pi_actions_60_migrations_and_schema(self):
        self.assertEqual(len(keybindings.PI_ACTIONS), 89)
        self.assertEqual(keybindings.ACTIONS["app.voice.toggle"], ("alt+v", ["alt+v"]))
        self.assertEqual(len(keybindings.KEYBINDING_NAME_MIGRATIONS), 60)
        for req in ("app.suspend", "app.thinking.save", "app.clipboard.pasteImage", "app.models.select",
                    "app.tree.filter.default", "app.tree.filter.all", "tui.altScreen.scrollUp", "tui.select.confirm"):
            self.assertIn(req, keybindings.DEFAULT_KEYBINDINGS)

        (self.agent / "keybindings.json").write_text(json.dumps({
            "$schema": "https://pi.dev/schemas/keybindings.json",
            "selectModel": "ctrl+k",
            "pasteImage": "alt+i",
            "app.future.feature": "f8",
        }), encoding="utf-8")
        km = keybindings.load(self.agent)
        self.assertEqual(km.resolve("ctrl+k"), "ctrl+l")
        self.assertEqual(km.resolve("alt+i"), "ctrl+v")
        self.assertEqual(km.problems, [])
        self.assertTrue(any("migrated 'selectModel'" in w for w in km.warnings))

        (self.agent / "keybindings.json").write_text(json.dumps({"$schema": 123}), encoding="utf-8")
        km_bad = keybindings.load(self.agent)
        self.assertTrue(any("$schema" in p for p in km_bad.problems))


# ============================================================================== 11. Inline Images (Sixel)
class TestInlineImagesSixel(ParityCase):
    def test_sixel_encoder_cell_dimensions_and_protocol(self):
        old_dims = inline_images.get_cell_dimensions()
        self.addCleanup(inline_images.set_cell_dimensions, *old_dims)
        self.assertEqual(inline_images.set_cell_dimensions(10, 20), (10, 20))
        self.assertEqual(inline_images.get_cell_dimensions(), (10, 20))

        # 4x8 RGBA checkerboard
        px = bytearray()
        for y in range(8):
            for x in range(4):
                px += bytes((255, 0, 0, 255) if (x + y) % 2 == 0 else (0, 255, 0, 255))
        sixel = inline_images.encode_sixel(bytes(px), 4, 8)
        self.assertTrue(sixel.startswith('\x1bPq"1;1;4;8'))
        self.assertTrue(sixel.endswith("\x1b\\"))
        self.assertIn("-", sixel)  # at least two 6-row bands

        with mock.patch.dict(os.environ, {"OMNI_IMAGES": "sixel"}, clear=False):
            self.assertEqual(inline_images.detect_protocol(), "sixel")
        with mock.patch.dict(os.environ, {"OMNI_IMAGES": "", "TERM": "xterm-sixel", "TERM_PROGRAM": "", "KITTY_WINDOW_ID": ""}, clear=False):
            self.assertEqual(inline_images.detect_protocol(), "sixel")

        b64 = base64.b64encode(_make_png(12, 12)).decode("ascii")
        seq = inline_images.render_inline_image(b64, "image/png", protocol="sixel")
        self.assertTrue(seq.startswith('\x1bPq"1;1;12;12'))
        store = inline_images.ImageStore()
        lines = inline_images.block_lines(store, "sixel", b64, "image/png", 40)
        clean, placements = inline_images.extract(lines)
        painted = inline_images.paint(store, "sixel", placements, {0}, 20)
        self.assertIn("\x1bPq", painted)


# ============================================================================== 12. Modes & Bidirectional RPC
class TestModesRpcComplete(ParityCase):
    def test_rpc_ui_bidirectional_and_31_commands(self):
        emitted = []
        ui = RpcUI(emit=emitted.append, timeout=5.0)
        results = {}

        def ask_all():
            results["sel"] = ui.ext_select(title="Pick", options=["a", "b"])
            results["conf"] = ui.ext_confirm(title="Sure?", message="yes?")
            results["inp"] = ui.ext_input(title="Name?")
            results["ed"] = ui.ext_editor(title="Edit", prefill="x")

        t = threading.Thread(target=ask_all, daemon=True)
        t.start()
        for key, resp in (("sel", {"value": "b"}), ("conf", {"confirmed": True}), ("inp", {"value": "alice"}), ("ed", {"value": "done"})):
            deadline = time.time() + 2.0
            while len(emitted) < {"sel": 1, "conf": 2, "inp": 3, "ed": 4}[key] and time.time() < deadline:
                time.sleep(0.01)
            req = emitted[-1]
            self.assertTrue(ui.handle_response({"type": "extension_ui_response", "id": req["id"], **resp}))
        t.join(timeout=2.0)
        self.assertEqual(results, {"sel": "b", "conf": True, "inp": "alice", "ed": "done"})

        # Full RPC loop via pipes exercising new commands and upgraded payloads
        in_r, in_w = os.pipe()
        out_buf = io.StringIO()
        cmds_payload = [
            {"id": 1, "type": "get_state"},
            {"id": 2, "type": "steer", "message": "look", "images": [{"type": "image", "data": "AA==", "mimeType": "image/png"}]},
            {"id": 3, "type": "follow_up", "message": "next"},
            {"id": 4, "type": "clear_queue"},
            {"id": 5, "type": "prompt", "message": "hello"},
            {"id": 6, "type": "cycle_model"},
            {"id": 7, "type": "get_fork_messages"},
            {"id": 8, "type": "get_entries"},
            {"id": 9, "type": "get_tree"},
            {"id": 10, "type": "clone"},
            {"id": 11, "type": "abort_retry"},
            {"id": 12, "type": "abort_bash"},
            {"id": 13, "type": "new_session", "parentSession": "/tmp/parent.jsonl"},
        ]

        in_file = os.fdopen(in_r, "r", encoding="utf-8")
        out_file = os.fdopen(in_w, "w", encoding="utf-8")

        opts = SessionOptions(cwd=str(self.dir), model="faux/faux-1", no_extensions=True, mode="rpc", agent_dir=str(self.agent), no_mcp=True)

        def feed():
            for c in cmds_payload[:4]:
                out_file.write(json.dumps(c) + "\n")
            out_file.flush()
            out_file.write(json.dumps(cmds_payload[4]) + "\n")
            out_file.flush()
            time.sleep(0.25)
            for c in cmds_payload[5:]:
                out_file.write(json.dumps(c) + "\n")
            out_file.flush()
            out_file.close()

        threading.Thread(target=feed, daemon=True).start()
        try:
            rc = run_rpc(opts, stdin=in_file, stdout=out_buf)
            self.assertEqual(rc, 0)
        finally:
            in_file.close()

        resps = {r["id"]: r for r in (json.loads(l) for l in out_buf.getvalue().splitlines() if l.strip()) if r.get("type") == "response"}
        self.assertIn("isCompacting", resps[1]["data"])
        self.assertIn("autoCompactionEnabled", resps[1]["data"])
        self.assertEqual(resps[4]["data"]["steering"], ["look"])
        self.assertEqual(resps[4]["data"]["followUp"], ["next"])
        self.assertIn("isScoped", resps[6]["data"])
        self.assertTrue(len(resps[7]["data"]["messages"]) >= 1)
        self.assertTrue(len(resps[8]["data"]["entries"]) >= 1)
        self.assertIn("tree", resps[9]["data"])
        self.assertFalse(resps[10]["data"]["cancelled"])
        self.assertTrue(resps[11]["success"])
        self.assertTrue(resps[12]["success"])
        self.assertEqual(resps[13]["data"]["parentSession"], "/tmp/parent.jsonl")

        # fork response includes {text}
        s2 = self.session()
        s2.prompt("fork me")
        uid = [e["id"] for e in s2.sessions.entries if e.get("type") == "message" and e["message"].get("role") == "user"][0]
        in_r2, in_w2 = os.pipe()
        out_buf2 = io.StringIO()
        in_f2 = os.fdopen(in_r2, "r", encoding="utf-8")
        out_f2 = os.fdopen(in_w2, "w", encoding="utf-8")
        out_f2.write(json.dumps({"id": 99, "type": "fork", "entryId": uid}) + "\n")
        out_f2.close()
        opts2 = SessionOptions(cwd=str(self.dir), model="faux/faux-1", no_extensions=True, mode="rpc",
                               agent_dir=str(self.agent), session=str(s2.sessions.file), no_mcp=True)
        run_rpc(opts2, stdin=in_f2, stdout=out_buf2)
        in_f2.close()
        r99 = [json.loads(l) for l in out_buf2.getvalue().splitlines() if '"id": 99' in l or '"id":99' in l][0]
        self.assertEqual(r99["data"]["text"], "fork me")


# ============================================================================== 13. MCP & MCP OAuth
class TestMcpAndOauthExtended(ParityCase):
    def test_cimd_iss_validation_and_ssh_fallback(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/.well-known/oauth-authorization-server"):
                    body = json.dumps({
                        "issuer": base,
                        "authorization_endpoint": base + "/authorize",
                        "token_endpoint": base + "/token",
                        "client_id_metadata_document_supported": True,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
                seen.append((self.path, body))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"access_token": "tok-cimd", "expires_in": 3600}).encode())

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            cfg = {
                "url": f"{base}/mcp",
                "oauth": {"clientRegistration": "cimd", "clientMetadataUrl": "https://client.example/meta.json", "manualRedirect": True},
            }

            def paste_bad_iss(auth_url):
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(auth_url).query))
                return f"{q['redirect_uri']}?code=c1&state={q['state']}&iss=https://evil.example"

            with self.assertRaisesRegex(RuntimeError, "issuer"):
                mcp_oauth.login(self.agent, "srv", cfg, open_browser=lambda _u: None, notify=lambda _m: None, redirect_input_fn=paste_bad_iss)

            def paste_good(auth_url):
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(auth_url).query))
                self.assertEqual(q["client_id"], "https://client.example/meta.json")
                return f"{q['redirect_uri']}?code=c2&state={q['state']}&iss={base}"

            mcp_oauth.login(self.agent, "srv", cfg, open_browser=lambda _u: None, notify=lambda _m: None, redirect_input_fn=paste_good)
            self.assertEqual(mcp_oauth.token_for(self.agent, "srv", cfg), "tok-cimd")
            self.assertEqual(seen[-1][1]["client_id"], "https://client.example/meta.json")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_prompts_auth_provider_override_and_hook(self):
        # Fake HTTP MCP server validating Bearer token + prompts/list + prompts/get
        seen_auth = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n).decode())
                m, rid = req.get("method"), req.get("id")
                if m == "initialize":
                    res = {"protocolVersion": mcp.PROTOCOL_VERSION, "capabilities": {"tools": {}, "prompts": {}}, "serverInfo": {"name": "hp"}}
                elif m == "tools/list":
                    res = {"tools": []}
                elif m == "prompts/list":
                    res = {"prompts": [{"name": "review", "description": "Review PR"}]}
                elif m == "prompts/get":
                    res = {"description": "Review", "messages": [{"role": "user", "content": {"type": "text", "text": f"Check {req['params'].get('arguments', {}).get('pr')}"}}]}
                else:
                    res = {}
                if rid is None:
                    self.send_response(202)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}).encode())

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
        try:
            AuthStorage(self.agent).set_api_key("openai", "sk-reuse-me")
            (self.agent / "mcp.json").write_text(json.dumps({
                "mcpServers": {"phttp": {"url": url, "exposure": "direct", "auth": {"provider": "openai"}}}
            }), encoding="utf-8")
            mcp.set_project_server_override(self.agent, str(self.dir), "phttp", exposure="direct", enabled=True)
            hook_events = []
            mgr = mcp.McpManager(self.agent, str(self.dir), trusted=True, on_servers_change=hook_events.append)
            mgr.load()
            mgr.start()
            mgr.wait_all(10)
            try:
                self.assertTrue(hook_events)
                self.assertIn("Bearer sk-reuse-me", seen_auth)
                self.assertEqual(mgr.list_prompts("phttp")[0]["name"], "review")
                got = mgr.get_prompt("phttp", "review", {"pr": "42"})
                self.assertEqual(got["messages"][0]["content"]["text"], "Check 42")
                td = mgr.tool_defs()["get_mcp_prompt"][0]
                res = td.execute("1", {"server": "phttp", "name": "review", "arguments": {"pr": "7"}})
                self.assertIn("Check 7", self.text(res))
            finally:
                mgr.close()
        finally:
            srv.shutdown()
            srv.server_close()


# ============================================================================== 14. Importers
class TestImporters(ParityCase):
    def test_expand_at_includes_and_all_8_harnesses(self):
        # @-include expansion with cycle guard and fenced code block preservation
        (self.dir / "inc_a.md").write_text("From A\n@./inc_b.md\n", encoding="utf-8")
        (self.dir / "inc_b.md").write_text("From B\n@./inc_a.md\n", encoding="utf-8")
        expanded = importers.expand_at_includes("Top\n@./inc_a.md\n```\n@./inc_a.md\n```\n", self.dir)
        self.assertIn("From A", expanded)
        self.assertIn("From B", expanded)
        self.assertIn("```\n@./inc_a.md\n```", expanded)

        fake_home = Path(tempfile.mkdtemp(prefix="omni-importers-home-"))
        self.addCleanup(shutil.rmtree, fake_home, True)

        # Populate all 8 foreign harnesses in self.dir / fake_home
        (self.dir / ".cursor" / "rules").mkdir(parents=True)
        (self.dir / ".cursor" / "rules" / "style.mdc").write_text("---\ndescription: Style\n---\nUse types.\n@../../inc_b.md\n")
        (self.dir / ".windsurfrules").write_text("Prefer pure functions.\n")
        (self.dir / ".clinerules").write_text("Write docstrings.\n")
        (self.dir / "opencode.json").write_text(json.dumps({
            "model": "openai/gpt-5",
            "mcp": {"oc": {"command": ["python", "s.py"], "environment": {"A": "1"}}},
        }))
        (self.dir / ".claude" / "skills" / "demo-skill").mkdir(parents=True)
        (self.dir / ".claude" / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\nSteps.\n")
        (self.dir / ".claude" / "agents").mkdir(parents=True)
        (self.dir / ".claude" / "agents" / "helper.md").write_text("---\nname: helper\ndescription: helps\n---\nPrompt.\n")
        (fake_home / ".claude" / "projects" / "proj1").mkdir(parents=True)
        (fake_home / ".claude" / "projects" / "proj1" / "sess1.jsonl").write_text(
            json.dumps({"type": "user", "cwd": str(self.dir), "sessionId": "cl-1", "message": {"role": "user", "content": "hi claude"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hello user"}]}}) + "\n"
        )
        (fake_home / ".codex" / "sessions").mkdir(parents=True)
        (fake_home / ".codex" / "config.toml").write_text('model = "openai-codex/gpt-6-sol"\n[mcp_servers.cx]\ncommand = "node"\nargs = ["x.js"]\n')
        (fake_home / ".codex" / "sessions" / "cx1.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cx-1", "cwd": str(self.dir)}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "hi codex"}}) + "\n"
        )
        (fake_home / ".hermes" / "memories").mkdir(parents=True)
        (fake_home / ".hermes" / "sessions").mkdir(parents=True)
        (fake_home / ".hermes" / "config.yaml").write_text("model: anthropic/claude-sonnet-5-5\n")
        (fake_home / ".hermes" / "memories" / "MEMORY.md").write_text("Remember tests.\n")
        (fake_home / ".hermes" / "sessions" / "h1.json").write_text(json.dumps({
            "session_id": "hm-1", "cwd": str(self.dir), "messages": [{"role": "user", "content": "hi hermes"}],
        }))
        (fake_home / ".openclaw" / "sessions").mkdir(parents=True)
        (fake_home / ".openclaw" / "openclaw.json").write_text(json.dumps({
            "agents": {"defaults": {"model": {"primary": "google/gemini-2.5-pro"}}},
            "mcpServers": {"claw": {"url": "https://example.com/mcp"}},
        }))
        (fake_home / ".openclaw" / "sessions" / "oc1.jsonl").write_text(
            json.dumps({"role": "user", "content": "hi openclaw"}) + "\n"
        )

        # Dry run writes nothing
        dry = importers.import_from_harness("all", self.agent, cwd=str(self.dir), dry_run=True, home=fake_home)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["written"], [])
        self.assertFalse((self.agent / "rules").exists())
        self.assertEqual(len(dry["sessions"]), 4)

        # Real import writes valid Pi v3 sessions, rules, skills, agents, memories, configs
        res = importers.import_from_harness("all", self.agent, cwd=str(self.dir), dry_run=False, home=fake_home)
        self.assertTrue((self.agent / "rules" / "cursor-style.md").is_file())
        self.assertIn("From B", (self.agent / "rules" / "cursor-style.md").read_text(encoding="utf-8"))
        self.assertTrue((self.agent / "rules" / "windsurfrules.md").is_file())
        self.assertTrue((self.agent / "rules" / "clinerules.md").is_file())
        self.assertTrue((self.agent / "skills" / "demo-skill" / "SKILL.md").is_file())
        self.assertTrue((self.agent / "agents" / "helper.md").is_file())
        self.assertTrue((self.agent / "memories" / "MEMORY.md").is_file())
        mcp_cfg = json.loads((self.agent / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
        self.assertTrue({"oc", "cx", "claw"} <= set(mcp_cfg))

        for sinfo in res["sessions"]:
            sm = SessionManager(str(self.dir), self.agent)
            sm.open(sinfo["dest"])
            self.assertEqual(sm.header["version"], 3)
            self.assertGreaterEqual(len(sm.build_context()["messages"]), 1)

        # CLI dry-run and apply
        self.assertEqual(importers.cli(["list", "--cwd", str(self.dir), "--home", str(fake_home)], self.agent), 0)
        self.assertEqual(importers.cli(["cursor", "--cwd", str(self.dir), "--home", str(fake_home), "--json"], self.agent), 0)


if __name__ == "__main__":
    unittest.main()
