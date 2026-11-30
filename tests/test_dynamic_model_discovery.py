"""Offline tests for dynamic model discovery (`src/pi/ai/discovery.py`), Antigravity grouping/routing,
Node extension `refreshModels` + `ctx.modelRegistry.refresh`, `/model` auto-fetch, and Web Studio refresh.
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from test_pi_runtime import _node_ok  # noqa: E402
import importlib  # noqa: E402
stream_mod = importlib.import_module("src.pi.ai.stream")  # noqa: E402
from src.pi import web  # noqa: E402
from src.pi.ai import discovery  # noqa: E402
from src.pi.commands import Commands  # noqa: E402


class _Port:
    def __init__(self, answers=None):
        self.notes, self.selects, self.answers = [], [], list(answers or [])

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def select(self, title, options, initial=None):
        self.selects.append((title, list(options)))
        return self.answers.pop(0) if self.answers else None


EXT_REFRESH = textwrap.dedent('''
    export default function (pi) {
      let version = 1;
      pi.registerProvider("dyn-ext", {
        name: "Dynamic Ext",
        baseUrl: "https://dyn.invalid",
        api: "dyn-api",
        models: [
          { id: "dyn-seed", name: "Seed Model", reasoning: false, input: ["text"], contextWindow: 8000, maxTokens: 1024,
            cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } }
        ],
        async refreshModels(ctx) {
          if (!ctx.allowNetwork) return [];
          const next = [
            { id: "dyn-seed", name: "Seed Model", reasoning: false, input: ["text"], contextWindow: 8000, maxTokens: 1024,
              cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } },
            { id: "dyn-live-" + version, name: "Live Model " + version, reasoning: true, input: ["text", "image"],
              contextWindow: 128000, maxTokens: 8192, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } },
          ];
          version += 1;
          await ctx.publish({ persist: { models: next, checkedAt: Date.now() } });
          return next;
        },
        async *streamSimple(model, context, options) {
          yield { type: "done", message: { role: "assistant", content: [{ type: "text", text: "ok" }], stopReason: "stop" } };
        }
      });

      pi.registerCommand("trigger-refresh", {
        description: "Trigger modelRegistry.refresh",
        handler: async (_args, ctx) => {
          const res = await ctx.modelRegistry.refresh({ force: true, providers: ["dyn-ext"] });
          ctx.ui?.notify?.("refreshed:" + JSON.stringify(res.updated || []) + ";errSize=" + res.errors.size, "info");
        }
      });
    }
''')


class TestDynamicModelDiscovery(CapCase):
    def test_antigravity_grouping_fetch_cache_and_routing(self):
        calls = {"count": 0, "fail": False}
        payload = {
            "models": {
                "gemini-3.9-flash-low": {"displayName": "Gemini 3.9 Flash (Low)", "maxTokens": 1_048_576, "maxOutputTokens": 65_536, "supportsThinking": True, "supportsImages": True},
                "gemini-3.9-flash-medium": {"displayName": "Gemini 3.9 Flash (Medium)", "maxTokens": 1_048_576, "maxOutputTokens": 65_536, "supportsThinking": True},
                "gemini-3.9-flash-high": {"displayName": "Gemini 3.9 Flash (High)", "maxTokens": 1_048_576, "maxOutputTokens": 65_536, "supportsThinking": True},
                "gemini-4-nova-xhigh": {"displayName": "Gemini 4 Nova (Extra High)", "supportsThinking": True},
                "gemini-4-nova-low": {"displayName": "Gemini 4 Nova (Low)", "supportsThinking": True},
                "claude-sonnet-4-6-thinking": {"displayName": "Claude Sonnet 4.6 (Thinking)", "maxTokens": 200_000, "supportsThinking": True},
                "plain-unsuffixed-chat": {"displayName": "Plain Chat", "supportsThinking": False, "supportsImages": False},
                "MODEL_PLACEHOLDER_99": {"displayName": "Internal Placeholder"},
                "chat_internal_1": {"displayName": "Chat Internal"},
                "gemini-3.1-flash-image": {"displayName": "Gemini Image"},
            },
            "agentModelSorts": [
                {"groups": [{"modelIds": [
                    "gemini-3.9-flash-low", "gemini-3.9-flash-medium", "gemini-3.9-flash-high",
                    "gemini-4-nova-xhigh", "gemini-4-nova-low",
                    "claude-sonnet-4-6-thinking", "plain-unsuffixed-chat",
                    "MODEL_PLACEHOLDER_99", "chat_internal_1", "gemini-3.1-flash-image",
                ]}]}
            ],
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                calls["count"] += 1
                if calls["fail"]:
                    self.send_response(503)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        with patch.dict(os.environ, {"OMNI_ANTIGRAVITY_BASE_URL": base, "PI_OFFLINE": "0"}):
            s = self.session()
            s.auth.set_oauth("google-antigravity", {"access": "tok-1", "refresh": "ref-1", "expires": 9_999_999_999_999, "projectId": "proj-1"})
            rep = s.refresh_models(providers=["google-antigravity"], force=True)
            self.assertEqual(rep["errors"], {})
            self.assertEqual(calls["count"], 1)

            g39 = s.registry.find("google-antigravity", "gemini-3.9-flash")
            self.assertIsNotNone(g39)
            self.assertTrue(g39["reasoning"])
            self.assertEqual(g39["wireVariants"], {"low": "gemini-3.9-flash-low", "medium": "gemini-3.9-flash-medium", "high": "gemini-3.9-flash-high"})
            self.assertEqual(stream_mod.antigravity_wire_model("gemini-3.9-flash", "high", g39["wireVariants"]), "gemini-3.9-flash-high")
            self.assertEqual(stream_mod.antigravity_wire_model("gemini-4-nova", "max", s.registry.find("google-antigravity", "gemini-4-nova")["wireVariants"]), "gemini-4-nova-xhigh")

            plain_m = s.registry.find("google-antigravity", "plain-unsuffixed-chat")
            self.assertIsNotNone(plain_m)
            self.assertFalse(plain_m["reasoning"])
            self.assertIsNone(s.registry.find("google-antigravity", "MODEL_PLACEHOLDER_99"))
            self.assertIsNone(s.registry.find("google-antigravity", "chat_internal_1"))

            # TTL cache prevents duplicate live fetch on non-forced /model open
            port = _Port(answers=[None])
            cmds = Commands(s, port)
            prov_rows = None
            # Open picker: pick google-antigravity then cancel
            # Find index of google-antigravity in authed order
            cmds.cmd_model("")
            prov_rows = port.selects[0][1]
            ga_idx = next(i for i, r in enumerate(prov_rows) if "google-antigravity" in r)
            port2 = _Port(answers=[ga_idx, None])
            Commands(s, port2).cmd_model("")
            self.assertEqual(calls["count"], 1)  # used fresh TTL cache
            model_labels = port2.selects[1][1]
            self.assertTrue(any("gemini-3.9-flash" in r for r in model_labels))
            self.assertIn("  ← back to providers", model_labels)

            # Force refresh failure keeps last-known-good catalog intact on disk and in registry
            calls["fail"] = True
            rep_fail = s.refresh_models(providers=["google-antigravity"], force=True)
            self.assertIn("google-antigravity", rep_fail["errors"])
            self.assertIsNotNone(s.registry.find("google-antigravity", "gemini-3.9-flash"))

            # New session hydrates last-known-good models immediately from disk cache without network
            s2 = self.session(agent_dir=str(s.agent_dir))
            self.assertIsNotNone(s2.registry.find("google-antigravity", "gemini-3.9-flash"))

    def test_openai_anthropic_google_fetchers(self):
        class MultiHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                if self.path == "/v1/models" and self.headers.get("x-api-key") == "ant-k":
                    data = {"data": [{"id": "claude-custom-4", "display_name": "Claude Custom 4"}]}
                elif self.path.startswith("/models?key=goog-k"):
                    data = {"models": [{"name": "models/gemini-live-9", "displayName": "Gemini Live 9", "supportedGenerationMethods": ["generateContent"]}]}
                elif self.path == "/v1/models":
                    data = {"data": [{"id": "gpt-live-99", "context_length": 256000}]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(data).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MultiHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        with patch.dict(os.environ, {"PI_OFFLINE": "0"}):
            s = self.session()
            (s.agent_dir / "models.json").write_text(
                json.dumps({
                    "providers": {
                        "openai": {"baseUrl": f"{base}/v1"},
                        "anthropic": {"baseUrl": base},
                        "google": {"baseUrl": base},
                    }
                }),
                encoding="utf-8",
            )
            s.registry.reload()
            s.auth.set_api_key("openai", "oa-k")
            s.auth.set_api_key("anthropic", "ant-k")
            s.auth.set_api_key("google", "goog-k")
            rep = s.refresh_models(providers=["openai", "anthropic", "google"], force=True)
            self.assertEqual(rep["errors"], {})
            self.assertIsNotNone(s.registry.find("openai", "gpt-live-99"))
            self.assertIsNotNone(s.registry.find("anthropic", "claude-custom-4"))
            self.assertIsNotNone(s.registry.find("google", "gemini-live-9"))

            # Web Studio /api/models?refresh=1 works
            s.ui = web.WebUI(web.Hub())
            wsrv = web.serve(s, port=0, token="K")
            self.addCleanup(lambda: (wsrv.shutdown(), wsrv.server_close()))
            req = urllib.request.Request(wsrv.url.split("/?")[0] + "/api/models?refresh=1&provider=openai", headers={"X-Omni-Key": "K"})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = json.loads(r.read().decode("utf-8"))
            self.assertTrue(any(m["key"] == "openai/gpt-live-99" for m in body["models"]))

    @unittest.skipUnless(_node_ok(), "Node >= 22.13 required for the extension host")
    def test_extension_refresh_models_and_command_flow(self):
        ext = self.dir / "ext_refresh.ts"
        ext.write_text(EXT_REFRESH, encoding="utf-8")
        with patch.dict(os.environ, {"PI_OFFLINE": "0"}):
            s = self.session(no_extensions=False, extensions=[str(ext)])
            self.addCleanup(s.shutdown)
            self.assertIn("dyn-ext", s.ext.refreshable_providers)
            s.auth.set_api_key("dyn-ext", "secret-key")

            # Extension command calling ctx.modelRegistry.refresh({ force: true, providers: ["dyn-ext"] })
            s.ext.run_command("trigger-refresh", "")
            self.assertIsNotNone(s.registry.find("dyn-ext", "dyn-live-1"))
            self.assertTrue((s.agent_dir / "models-store.json").is_file())

            # `/model refresh dyn-ext` advances to version 2
            port = _Port()
            Commands(s, port).cmd_model("refresh dyn-ext")
            self.assertIsNotNone(s.registry.find("dyn-ext", "dyn-live-2"))
            self.assertTrue(any("Refreshed models:" in m for _, m in port.notes))

    def test_gemini4_neon_carbon_hydrogen_xhigh_grouping_and_routing(self):
        raw_models = {
            "gemini-4-neon-low": {"displayName": "Gemini 4 Neon (Low)", "supportsThinking": True},
            "gemini-4-neon-medium": {"displayName": "Gemini 4 Neon (Medium)", "supportsThinking": True},
            "gemini-4-neon-high": {"displayName": "Gemini 4 Neon (High)", "supportsThinking": True},
            "gemini-4-neon-xhigh": {"displayName": "Gemini 4 Neon (XHigh)", "supportsThinking": True},
            "gemini-4-carbon-low": {"displayName": "Gemini 4 Carbon (Low)", "supportsThinking": True},
            "gemini-4-carbon-medium": {"displayName": "Gemini 4 Carbon (Medium)", "supportsThinking": True},
            "gemini-4-carbon-high": {"displayName": "Gemini 4 Carbon (High)", "supportsThinking": True},
            "gemini-4-hydrogen-low": {"displayName": "Gemini 4 Hydrogen (Low)", "supportsThinking": True},
            "gemini-4-hydrogen-medium": {"displayName": "Gemini 4 Hydrogen (Medium)", "supportsThinking": True},
            "gemini-4-hydrogen-high": {"displayName": "Gemini 4 Hydrogen (High)", "supportsThinking": True},
            "gemini-4-hydrogen-xhigh": {"displayName": "Gemini 4 Hydrogen (XHigh)", "supportsThinking": True},
        }
        sorts = [{"displayName": "Recommended", "groups": [{"modelIds": list(raw_models.keys())}]}]
        built = discovery.build_antigravity_models(raw_models, sorts)
        by_id = {m["id"]: m for m in built}
        self.assertEqual(sorted(by_id.keys()), ["gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon"])
        self.assertEqual(by_id["gemini-4-neon"]["wireVariants"]["xhigh"], "gemini-4-neon-xhigh")
        self.assertEqual(by_id["gemini-4-hydrogen"]["wireVariants"]["xhigh"], "gemini-4-hydrogen-xhigh")
        self.assertEqual(stream_mod.antigravity_wire_model("gemini-4-neon", "xhigh", by_id["gemini-4-neon"]["wireVariants"]), "gemini-4-neon-xhigh")
        self.assertEqual(stream_mod.antigravity_wire_model("gemini-4-neon", "max", by_id["gemini-4-neon"]["wireVariants"]), "gemini-4-neon-xhigh")
        self.assertEqual(stream_mod.antigravity_wire_model("gemini-4-hydrogen", "max", by_id["gemini-4-hydrogen"]["wireVariants"]), "gemini-4-hydrogen-xhigh")
        self.assertEqual(stream_mod.antigravity_wire_model("gemini-4-carbon", "high", by_id["gemini-4-carbon"]["wireVariants"]), "gemini-4-carbon-high")


if __name__ == "__main__":
    unittest.main()
