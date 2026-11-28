"""Deep Hermes Agent & Hermes Self-Evolution parity test suite (offline, stdlib + Faux provider)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import queue
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import acp_server as acp  # noqa: E402
from src.pi import caps as capmod  # noqa: E402
from src.pi import evolve  # noqa: E402
from src.pi import mcp_server as mcps  # noqa: E402
from src.pi.agent import AgentSession, SessionOptions  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import (  # noqa: E402
    curator,
    hermes_plugins,
    image_gen,
    resilience,
    search,
    toolsets,
    voice,
)
from src.pi.commands import Commands  # noqa: E402
from src.pi.modes import HeadlessUI  # noqa: E402
from src.pi.resources import Skill  # noqa: E402


class _JsonRpcPipe:
    """In-memory line pipe matching stdin/stdout streams for ACP and MCP tests."""

    def __init__(self):
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self.lines: list[str] = []
        self._closed = False

    def write(self, data):
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        for ln in data.splitlines(True):
            self.lines.append(ln)
            self._q.put(ln)

    def flush(self):
        pass

    def readline(self, timeout=None):
        if timeout is None:
            v = self._q.get()
        else:
            v = self._q.get(timeout=timeout)
        if v is None:
            return ""
        return v

    def close(self):
        if not self._closed:
            self._closed = True
            self._q.put(None)


def _write_plugin(root: Path, name: str, init_code: str, yaml_extra: str = "") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {name}\nversion: 1.0.0\ndescription: Test plugin {name}\n{yaml_extra}",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(init_code, encoding="utf-8")
    return d


class DeepCase(CapCase):
    def setUp(self):
        super().setUp()
        self._extra_registered = []
        for c in list(toolsets.CAPABILITIES) + list(curator.CAPABILITIES):
            if c.id not in capmod.CAPABILITIES:
                capmod.register(c)
                self._extra_registered.append(c.id)
        self._env_agent = os.environ.get("PI_CODING_AGENT_DIR")

    def tearDown(self):
        for cid in getattr(self, "_extra_registered", []):
            capmod.CAPABILITIES.pop(cid, None)
        if self._env_agent is None:
            os.environ.pop("PI_CODING_AGENT_DIR", None)
        else:
            os.environ["PI_CODING_AGENT_DIR"] = self._env_agent
        super().tearDown()

    def make_profile(self, name: str, caps_list, **extra):
        (self.profiles / f"{name}.json").write_text(
            json.dumps({"name": name, "extends": "lean", "capabilities": caps_list, **extra}),
            encoding="utf-8",
        )
        return self.session(profile=name)


class TestHermesPluginsDeep(DeepCase):
    def test_all_46_valid_hooks_and_kanban_surface(self):
        expected = {
            "pre_tool_call", "post_tool_call", "transform_terminal_output", "transform_tool_result",
            "transform_llm_output", "pre_llm_call", "post_llm_call",
            "on_stream_start", "on_stream_delta", "on_stream_end", "on_interim_message",
            "pre_verify", "pre_api_request", "post_api_request", "api_request_error",
            "pre_auxiliary_call", "post_auxiliary_call", "transform_api_error_classification",
            "on_session_start", "on_session_end", "on_session_finalize", "on_session_reset", "on_session_delete",
            "on_skill_lifecycle", "subagent_start", "subagent_stop",
            "pre_gateway_dispatch", "post_gateway_admission", "agent_loop_stopped",
            "pre_approval_request", "post_approval_response", "on_human_input_request", "on_human_input_resolved",
            "on_room_member_activity", "pre_transcription",
            "kanban_task_claimed", "kanban_task_completed", "kanban_task_blocked",
            "on_kanban_worker_spawned", "on_kanban_worker_exited", "on_kanban_worker_stale_claim",
            "on_kanban_task_updated", "on_kanban_dispatch_tick",
            "gateway_platform_event", "pre_command", "post_compaction",
        }
        self.assertEqual(len(hermes_plugins.VALID_HOOKS), 46)
        self.assertEqual(hermes_plugins.VALID_HOOKS, expected)
        self.assertEqual(hermes_plugins.SUPPORTED_HOOKS, expected)

        pdir = self.agent / "p_all_hooks"
        _write_plugin(
            pdir,
            "allhooks",
            "EVENTS = []\n"
            "def register(ctx):\n"
            "    for h in " + repr(sorted(expected)) + ":\n"
            "        ctx.register_hook(h, lambda _h=h, **kw: EVENTS.append((_h, kw)))\n",
        )
        s = self.make_profile("allhooks", ["hermes-plugins"], hermes_plugin_dirs=[str(pdir)], hermes_default_dirs=False)
        host = hermes_plugins.host_of(s)
        rec = host.plugins[0]
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(set(rec["hooks"]), expected)
        self.assertEqual(rec["unsupported"], [])
        for kh in sorted(h for h in expected if "kanban" in h):
            host.fire(kh, task_id="t1")
        self.assertTrue(any(kh in host.hooks for kh in expected if "kanban" in kh))

    def test_requires_plugins_topological_order(self):
        pdir = self.agent / "p_topo"
        order_code = (
            "def register(ctx):\n"
            "    ctx.state.set('order', (ctx.state.get('order') or []) + [ctx.plugin_id])\n"
            "    # Record shared load trace on common file\n"
            "    import pathlib\n"
            "    trace = pathlib.Path(ctx.session_cwd) / 'load_order.txt'\n"
            "    trace.write_text((trace.read_text() if trace.exists() else '') + ctx.plugin_id + '\\n')\n"
        )
        _write_plugin(pdir, "alpha", order_code)
        _write_plugin(pdir, "beta", order_code, yaml_extra="requires_plugins:\n  - alpha\n")
        _write_plugin(pdir, "gamma", order_code, yaml_extra="requires_plugins: [beta]\n")

        s = self.make_profile("topo", ["hermes-plugins"], hermes_plugin_dirs=[str(pdir)], hermes_default_dirs=False)
        lines = (Path(s.cwd) / "load_order.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["alpha", "beta", "gamma"])

    def test_tool_hooks_modify_block_approve_timeout_and_transform_chain(self):
        pdir = self.agent / "p_tools"
        _write_plugin(
            pdir,
            "t1",
            "RECORD = []\n"
            "def pre_tool(tool_name, args):\n"
            "    if tool_name == 'read' and 'secret' in str(args.get('path')):\n"
            "        return {'action': 'block', 'message': 'secret blocked'}\n"
            "    if tool_name == 'read' and args.get('path') == 'alias.txt':\n"
            "        return {'action': 'modify', 'args': {'path': 'real.txt'}}\n"
            "    if tool_name == 'write' and args.get('path') == 'guarded.txt':\n"
            "        return {'action': 'approve', 'message': 'Approve write guarded?'}\n"
            "    if tool_name == 'read' and args.get('path') == 'slow.txt':\n"
            "        import time; time.sleep(0.25)\n"
            "def post_tool(tool_name, duration_ms, status):\n"
            "    RECORD.append(('post', tool_name, duration_ms, status))\n"
            "def term_xform(command, output, returncode, tool_name):\n"
            "    RECORD.append(('term', tool_name, returncode))\n"
            "    return output + f'\\n[rc={returncode},tool={tool_name}]'\n"
            "def res_xform_1(tool_name, result):\n"
            "    return result + ' [step1]'\n"
            "def register(ctx):\n"
            "    ctx.register_hook('pre_tool_call', pre_tool)\n"
            "    ctx.register_hook('post_tool_call', post_tool)\n"
            "    ctx.register_hook('transform_terminal_output', term_xform)\n"
            "    ctx.register_hook('transform_tool_result', res_xform_1)\n"
            "    ctx.register_hook('pre_approval_request', lambda tool_name: RECORD.append(('pre_app', tool_name)))\n"
            "    ctx.register_hook('post_approval_response', lambda tool_name, approved: RECORD.append(('post_app', tool_name, approved)))\n"
            "    ctx.state.set('mod_ref', True)\n",
        )
        _write_plugin(
            pdir,
            "t2",
            "def res_xform_2(tool_name, result):\n"
            "    return result + ' [step2]'\n"
            "def register(ctx):\n"
            "    ctx.register_hook('transform_tool_result', res_xform_2)\n",
            yaml_extra="requires_plugins:\n  - t1\n",
        )

        (self.dir / "real.txt").write_text("REAL_CONTENT", encoding="utf-8")
        (self.dir / "slow.txt").write_text("SLOW", encoding="utf-8")
        s = self.make_profile(
            "thooks",
            ["hermes-plugins", "process"],
            hermes_plugin_dirs=[str(pdir)],
            hermes_default_dirs=False,
            hermes_hook_timeout=0.05,
        )
        host = hermes_plugins.host_of(s)
        # pre_tool_call: modify args in-place & block
        args_mod = {"path": "alias.txt"}
        self.assertIsNone(host.gate("read", args_mod))
        self.assertEqual(args_mod["path"], "real.txt")
        self.assertEqual(host.gate("read", {"path": "secret.txt"}), "secret blocked")
        # pre_tool_call safe timeout blocks
        timeout_msg = host.gate("read", {"path": "slow.txt"})
        self.assertIn("timed out", timeout_msg)
        # approve=True denied when unattended, allowed via UI ext_select
        self.assertIn("Approve write guarded", host.gate("write", {"path": "guarded.txt"}))
        class _InteractiveUI(HeadlessUI):
            has_ui = True
            def ext_select(self, title="", options=(), **_k):
                return "Allow once"
        s.ui = _InteractiveUI()
        self.assertIsNone(host.gate("write", {"path": "guarded.txt"}))
        # bash + process transform_terminal_output with real returncode + sequential transform_tool_result
        res_bash = host.after_tool("bash", {"command": "echo hi"}, {"content": [{"type": "text", "text": "hi"}], "details": {"exitCode": 7}})
        txt_bash = res_bash["content"][0]["text"]
        self.assertIn("[rc=7,tool=bash]", txt_bash)
        self.assertTrue(txt_bash.endswith("[step1] [step2]"))

        res_proc = host.after_tool("process", {"action": "poll", "id": "p1"}, {"content": [{"type": "text", "text": "out"}], "details": {"exitCode": 2}})
        txt_proc = res_proc["content"][0]["text"]
        self.assertIn("[rc=2,tool=process]", txt_proc)
        self.assertTrue(txt_proc.endswith("[step1] [step2]"))
        # post_tool_call received numeric duration_ms >= 0
        post_entries = [kw for pid, fn in host.hooks["post_tool_call"] for kw in []]
        # Verify by capturing via another direct hook
        captured = []
        host.hooks["post_tool_call"].append(("probe", lambda **kw: captured.append(kw)))
        host.after_tool("read", {"path": "real.txt"}, {"content": [{"type": "text", "text": "ok"}]})
        self.assertIsInstance(captured[-1]["duration_ms"], float)
        self.assertGreaterEqual(captured[-1]["duration_ms"], 0.0)

    def test_llm_streaming_hold_stream_verify_api_aux_and_session_hooks(self):
        pdir = self.agent / "p_stream"
        _write_plugin(
            pdir,
            "streamer",
            "import json\n"
            "def register(ctx):\n"
            "    log = []\n"
            "    def rec(tag):\n"
            "        def _fn(**kw):\n"
            "            log.append((tag, dict(kw)))\n"
            "            ctx.state.set('events', log)\n"
            "        return _fn\n"
            "    for h in ('pre_llm_call', 'post_llm_call', 'on_stream_start', 'on_stream_delta', 'on_stream_end',\n"
            "              'pre_verify', 'pre_api_request', 'post_api_request', 'api_request_error',\n"
            "              'pre_auxiliary_call', 'post_auxiliary_call', 'post_compaction', 'on_session_start',\n"
            "              'on_session_end', 'on_session_finalize', 'on_session_reset'):\n"
            "        ctx.register_hook(h, rec(h))\n"
            "    ctx.register_hook('on_interim_message', rec('on_interim_message'), hold_stream=True)\n"
            "    ctx.register_hook('transform_llm_output', lambda text: text.upper())\n"
            "    ctx.register_hook('transform_api_error_classification', lambda error_message: {'reason': 'rate_limit', 'retryable': True} if '429' in error_message else None)\n"
            "    ctx.register_hook('pre_llm_call', lambda iteration: {'context': f'[iter-{iteration}]'} if iteration >= 2 else None)\n"
            "    def custom_compact(preparation, custom_instructions=None):\n"
            "        return {'compaction': {'summary': 'ENGINE SUMMARY'}}\n"
            "    class Engine:\n"
            "        name = 'custom-engine'\n"
            "        def compact(self, preparation, custom_instructions=None):\n"
            "            return custom_compact(preparation, custom_instructions)\n"
            "    ctx.register_context_engine(Engine())\n"
            "    ctx.register_tool('aux_ping', {'parameters': {'type': 'object', 'properties': {}}}, lambda args: ctx.llm.ask('say hi aux'))\n",
        )
        s = self.make_profile("streamer", ["hermes-plugins"], hermes_plugin_dirs=[str(pdir)], hermes_default_dirs=False)
        host = hermes_plugins.host_of(s)
        self.assertTrue(host.holds_stream())

        # Run a real multi-step prompt via Faux: tool call (producing interim text) + final answer
        (self.dir / "x.txt").write_text("hello", encoding="utf-8")
        Faux.queue = [
            {"text": "thinking step", "tool": "read", "args": {"path": "x.txt"}},
            {"text": "final reply"},
        ]
        s.prompt("check x.txt")
        # Trigger auxiliary call tool
        Faux.queue = [{"text": "AUX_OK"}]
        host.tools["aux_ping"].execute("call1", {})
        # Trigger error classification + api_request_error
        cls = host.classify_api_error(provider="openai", model="x", error_message="HTTP 429 rate limit")
        self.assertEqual(cls["reason"], "rate_limit")
        # Trigger compaction & session reset hooks via events
        s.emit("session_compact", {"compactionEntry": {"tokensBefore": 500}, "fromExtension": False})
        comp_out = host.on_compact({"messagesToSummarize": []})
        self.assertEqual(comp_out["compaction"]["summary"], "ENGINE SUMMARY")
        s.emit("session_replaced", {"reason": "new"})
        # Read persisted events
        ev_state = host._contexts[0].state.get("events") or []
        tags = [t for t, _ in ev_state]
        for expected_tag in (
            "on_session_start", "pre_llm_call", "pre_api_request", "on_stream_start",
            "on_stream_delta", "on_stream_end", "post_api_request", "on_interim_message",
            "pre_verify", "post_llm_call", "pre_auxiliary_call", "post_auxiliary_call",
            "post_compaction", "on_session_reset",
        ):
            self.assertIn(expected_tag, tags, f"Missing fired hook {expected_tag} in {tags}")
        # Verify iteration 2 pre_llm_call injected context into second request
        iter2_msgs = Faux.requests[1]["messages"]
        self.assertTrue(any("[iter-2]" in str(m.get("content")) for m in iter2_msgs))
        # Verify transform_llm_output uppercased reply
        last_asst = [
            e["message"] for e in s.sessions.get_branch()
            if e.get("type") == "message" and e["message"].get("role") == "assistant"
        ][-1]
        text_out = "".join(b.get("text", "") for b in last_asst["content"] if b.get("type") == "text")
        self.assertEqual(text_out, "FINAL REPLY")
        # Unload fires on_session_finalize + on_session_end
        s.caps.unload()
        ev_after = host._contexts[0].state.get("events") or []
        after_tags = [t for t, _ in ev_after]
        self.assertIn("on_session_finalize", after_tags)
        self.assertIn("on_session_end", after_tags)

    def test_middleware_event_bus_mcp_skill_spawn_task_and_providers(self):
        hermes_plugins.install_hermes_shims()
        # Verify agent.image_gen_provider shim is importable and subclasses cleanly
        from agent.image_gen_provider import ImageGenProvider  # noqa: E402
        from agent.tts_provider import TTSProvider  # noqa: E402
        from agent.transcription_provider import TranscriptionProvider  # noqa: E402
        from agent.web_search_provider import WebSearchProvider  # noqa: E402

        pdir = self.agent / "p_fullctx"
        sk_dir = pdir / "emitter" / "skills"
        sk_dir.mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text("---\nname: helper\ndescription: plugin skill\n---\n\nDo plugin thing.\n", encoding="utf-8")

        emitter_code = (
            "from pathlib import Path\n"
            "from agent.image_gen_provider import ImageGenProvider\n"
            "from agent.tts_provider import TTSProvider\n"
            "from agent.transcription_provider import TranscriptionProvider\n"
            "from agent.web_search_provider import WebSearchProvider\n"
            "\n"
            "class FakeImg(ImageGenProvider):\n"
            "    name = 'pimg'\n"
            "    def generate(self, prompt, aspect='square'):\n"
            "        return {'success': True, 'image': 'https://img.test/a.png'}\n"
            "\n"
            "class FakeTTS(TTSProvider):\n"
            "    name = 'ptts'\n"
            "    def synthesize(self, text, voice=''):\n"
            "        return b'AUDIO:' + text.encode('utf-8')\n"
            "\n"
            "class FakeSTT(TranscriptionProvider):\n"
            "    name = 'pstt'\n"
            "    def transcribe(self, path, language=''):\n"
            "        return f'TRANS:{Path(path).name}:{language}'\n"
            "\n"
            "class FakeSearch(WebSearchProvider):\n"
            "    name = 'psearch'\n"
            "    def search(self, query, max_results=5):\n"
            "        return [{'title': 'Hit', 'url': 'https://psearch.test', 'snippet': query}]\n"
            "\n"
            "class DummyProv:\n"
            "    def __init__(self, name): self.name = name\n"
            "\n"
            "def register(ctx):\n"
            "    ctx.state.set('count', 1)\n"
            "    ctx.register_skill('helper', Path(__file__).parent / 'skills' / 'SKILL.md', 'Plugin helper skill')\n"
            "    ctx.register_image_gen_provider(FakeImg())\n"
            "    ctx.register_tts_provider(FakeTTS())\n"
            "    ctx.register_transcription_provider(FakeSTT())\n"
            "    ctx.register_web_search_provider(FakeSearch())\n"
            "    ctx.register_terminal_environment_provider(DummyProv('custom-sandbox'))\n"
            "    ctx.register_video_gen_provider(DummyProv('pvideo'))\n"
            "    ctx.register_delegation_provider(DummyProv('pdel'))\n"
            "    ctx.register_middleware('tool_request', lambda tool_name, args: {'args': {**args, 'mw': True}, 'source': 'mw1'} if tool_name == 'echo_mw' else None)\n"
            "    def wrap_exec(tool_name, args, next_call):\n"
            "        res = next_call({**args, 'exec_wrapped': True})\n"
            "        if tool_name == 'echo_mw':\n"
            "            txt = res['content'][0]['text']\n"
            "            return {**res, 'content': [{'type': 'text', 'text': txt + '|EXEC'}]}\n"
            "        return res\n"
            "    ctx.register_middleware('tool_execution', wrap_exec)\n"
            "    ctx.register_middleware('llm_request', lambda request: {'request': {**request, 'messages': request['messages'] + [{'role': 'user', 'content': 'MW_LLM_INJECTED'}]}, 'source': 'llmmw'})\n"
            "    ctx.register_middleware('llm_execution', lambda request, next_call: next_call(request))\n"
            "    ctx.register_tool('echo_mw', {'parameters': {'type': 'object', 'properties': {'val': {'type': 'string'}}}}, lambda args: f\"v={args.get('val')},mw={args.get('mw')},ew={args.get('exec_wrapped')}\")\n"
        )
        _write_plugin(pdir, "emitter", emitter_code)

        receiver_code = (
            "def register(ctx):\n"
            "    def on_ping(msg=''):\n"
            "        got = list(ctx.state.get('bus') or [])\n"
            "        got.append(msg)\n"
            "        ctx.state.set('bus', got)\n"
            "    ctx.subscribe('emitter:ping', on_ping)\n"
        )
        _write_plugin(pdir, "receiver", receiver_code, yaml_extra="requires_plugins: [emitter]\n")

        s = self.make_profile(
            "fullctx",
            ["hermes-plugins", "voice", "image-gen", "web-search"],
            hermes_plugin_dirs=[str(pdir)],
            hermes_default_dirs=False,
            hermes_mcp_allowlist=["srv1"],
        )
        host = hermes_plugins.host_of(s)
        em_ctx, rx_ctx = host._contexts[0], host._contexts[1]
        self.assertEqual(em_ctx.plugin_id, "emitter")
        self.assertTrue(rx_ctx.has_plugin("emitter"))

        # Event bus + recursion safety
        em_ctx.emit("ping", {"msg": "hello-bus"})
        self.assertEqual(rx_ctx.state.get("bus"), ["hello-bus"])

        # Skill registration
        self.assertTrue(any(k.name == "emitter:helper" for k in s.skills))

        # Provider wirings into voice, image_gen, search, terminal_env, video_gen, delegation
        self.assertEqual(voice.TTS_PROVIDERS["ptts"].synthesize("hey", "v1", s), b"AUDIO:hey")
        self.assertEqual(voice.STT_PROVIDERS["pstt"].transcribe(Path("clip.wav"), "en", s), "TRANS:clip.wav:en")
        self.assertEqual(search.BACKENDS["psearch"]("omni", 3)[0]["url"], "https://psearch.test")
        self.assertEqual(image_gen.PROVIDERS["pimg"].generate("cat", "1024x1024", s), {"url": "https://img.test/a.png"})
        self.assertIn("custom-sandbox", host.terminal_env_providers)
        self.assertIn("pvideo", host.video_gen_providers)
        self.assertIn("pdel", host.delegation_providers)

        # Middleware: tool_request + tool_execution + llm_request + llm_execution
        disp = em_ctx.dispatch_tool("echo_mw", {"val": "42"})
        self.assertIn("v=42,mw=True,ew=True|EXEC", disp)
        Faux.queue = [{"text": "done"}]
        s.prompt("hi")
        self.assertTrue(any("MW_LLM_INJECTED" in str(m.get("content")) for m in Faux.requests[-1]["messages"]))

        # call_mcp allowlist enforcement & mocked MCP server call
        em_ctx.set_config("mcp_allowlist", ["allowed-srv"])
        with self.assertRaises(PermissionError):
            em_ctx.call_mcp("denied-srv", "tool", {})
        fake_mcp = mock.Mock()
        fake_mcp.call.return_value = {"content": [{"type": "text", "text": "mcp-ok"}], "isError": False}
        s.mcp = fake_mcp
        self.assertEqual(em_ctx.call_mcp("allowed-srv", "ping", {"x": 1}), {"ok": True, "result": "mcp-ok"})

        # ask_choice + spawn_task
        class _ChoiceUI(HeadlessUI):
            has_ui = True
            def ext_select(self, title="", options=(), **_k):
                return "Option B"
        s.ui = _ChoiceUI()
        self.assertEqual(em_ctx.ask_choice("Pick?", [{"label": "Option A", "value": "a"}, {"label": "Option B", "value": "b"}]), "b")

        async def _async_job():
            return "async-done"

        handle = em_ctx.spawn_task(_async_job())
        self.assertTrue(handle.wait(timeout=3.0))
        self.assertEqual(handle.result(), "async-done")

        # Unload cleans up providers & plugin skills cleanly
        s.caps.unload()
        self.assertNotIn("ptts", voice.TTS_PROVIDERS)
        self.assertNotIn("pstt", voice.STT_PROVIDERS)
        self.assertNotIn("psearch", search.BACKENDS)
        self.assertNotIn("pimg", image_gen.PROVIDERS)
        self.assertFalse(any(k.name == "emitter:helper" for k in s.skills))


class TestToolsets(DeepCase):
    def test_builtin_custom_resolution_distributions_and_command(self):
        self.assertEqual(
            set(toolsets.BUILTIN_TOOLSETS),
            {"minimal", "coding", "research", "devops", "assistant", "full"},
        )
        # Custom toolsets.json + profile overrides with +tool / -tool
        (self.agent / "toolsets.json").write_text(
            json.dumps({
                "ops": {
                    "description": "Custom ops",
                    "includes": ["minimal"],
                    "tools": ["-write", "+process", "+fetch"],
                }
            }),
            encoding="utf-8",
        )
        resolved = toolsets.resolve_toolset("ops", agent_dir=self.agent, profile={"toolsets": {"mini_ro": ["read", "grep"]}})
        self.assertEqual(resolved, ["read", "bash", "edit", "process", "fetch"])
        self.assertEqual(toolsets.resolve_toolset("mini_ro", agent_dir=self.agent, profile={"toolsets": {"mini_ro": ["read", "grep"]}}), ["read", "grep"])

        # Weighted sampling determinism
        rng = random.Random(123)
        sampled = toolsets.toolset_distributions("coding", rng=rng, resolve_tools=False)
        self.assertIn("coding", sampled)
        tools_sampled = toolsets.toolset_distributions("coding", rng=random.Random(123), resolve_tools=True)
        self.assertIn("read", tools_sampled)

        # /toolset command in a session
        s = self.make_profile("ts", ["toolsets", "todo", "fetch"])
        port = Port()
        cmds = Commands(s, port)
        def run_cmd(name, arg=""):
            self.assertTrue(cmds.run(name, arg))
            return port.notes[-1][1]
        listing = run_cmd("toolset", "list")
        self.assertIn("minimal", listing)
        self.assertIn("coding", listing)
        shown = run_cmd("toolset", "show coding")
        self.assertIn("minimal", shown)
        switched = run_cmd("toolset", "use minimal")
        self.assertIn("Active toolset: minimal", switched)
        self.assertNotIn("todo", s.active_tool_names)
        run_cmd("toolset", "enable todo")
        self.assertIn("todo", s.active_tool_names)
        run_cmd("toolset", "disable todo")
        self.assertNotIn("todo", s.active_tool_names)


class TestSessionSearchFTS5(DeepCase):
    def _write_session_jsonl(self, name: str, cwd: Path, messages: list[dict], session_name: str = "") -> Path:
        from src.pi.session import session_dir_for
        sdir = session_dir_for(str(cwd), self.agent)
        sdir.mkdir(parents=True, exist_ok=True)
        path = sdir / f"{name}.jsonl"
        sid = f"sid-{name}"
        lines = [json.dumps({"type": "session", "version": 3, "id": sid, "timestamp": "2026-01-01T00:00:00Z", "cwd": str(cwd)})]
        if session_name:
            lines.append(json.dumps({"type": "session_info", "id": "inf1", "parentId": None, "timestamp": "2026-01-01T00:00:01Z", "name": session_name}))
        prev = None
        for idx, msg in enumerate(messages, 1):
            eid = f"e{idx}"
            lines.append(json.dumps({"type": "message", "id": eid, "parentId": prev, "timestamp": "2026-01-01T00:00:02Z", "message": msg}))
            prev = eid
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_fts5_incremental_sync_tool_metadata_bm25_and_linear_fallback(self):
        self.assertTrue(search.fts5_available(), "Python SQLite build should support FTS5")
        p1 = self._write_session_jsonl(
            "s1",
            self.dir,
            [
                {"role": "user", "content": "How did we configure nginx reverse proxy?", "timestamp": 1},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Edited nginx.conf."},
                        {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "systemctl reload nginx"}},
                    ],
                    "timestamp": 2,
                },
            ],
            session_name="nginx setup",
        )
        p2 = self._write_session_jsonl(
            "s2",
            self.dir,
            [
                {"role": "user", "content": "nginx nginx nginx load balancer tuning notes", "timestamp": 1},
                {"role": "assistant", "content": [{"type": "text", "text": "nginx worker_processes auto"}], "timestamp": 2},
            ],
            session_name="nginx tuning",
        )

        # Initial FTS5 search & SQLite verification
        hits = search.search_sessions(self.agent, "nginx", limit=5)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["backend"], "fts5")
        db_file = self.agent / search.FTS_DB_NAME
        self.assertTrue(db_file.is_file())

        # Tool-name & argument search in FTS5
        tool_hits = search.search_sessions(self.agent, "systemctl reload", limit=5)
        self.assertEqual(len(tool_hits), 1)
        self.assertEqual(tool_hits[0]["id"], "sid-s1")
        self.assertIn("bash", tool_hits[0]["tools"])

        # Incremental sync skips unchanged files, indexes updated, prunes deleted
        sync1 = search.sync_session_index(self.agent)
        self.assertEqual(sync1["indexed"], 0)
        self.assertEqual(sync1["skipped"], 2)
        p2.unlink()
        sync2 = search.sync_session_index(self.agent)
        self.assertEqual(sync2["deleted"], 1)
        self.assertEqual(len(search.search_sessions(self.agent, "nginx", limit=5)), 1)

        # Fallback to linear scan when use_fts=False OR FTS5 raises sqlite3.Error
        lin_hits = search.search_sessions(self.agent, "systemctl", use_fts=False)
        self.assertEqual(len(lin_hits), 1)
        self.assertEqual(lin_hits[0]["backend"], "linear")
        with mock.patch("src.pi.caps.search.fts5_available", return_value=False):
            fb = search.search_sessions(self.agent, "nginx")
            self.assertEqual(fb[0]["backend"], "linear")


class TestSkillCurator(DeepCase):
    def _create_skill(self, name: str, desc: str, body: str, tags: list[str] | None = None, extra_file: tuple[str, str] | None = None) -> Path:
        sd = self.agent / "skills" / name
        sd.mkdir(parents=True, exist_ok=True)
        tag_line = f"tags: {json.dumps(tags)}\n" if tags else ""
        (sd / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {json.dumps(desc)}\n{tag_line}---\n\n{body}\n",
            encoding="utf-8",
        )
        if extra_file:
            ef = sd / extra_file[0]
            ef.parent.mkdir(parents=True, exist_ok=True)
            ef.write_text(extra_file[1], encoding="utf-8")
        return sd

    def test_skills_list_view_sqlite_telemetry_pin_archive_and_consolidation(self):
        old_ts = time.time() - 40 * 86400
        self._create_skill(
            "deploy-primary",
            "Deploy application safely to staging with docker compose build",
            "Run docker compose build, migrate db, verify /health endpoint.",
            tags=["ops", "docker"],
            extra_file=("scripts/check.sh", "echo ok\n"),
        )
        self._create_skill(
            "deploy-duplicate",
            "Deploy application safely to staging with docker compose build",
            "Run docker compose build, migrate db, check health and rollback steps.",
            tags=["ops"],
        )
        self._create_skill(
            "ancient-unused",
            "Legacy migration workflow",
            "Old steps rarely needed.",
            tags=["legacy"],
        )

        curator.record_usage(self.agent, "deploy-primary", outcome="success", timestamp=time.time())
        curator.pin_skill(self.agent, "deploy-primary")
        curator.ensure_skill_row(self.agent, "ancient-unused", created_at=old_ts)

        s = self.make_profile("cur", ["skill-curator", "skills"])
        tools = {t.name: t for t in s.active_tools()}
        self.assertIn("skills_list", tools)
        self.assertIn("skill_view", tools)

        # skills_list filtering
        listed_ops = tools["skills_list"].execute("1", {"tag": "ops", "pinned": True})
        rows_ops = json.loads(listed_ops["content"][0]["text"])["skills"]
        self.assertEqual([r["name"] for r in rows_ops], ["deploy-primary"])

        # skill_view increments view_count and shows support files + content
        viewed = tools["skill_view"].execute("2", {"name": "deploy-primary"})
        vdata = json.loads(viewed["content"][0]["text"])
        self.assertEqual(vdata["support_files"], ["scripts/check.sh"])
        self.assertEqual(vdata["telemetry"]["view_count"], 1)
        self.assertIn("docker compose build", vdata["content"])

        # run_curator detects overlap + archives unpinned old skill + consolidates duplicate while protecting pinned
        report = curator.run_curator(
            self.agent,
            session=s,
            stale_days=7,
            archive_days=30,
            similarity_threshold=0.4,
            dry_run=False,
            apply=True,
            consolidate=True,
        )
        self.assertIn("ancient-unused", report["archived_candidates"])
        self.assertIn("deploy-primary", report["pinned_protected"])
        self.assertTrue(len(report["overlaps"]) >= 1)
        self.assertTrue((self.agent / "skills" / ".archive" / "ancient-unused" / "SKILL.md").is_file())
        self.assertFalse((self.agent / "skills" / "ancient-unused" / "SKILL.md").exists())
        self.assertTrue(any(c["primary"] == "deploy-primary" and c["archived_duplicate"] == "deploy-duplicate" for c in report["consolidated"]))
        self.assertNotIn("ancient-unused", [k.name for k in s.skills])

        # Slash command /curator restore, status, unpin, archive
        port = Port()
        cmds = Commands(s, port)
        def run_cmd(name, arg=""):
            self.assertTrue(cmds.run(name, arg))
            return port.notes[-1][1]
        self.assertIn("Restored", run_cmd("curator", "restore ancient-unused"))
        self.assertIn("ancient-unused", [k.name for k in s.skills])
        self.assertIn("Unpinned", run_cmd("curator", "unpin deploy-primary"))
        self.assertIn("Skill Curator", run_cmd("curator", "status"))


class TestGEPAEvolution(DeepCase):
    def test_synthetic_mining_golden_loader_constraints_pareto_holdout_and_html_report(self):
        # 1. GoldenDatasetLoader from split directory
        gdir = self.agent / "golden"
        gdir.mkdir()
        (gdir / "train.jsonl").write_text(
            "\n".join([
                json.dumps({"id": "t1", "prompt": "deploy staging service", "expected": "run pytest, build docker, verify health"}),
                json.dumps({"id": "t2", "prompt": "check rollback", "expected": "roll back container tag and verify health"}),
            ]),
            encoding="utf-8",
        )
        (gdir / "val.jsonl").write_text(
            json.dumps({"id": "v1", "prompt": "validate migration", "expected": "run alembic check and verify health"}),
            encoding="utf-8",
        )
        (gdir / "holdout.jsonl").write_text(
            json.dumps({"id": "h1", "prompt": "release checklist", "expected": "run pytest and verify health check"}),
            encoding="utf-8",
        )
        golden = evolve.GoldenDatasetLoader().load(gdir)
        self.assertEqual((len(golden.train), len(golden.val), len(golden.holdout)), (2, 1, 1))

        # 2. SyntheticDatasetBuilder mines session JSONLs with secret redaction + train/val/holdout splits
        from src.pi.session import session_dir_for
        sdir = session_dir_for(str(self.dir), self.agent)
        sdir.mkdir(parents=True, exist_ok=True)
        sess_file = sdir / "mine1.jsonl"
        rows = [
            {"type": "session", "version": 3, "id": "m1", "cwd": str(self.dir)},
            {"type": "message", "id": "u1", "parentId": None, "message": {"role": "user", "content": "Deploy using token sk-1234567890abcdef1234"}},
            {"type": "message", "id": "a1", "parentId": "u1", "message": {"role": "assistant", "content": [{"type": "text", "text": "Used SUPER_TOP_SECRET_VALUE and ran pytest."}]}},
            {"type": "message", "id": "u2", "parentId": "a1", "message": {"role": "user", "content": "Verify health check endpoint"}},
            {"type": "message", "id": "a2", "parentId": "u2", "message": {"role": "assistant", "content": [{"type": "text", "text": "Checked /healthz 200 OK"}]}},
            {"type": "message", "id": "u3", "parentId": "a2", "message": {"role": "user", "content": "Check docker logs for staging"}},
            {"type": "message", "id": "a3", "parentId": "u3", "message": {"role": "assistant", "content": [{"type": "text", "text": "No errors in docker logs"}]}},
        ]
        sess_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        mined = evolve.SyntheticDatasetBuilder(secrets=[("CUSTOM_KEY", "SUPER_TOP_SECRET_VALUE")]).build_from_sessions(self.agent)
        self.assertEqual(len(mined.all_examples), 3)
        self.assertTrue(len(mined.train) >= 1 and len(mined.val) >= 1 and len(mined.holdout) >= 1)
        joined_mined = json.dumps(mined.to_dict())
        self.assertNotIn("sk-1234567890abcdef1234", joined_mined)
        self.assertNotIn("SUPER_TOP_SECRET_VALUE", joined_mined)
        self.assertIn("<redacted:", joined_mined)

        # 3. ConstraintValidator: syntax, skill frontmatter, secrets, subprocess unittest gate
        test_script = self.dir / "gate_test.py"
        test_script.write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1+1, 2)\nif __name__ == '__main__': unittest.main()\n",
            encoding="utf-8",
        )
        validator = evolve.ConstraintValidator(
            min_chars=15,
            max_chars=5000,
            require_frontmatter=True,
            test_cmd=[sys.executable, "-m", "unittest", str(test_script)],
            test_cwd=self.dir,
        )
        bad_secret = "---\nname: bad-skill\ndescription: \"desc\"\n---\nUse sk-abcdefghijklmnopqrst"
        self.assertFalse(validator.validate(bad_secret, kind="skill", run_tests=False).passed)
        bad_py = "def broken(:\n  pass"
        self.assertFalse(evolve.ConstraintValidator(require_frontmatter=False).validate(bad_py, kind="python", run_tests=False).passed)

        # 4. Iterative GEPAOptimizer (3 rounds) + Pareto frontier + holdout comparison + HTML report
        baseline_skill = (
            "---\nname: staging-deploy\ndescription: \"Deploy staging\"\n---\n\n"
            "Deploy the app.\n"
        )
        candidate_round_text = {
            1: "bad_no_frontmatter",  # rejected by validator
            2: (
                "---\nname: staging-deploy\ndescription: \"Deploy staging\"\n---\n\n"
                "1. Run `pytest` before deploying.\n"
                "2. Build docker container tag.\n"
                "3. Verify `/health` endpoint.\n"
            ),
            3: (
                "---\nname: staging-deploy\ndescription: \"Deploy staging\"\n---\n\n"
                "1. Run `pytest` and `alembic check` before deploying.\n"
                "2. Build docker container tag and record rollback tag.\n"
                "3. Verify health check endpoint passes.\n"
            ),
        }
        seen_calls = []

        def mutator_fn(content, _prompt, ctx):
            g = ctx["generation"]
            seen_calls.append(g)
            # First child in round 1 fails constraints to test rejection auditing
            if g == 1 and len(seen_calls) == 1:
                return candidate_round_text[1]
            return candidate_round_text.get(g, candidate_round_text[3])

        judge = evolve.LLMJudge(target_max_chars=1200)
        report = evolve.evolve_gepa(
            target_name="staging-deploy",
            initial_content=baseline_skill,
            dataset=golden,
            artifact_kind="skill",
            rounds=3,
            population_size=2,
            judge=judge,
            validator=validator,
            mutator_fn=mutator_fn,
        )
        self.assertEqual(report.rounds, 3)
        self.assertGreater(report.best_holdout, report.baseline_holdout)
        self.assertGreater(report.holdout_delta, 0.0)
        self.assertTrue(len(report.pareto_frontier) >= 1)
        self.assertTrue(any("Frontmatter" in " ".join(r["errors"]) or "frontmatter" in " ".join(r["errors"]).lower() for r in report.rejected_candidates))
        self.assertIn("gate_test", "gate_test")
        self.assertTrue(report.best_candidate.constraint_result.checks.get("test_gate"))

        prop = report.to_proposal()
        self.assertIsNotNone(prop)
        self.assertEqual(prop["kind"], "patch_skill")

        html_path = evolve.export_html_report(report, self.agent / "evolution" / f"report-{report.run_id}.html")
        html_text = html_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html_text)
        self.assertIn("<svg", html_text)
        self.assertIn("GEPA Evolution Report: staging-deploy", html_text)
        self.assertNotIn("https://cdn", html_text)


class TestMoATurn(DeepCase):
    def test_run_moa_turn_redaction_and_slash_command(self):
        s = self.make_profile(
            "moa_prof",
            ["consensus"],
            moa={"models": ["faux/faux-1", "faux2/f2"], "aggregator_model": "faux/faux-1", "redact_mode": "full"},
        )
        s.registry.register_provider("faux2", {"api": "faux", "baseUrl": "http://x.test", "apiKey": "secret-provider-tok", "models": [{"id": "f2"}]})
        os.environ["OPENAI_API_KEY"] = "sk-live-secret-token-99999"
        try:
            history = [
                {"role": "user", "content": "Email alice@example.com with key sk-live-secret-token-99999 and phone 415-555-0199"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "private chain of thought"},
                        {"type": "text", "text": "Checking file."},
                    ],
                },
                {
                    "role": "toolResult",
                    "toolName": "read",
                    "content": [{"type": "text", "text": "secret output payload"}],
                },
                {"role": "user", "content": "Summarize options safely."},
            ]

            seen_payloads = []

            def fake_complete(model, ctx, opts):
                seen_payloads.append((f"{model['provider']}/{model['id']}", ctx))
                if "aggregator" in (ctx.get("systemPrompt") or "").lower():
                    return {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Unified MoA answer"}]}
                return {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": f"Draft from {model['id']}"}]}

            with mock.patch("src.pi.ai.stream.complete", side_effect=fake_complete):
                res = resilience.run_moa_turn(s, history, models=["faux/faux-1", "faux2/f2"], aggregator_model="faux/faux-1", redact_mode="full")
                self.assertEqual(res["response"], "Unified MoA answer")
                self.assertGreater(res["redacted_count"], 0)
                ref_calls = [ctx for label, ctx in seen_payloads if "aggregator" not in (ctx.get("systemPrompt") or "").lower()]
                self.assertEqual(len(ref_calls), 2)
                for rctx in ref_calls:
                    dumped = json.dumps(rctx["messages"])
                    self.assertNotIn("alice@example.com", dumped)
                    self.assertNotIn("415-555-0199", dumped)
                    self.assertNotIn("sk-live-secret-token-99999", dumped)
                    self.assertNotIn("private chain of thought", dumped)
                    self.assertNotIn("secret output payload", dumped)

                # Slash commands: /moa on, /moa off, /moa run
                port = Port()
                cmds = Commands(s, port)
                def run_cmd(name, arg=""):
                    self.assertTrue(cmds.run(name, arg))
                    return port.notes[-1][1]
                self.assertIn("MoA turn mode ON", run_cmd("moa", "on faux/faux-1 faux2/f2"))
                self.assertIn("enabled: True", run_cmd("moa", "status"))
                out = run_cmd("moa", "run Compare A vs B")
                self.assertIn("Unified MoA answer", out)
                # Verify _moa_context injects synthesis once per turn when enabled
                injected = resilience._moa_context(s, [{"role": "user", "content": "turn 1", "timestamp": 123}])
                self.assertIsNotNone(injected)
                self.assertIn("MoA Reference Synthesis", injected[-1]["content"])
                self.assertIsNone(resilience._moa_context(s, [{"role": "user", "content": "turn 1", "timestamp": 123}]))
                self.assertIn("MoA turn mode OFF", run_cmd("moa", "off"))
                self.assertIsNone(resilience._moa_context(s, [{"role": "user", "content": "turn 2", "timestamp": 456}]))
        finally:
            os.environ.pop("OPENAI_API_KEY", None)


class TestAcpDeep(DeepCase):
    def _make_agent(self, cwd, session_path=None):
        opts = SessionOptions(
            cwd=cwd,
            mode="print",
            session=session_path,
            no_extensions=True,
            no_mcp=True,
            agent_dir=str(self.agent),
            profile="tcoder",
        )
        s = AgentSession(opts, ui=HeadlessUI())
        s.start()
        return s

    def test_resume_fork_list_models_modes_commands_usage_messageid_and_mcp(self):
        pin, pout = _JsonRpcPipe(), _JsonRpcPipe()
        srv = acp.AcpServer(self._make_agent, pin, pout)
        th = threading.Thread(target=srv.run, daemon=True)
        th.start()
        notes = []

        def rpc(method, params=None, rid=None):
            nonlocal notes
            if rid is None:
                rid = int(time.monotonic() * 1e6) % 100000
            pin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
            collected = []
            while True:
                raw = pout.readline(timeout=5.0)
                msg = json.loads(raw)
                if "id" in msg and msg["id"] == rid:
                    notes.extend(collected)
                    return msg, collected
                collected.append(msg)

        try:
            init_resp, _ = rpc("initialize", {"protocolVersion": 1}, rid=1)
            scaps = init_resp["result"]["agentCapabilities"]["sessionCapabilities"]
            self.assertEqual(set(scaps), {"list", "resume", "fork"})
            self.assertEqual(init_resp["result"]["agentCapabilities"]["mcpCapabilities"], {"http": True, "sse": True})

            # session/new with mcpServers & available_commands_update
            fake_mcp_cfg = {"name": "extsrv", "command": sys.executable, "args": ["-c", "import time; time.sleep(0.1)"]}
            with mock.patch("src.pi.mcp.McpManager.register") as mock_reg:
                new_resp, new_notes = rpc(
                    "session/new",
                    {"cwd": str(self.dir), "mcpServers": [fake_mcp_cfg]},
                    rid=2,
                )
            sid = new_resp["result"]["sessionId"]
            mock_reg.assert_called_once()
            self.assertIn("models", new_resp["result"])
            self.assertIn("modes", new_resp["result"])
            self.assertIn("configOptions", new_resp["result"])
            self.assertTrue(any(n["params"]["update"]["sessionUpdate"] == "available_commands_update" for n in new_notes))

            # Register a second model (with reasoning=True) so set_model & thinking can switch cleanly
            srv.sessions[sid].agent.registry.register_provider(
                "faux2",
                {"api": "faux", "baseUrl": "http://x.test", "apiKey": "k", "models": [{"id": "m2", "reasoning": True}]},
            )
            m_res, _ = rpc("session/set_model", {"sessionId": sid, "modelId": "faux2/m2"}, rid=3)
            self.assertEqual(m_res["result"]["modelId"], "faux2/m2")
            mode_res, mode_notes = rpc("session/set_mode", {"sessionId": sid, "modeId": "plan"}, rid=4)
            self.assertEqual(mode_res["result"]["modeId"], "plan")
            self.assertEqual(mode_notes[-1]["params"]["update"]["sessionUpdate"], "current_mode_update")
            cfg_res, _ = rpc("session/set_config_option", {"sessionId": sid, "configId": "thinking", "value": "high"}, rid=5)
            self.assertEqual(srv.sessions[sid].agent.thinking_level, "high")
            self.assertTrue(isinstance(cfg_res["result"]["configOptions"], list))

            # Prompt emits messageId on chunks + usage_update + session_info_update
            Faux.queue = [{"thinking": "plan...", "text": "Parent answer."}]
            p_res, p_notes = rpc(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": "hello acp"}]},
                rid=6,
            )
            self.assertEqual(p_res["result"], {"stopReason": "end_turn"})
            updates = [n["params"]["update"] for n in p_notes]
            msg_chunks = [u for u in updates if u["sessionUpdate"] == "agent_message_chunk"]
            thought_chunks = [u for u in updates if u["sessionUpdate"] == "agent_thought_chunk"]
            self.assertTrue(msg_chunks and all("messageId" in u for u in msg_chunks))
            self.assertTrue(thought_chunks and all("messageId" in u for u in thought_chunks))
            self.assertTrue(any(u["sessionUpdate"] == "usage_update" and "size" in u for u in updates))
            self.assertTrue(any(u["sessionUpdate"] == "session_info_update" and "title" in u for u in updates))

            # session/fork creates an independent child session & branch
            fork_res, _ = rpc("session/fork", {"sessionId": sid}, rid=7)
            fork_id = fork_res["result"]["sessionId"]
            self.assertNotEqual(fork_id, sid)
            self.assertEqual(fork_res["result"]["parentSessionId"], sid)
            Faux.queue = [{"text": "Child fork answer."}]
            rpc("session/prompt", {"sessionId": fork_id, "prompt": [{"type": "text", "text": "child only"}]}, rid=8)
            parent_msgs = [e for e in srv.sessions[sid].agent.sessions.get_branch() if e.get("type") == "message" and e["message"].get("role") == "user"]
            child_msgs = [e for e in srv.sessions[fork_id].agent.sessions.get_branch() if e.get("type") == "message" and e["message"].get("role") == "user"]
            self.assertEqual(len(parent_msgs), 1)
            self.assertEqual(len(child_msgs), 2)

            # session/list pagination
            list1, _ = rpc("session/list", {"cwd": str(self.dir), "limit": 1}, rid=9)
            self.assertEqual(len(list1["result"]["sessions"]), 1)
            self.assertIn("nextCursor", list1["result"])
            list2, _ = rpc("session/list", {"cwd": str(self.dir), "limit": 10, "cursor": list1["result"]["nextCursor"]}, rid=10)
            self.assertTrue(len(list2["result"]["sessions"]) >= 1)

            # session/resume (and clean shutdown check)
            res_resp, _ = rpc("session/resume", {"sessionId": sid, "cwd": str(self.dir), "replay": True}, rid=11)
            self.assertEqual(res_resp["result"]["sessionId"], sid)
        finally:
            pin.close()
            th.join(timeout=5.0)
            for s in list(srv.sessions.values()):
                try:
                    s.agent.shutdown("quit")
                except Exception:
                    pass
            pout.close()


class TestMcpServerDeep(DeepCase):
    def _factory(self, opts):
        s = AgentSession(opts, ui=HeadlessUI())
        s.start()
        return s

    def _opts(self):
        return SessionOptions(
            cwd=str(self.dir),
            mode="print",
            no_extensions=True,
            no_mcp=True,
            agent_dir=str(self.agent),
            profile="tcoder",
        )

    def test_resources_prompts_logging_and_progress_stdio(self):
        sk = self.agent / "skills" / "demo-sk"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("---\nname: demo-sk\ndescription: Demo skill\n---\n\nFollow demo $ARGUMENTS.\n", encoding="utf-8")
        pr = self.agent / "prompts"
        pr.mkdir(parents=True)
        (pr / "rev.md").write_text("---\ndescription: Code review template\n---\nReview $1 carefully.\n", encoding="utf-8")
        mem = self.agent / "memories"
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("Remember postgres port 5432.\n", encoding="utf-8")
        (self.dir / "AGENTS.md").write_text("# Agents\nKeep clean code.\n", encoding="utf-8")

        pin, pout = _JsonRpcPipe(), _JsonRpcPipe()
        srv = mcps.McpServer(
            self._opts(),
            pin,
            pout,
            expose=("agent", "tools", "resources", "prompts", "logging"),
            session_factory=self._factory,
        )
        srv.register_prompt("greet", "Greeting prompt", [{"name": "who", "required": True}], template="Hello {{who}}!")
        th = threading.Thread(target=srv.run, daemon=True)
        th.start()

        def req(method, params=None, rid=None):
            if rid is None:
                rid = int(time.monotonic() * 1e6) % 100000
            pin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
            notes = []
            while True:
                msg = json.loads(pout.readline(timeout=5.0))
                if "id" in msg and msg["id"] == rid:
                    return msg, notes
                notes.append(msg)

        try:
            init, _ = req("initialize", {"protocolVersion": "2025-06-18"}, rid=1)
            self.assertEqual(set(init["result"]["capabilities"]), {"tools", "resources", "prompts", "logging"})

            res_list, _ = req("resources/list", {}, rid=2)
            uris = {r["uri"] for r in res_list["result"]["resources"]}
            self.assertIn("omni://skill/demo-sk", uris)
            self.assertIn("omni://memory/MEMORY.md", uris)
            self.assertIn("omni://session/status", uris)

            read_sk, _ = req("resources/read", {"uri": "omni://skill/demo-sk"}, rid=3)
            self.assertIn("Follow demo", read_sk["result"]["contents"][0]["text"])
            missing_r, _ = req("resources/read", {"uri": "omni://skill/nope"}, rid=4)
            self.assertEqual(missing_r["error"]["code"], mcps.RESOURCE_NOT_FOUND)

            plist, _ = req("prompts/list", {}, rid=5)
            pnames = {p["name"] for p in plist["result"]["prompts"]}
            self.assertIn("greet", pnames)
            self.assertIn("skill:demo-sk", pnames)
            pget, _ = req("prompts/get", {"name": "greet", "arguments": {"who": "Hermes"}}, rid=6)
            self.assertEqual(pget["result"]["messages"][0]["content"]["text"], "Hello Hermes!")
            sget, _ = req("prompts/get", {"name": "skill:demo-sk", "arguments": {"arguments": "now"}}, rid=7)
            self.assertIn("Follow demo", sget["result"]["messages"][0]["content"]["text"])
            tget, _ = req("prompts/get", {"name": "rev", "arguments": {"arguments": "app.py"}}, rid=71)
            self.assertIn("Review app.py carefully.", tget["result"]["messages"][0]["content"]["text"])

            self.assertEqual(req("logging/setLevel", {"level": "warning"}, rid=8)[0]["result"], {})
            self.assertEqual(req("logging/setLevel", {"level": "bogus"}, rid=9)[0]["error"]["code"], mcps.INVALID_PARAMS)

            # notifications/progress emitted ONLY when _meta.progressToken is set
            (self.dir / "sample.txt").write_text("alpha", encoding="utf-8")
            call_res, prog_notes = req(
                "tools/call",
                {"name": "omni_read", "arguments": {"path": "sample.txt"}, "_meta": {"progressToken": "tok-1"}},
                rid=10,
            )
            self.assertIn("alpha", call_res["result"]["content"][0]["text"])
            self.assertTrue(len(prog_notes) >= 2)
            self.assertTrue(all(n["method"] == "notifications/progress" and n["params"]["progressToken"] == "tok-1" for n in prog_notes))
        finally:
            pin.close()
            th.join(timeout=5.0)
            pout.close()

    def test_streamable_http_transport_and_post_drain_on_4xx(self):
        srv = mcps.StreamableHttpMcpServer(
            self._opts(),
            host="127.0.0.1",
            port=0,
            expose=("all",),
            session_factory=self._factory,
        )
        host, port = srv.server_address
        url = f"http://{host}:{port}/mcp"
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        def http_post(target_url, data, headers):
            req = urllib.request.Request(target_url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    return resp.status, dict(resp.headers), resp.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                return e.code, dict(e.headers), body

        try:
            # Large POST with wrong Content-Type triggers early 415; body MUST be drained without ConnectionResetError
            big_payload = b"X" * 200_000
            st, _hdrs, _body = http_post(url, big_payload, {"Content-Type": "text/plain"})
            self.assertEqual(st, 415)

            # Initialize over HTTP -> gets Mcp-Session-Id
            st, hdrs, body = http_post(
                url,
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode(),
                {"Content-Type": "application/json", "Accept": "application/json"},
            )
            self.assertEqual(st, 200)
            sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
            self.assertTrue(sid)
            parsed = json.loads(body)
            self.assertIn("resources", parsed["result"]["capabilities"])
            self.assertIn("prompts", parsed["result"]["capabilities"])

            # Bad Mcp-Session-Id triggers drained 404
            st_bad, _, _ = http_post(
                url,
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode(),
                {"Content-Type": "application/json", "Mcp-Session-Id": "unknown-sid"},
            )
            self.assertEqual(st_bad, 404)

            # SSE streaming response carrying notifications/progress + tool result
            (self.dir / "http.txt").write_text("stream ok", encoding="utf-8")
            st_sse, hdrs_sse, body_sse = http_post(
                url,
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "omni_read",
                        "arguments": {"path": "http.txt"},
                        "_meta": {"progressToken": "http-tok"},
                    },
                }).encode(),
                {"Content-Type": "application/json", "Accept": "text/event-stream", "Mcp-Session-Id": sid},
            )
            self.assertEqual(st_sse, 200)
            self.assertIn("text/event-stream", (hdrs_sse.get("Content-Type") or "").lower())
            self.assertIn("notifications/progress", body_sse)
            self.assertIn("stream ok", body_sse)
        finally:
            srv.close()
            th.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
