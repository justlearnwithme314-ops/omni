"""Wave 1 integration tests: profile wiring, CLI routing, and subagent nested tracing spans."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi import caps as capmod, launcher  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import tracing  # noqa: E402
from src.pi.profiles import list_profiles, load_profile  # noqa: E402


class TestWave1Integration(CapCase):
    def test_builtin_modules_and_new_profiles_load(self):
        builtins = capmod.load_builtin()
        for cid in ("opencode-compat", "opencode-snapshot", "prompt-registry"):
            self.assertIn(cid, builtins)
        names = [p["name"] for p in list_profiles()]
        self.assertIn("opencode", names)
        self.assertIn("enterprise", names)
        self.assertIn("opencode-compat", load_profile("opencode")["capabilities"])
        self.assertIn("prompt-registry", load_profile("enterprise")["capabilities"])
        core = self.session(profile="core")
        self.assertEqual(core.active_tool_names, ["read", "bash", "edit", "write"])
        self.assertEqual(core.caps.enabled, [])

    def test_launcher_routes_serve_attach_and_eval_compare(self):
        with patch("src.pi.opencode_server.cli", return_value=0) as mock_srv, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["serve", "--port", "4099"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_srv.call_args[0][0], ["serve", "--port", "4099"])

        with patch("src.pi.opencode_server.cli", return_value=0) as mock_att, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["attach", "http://127.0.0.1:4099"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_att.call_args[0][0], ["attach", "http://127.0.0.1:4099"])

        with patch("src.pi.evals.cli", return_value=0) as mock_ev, \
             patch.object(launcher, "hard_exit", side_effect=lambda c=0: (_ for _ in ()).throw(SystemExit(c))):
            with self.assertRaises(SystemExit) as ctx:
                launcher.maybe_launch_pi(["eval", "compare", "a.json", "b.json"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(mock_ev.call_args[0][0], ["compare", "a.json", "b.json"])

    def test_subagent_creates_nested_agent_span_in_parent_trace(self):
        s = self.session(capabilities=["tracing", "task"], tools="read,bash,edit,write,grep,find,ls", no_session=False)
        Faux.queue = [
            {"tool": "task", "args": {"description": "read a", "prompt": "Read a.txt.", "read_only": True}},
            {"tool": "read", "args": {"path": "a.txt"}},
            {"text": "Read alpha."},
            {"text": "Parent finished."},
        ]
        s.prompt("delegate with tracing")
        tr = tracing.tracer_of(s).last
        self.assertIsNotNone(tr)
        obs = tr["observations"]
        agent_spans = [o for o in obs if o.get("obsType") == "AGENT" and str(o.get("name", "")).startswith("subagent")]
        self.assertEqual(len(agent_spans), 1)
        agent_span = agent_spans[0]
        self.assertEqual(agent_span.get("output"), "Read alpha.")
        child_gens = [o for o in obs if o.get("type") == "generation" and o.get("parentObservationId") == agent_span["id"]]
        child_tools = [o for o in obs if o.get("type") == "span" and o.get("parentObservationId") == agent_span["id"]]
        self.assertGreaterEqual(len(child_gens), 2)
        self.assertGreaterEqual(len(child_tools), 1)
        self.assertTrue(any(o.get("name") == "tool:read" for o in child_tools))


if __name__ == "__main__":
    unittest.main()
