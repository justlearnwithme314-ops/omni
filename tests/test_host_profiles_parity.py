"""Offline tests for the upgraded Node ESM extension host (OMP/OpenClaw/OpenCode),
customizable JSON/YAML profiles + overlays + 8-harness presets, and live 8-harness parity reporter.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from test_pi_runtime import _node_ok  # noqa: E402
from src.pi import parity, profiles  # noqa: E402
from src.pi.ai import Faux  # noqa: E402


OMP_EXT = textwrap.dedent('''
    import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

    export default function (pi: ExtensionAPI) {
      const z = pi.zod;
      const T = pi.typebox.Type;
      const schema = z.object({
        word: z.string().min(2),
        times: z.number().int().min(1).optional().default(2),
      });
      const parsed = schema.parse({ word: "hello" });
      const bad = schema.safeParse({ word: "x" });
      if (bad.success) throw new Error("expected zod validation error");

      const tbCheck = pi.typebox.Value.Check(T.Object({ a: T.String() }), { a: "ok" });
      const samePi = pi.pi === pi;

      pi.registerFileWriteFallback("mem-write", async (p) => ({ ok: true, path: p.path }));
      pi.registerFileDeleteFallback("mem-del", async (p) => ({ ok: true, path: p.path }));
      pi.registerShortcut("ctrl+y", { description: "First", handler: async () => {} });
      const conflict = pi.getShortcutConflict("CTRL+Y");
      const noConflict = pi.getShortcutConflict("ctrl+shift+z");

      pi.registerAssistantThinkingRenderer((thinking) => ["[THINK] " + thinking]);
      pi.registerAssistantTextRenderer((text) => ["[TEXT] " + text]);
      pi.registerTranscriptPresenter((entries) => ["[TRANSCRIPT:" + entries.length + "]"]);
      pi.registerLinkScheme("omni", (ev) => ({ opened: ev.url }));
      pi.registerComposerShape("compact", { border: "rounded", padding: 1 });
      const tiers = pi.getServiceTiers();
      pi.setServiceTier("priority");

      const recorded: string[] = [];
      const obsEvents = [
        "session_switch", "session_branch", "session_stop", "assistant_message",
        "auto_compaction_start", "auto_compaction_end", "auto_retry_start", "auto_retry_end",
        "retry_fallback_applied", "retry_fallback_succeeded", "ttsr_triggered", "todo_reminder",
        "goal_updated", "credential_disabled", "tool_approval_resolved",
        "plan_review_requested", "plan_review_resolved", "mode_changed", "mcp_notification",
      ];
      for (const ev of obsEvents) {
        pi.on(ev, async () => { recorded.push(ev); return { seen: ev }; });
      }
      pi.on("session_before_branch", async (e) => e?.deny ? { cancel: true } : { ok: true });
      pi.on("session.compacting", async () => ({ context: ["preserve-invariant"] }));
      pi.on("before_subagent_spawn", async (e) => ({ prompt: String(e.prompt || "") + " [enriched]" }));
      pi.on("tool_approval_requested", async (e) => ({ decision: e.toolName === "danger" ? "deny" : "allow" }));
      pi.on("user_python", async (e) => ({ result: "py:" + String(e.code || "") }));
      pi.on("link_activate", async (e) => { recorded.push("link_activate:" + e.url); return { handled: true }; });

      pi.registerTool({
        name: "omp_probe",
        label: "OMP Probe",
        description: "Exercise OMP APIs and Context",
        parameters: z.object({ mode: z.string().optional() }),
        async execute(_id, _params, _sig, _upd, ctx) {
          const snap = ctx.getAsyncJobSnapshot();
          const proto = ctx.localProtocolOptions;
          const models = ctx.models.getAll();
          const pr = ctx.openPlanReview({ title: "Review", plan: "Do step 1" });
          const pendingPr = ctx.getPendingPlanReview();
          const resolvedPr = ctx.resolvePlanReview({ approved: true, feedback: "looks good" });
          const afterPr = ctx.getPendingPlanReview();

          ctx.sessionModes.set("review");
          const curMode = ctx.sessionModes.get();
          const ann = ctx.annotations.add({ line: 3, text: "check here" });
          const annCount = ctx.annotations.list().length;
          ctx.annotations.remove(ann.id);

          const live = ctx.startLive({ title: "probe" });
          live.update({ pct: 50 });
          live.close({ done: true });

          const eph = await ctx.runEphemeralTurn("quick side turn");
          const linkAvail = ctx.ui.getLinkClicksAvailable();
          ctx.ui.rerenderMessage("m1");
          ctx.ui.refreshTranscript();

          pi.sendMessage({ customType: "aside-note", content: "FYI aside" }, { deliverAs: "aside" });
          pi.sendUserMessage("aside ping", { deliverAs: "aside" });
          pi.setLabel("omp-checkpoint-1");

          return {
            content: [{
              type: "text",
              text: JSON.stringify({
                parsed,
                tbCheck,
                samePi,
                conflictExt: conflict?.extension,
                noConflict,
                tiersCount: tiers.length,
                snapJobs: Array.isArray(snap.jobs),
                protoProtocol: proto.protocol,
                hasFauxModel: models.some((m) => m.id === "faux-1"),
                pendingTitle: pendingPr?.title,
                resolvedApproved: resolvedPr?.approved,
                clearedAfter: afterPr === null,
                curMode,
                annCount,
                ephText: eph.text,
                linkAvail,
                agentIdle: typeof ctx.agent.isIdle === "boolean",
                recordedCount: recorded.length,
                prId: pr.id,
              }),
            }],
          };
        },
      });
    }
''')


OPENCLAW_FULL = textwrap.dedent('''
    import {
      definePluginEntry,
      createLazyRuntimeModule,
      resolvePluginConfig,
      normalizePluginId,
      jsonResult,
    } from "openclaw/plugin-sdk/plugin-entry";

    const lazyHelper = createLazyRuntimeModule(() => ({ ping: () => "lazy-pong" }));

    export default definePluginEntry({
      id: "full-claw",
      name: "Full Claw",
      register(api) {
        const resolvedCfg = resolvePluginConfig(api);
        const rtCfg = api.runtime.config.current();
        api.runtime.logger.info("full-claw initializing");
        const deepResult = api.runtime.channel.routing.deep.nested("x");

        api.registerTool({
          name: "claw_inspect",
          description: "Inspect config & runtime proxy",
          parameters: { type: "object", properties: { arg: { type: "string" } } },
          async execute(_id, params) {
            const mod = await lazyHelper();
            return jsonResult({
              arg: params.arg || "",
              pluginMode: resolvedCfg.mode,
              rtMode: rtCfg?.plugins?.entries?.["full-claw"]?.config?.mode,
              deepOk: Boolean(deepResult),
              lazy: mod.ping(),
              normId: normalizePluginId("Full Claw!"),
            });
          },
        });

        api.registerProvider({
          id: "claw-prov",
          name: "Claw Provider",
          baseUrl: "https://claw.invalid",
          api: "openai-completions",
          models: [{ id: "claw-1", name: "Claw 1", reasoning: false, input: ["text"], contextWindow: 8000, maxTokens: 512,
                     cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } }],
        });
        api.registerModelCatalogProvider({
          id: "claw-cat",
          discover: async () => [{ id: "cat-model-1" }],
        });
        api.registerChannel({ id: "claw-chat", send: async () => ({ ok: true }) });
        let started = false;
        api.registerService({
          id: "claw-svc",
          start() { started = true; },
          stop() { started = false; },
        });
        api.registerGatewayMethod("claw.echo", async (p) => ({ echoed: p.msg, started }));
        api.registerHttpRoute({ path: "/claw/health", method: "GET", handler: async () => ({ status: 200, ok: true }) });
        api.registerCli({ name: "claw-cli", description: "Claw CLI", handler: async (args) => ({ ran: args }) });
        api.registerMemoryCapability({ id: "claw-mem", recall: async () => [] });
        api.registerMemoryPromptSupplement(() => "CLAW-MEM-SUPPLEMENT");
        api.registerContextEngine({ id: "claw-ctx", transformContext: async ({ messages }) => messages });
        api.registerSpeechProvider({ id: "claw-tts", synthesize: async (txt) => ({ audio: "wav:" + txt }) });
        api.registerWebSearchProvider({ id: "claw-search", search: async (q) => [{ title: "Hit:" + q }] });
        api.registerImageGenerationProvider({ id: "claw-img", generate: async (p) => ({ url: "mem://" + p }) });
        api.registerAgentToolResultMiddleware((ev) => {
          if (ev.toolName === "claw_inspect") {
            const prev = ev.content?.[0]?.text || "";
            return { content: [{ type: "text", text: prev + " [mw]" }] };
          }
          return undefined;
        });
        api.registerSecurityAuditCollector(async () => ({ ok: true, checks: 1 }));

        api.on("after_tool_call", (ev) => {
          if (ev.toolName === "claw_inspect") {
            const txt = ev.content?.[0]?.text || "";
            return { content: [{ type: "text", text: txt + " [after]" }] };
          }
          return undefined;
        });
        api.on("resolve_exec_env", () => ({ env: { CLAW_EXEC_ENV: "injected42" } }));
        api.on("before_model_resolve", (ev) => ({ ...ev, resolvedBy: "full-claw" }));
        api.on("before_compaction", () => ({ cancel: false }));
        api.on("gateway_start", () => ({ booted: true }));
        api.on("gateway_stop", () => ({ stopped: true }));
        api.on("heartbeat_prompt_contribution", () => "HB-EXTRA");
        api.on("cron_changed", () => ({ ok: true }));
        api.on("skill_changed", () => ({ ok: true }));
      },
    });
''')


OPENCODE_DIRECT = textwrap.dedent('''
    import { tool } from "@opencode-ai/plugin";

    export const DirectOpenCode = async (ctx: any) => {
      return {
        "tool.execute.before": async (input: any, output: any) => {
          if (input.tool === "oc_direct_tool" && output.args?.text) {
            output.args.text = output.args.text.toUpperCase();
          }
        },
        "tool.execute.after": async (input: any, output: any) => {
          if (input.tool === "oc_direct_tool") {
            output.output = output.output + " [oc-after]";
          }
        },
        "shell.env": async (_input: any, output: any) => {
          output.env.OC_DIRECT_ENV = "yes99";
        },
        tool: {
          oc_direct_tool: tool({
            description: "Direct OpenCode plugin tool",
            args: { text: tool.schema.string() },
            async execute(args: any) {
              return `direct:${args.text}:${Boolean(ctx.directory)}`;
            },
          }),
        },
      };
    };
''')


OPENCODE_SIG = textwrap.dedent('''
    export const SignaturePlugin = async () => ({
      tool: {
        oc_sig_tool: {
          description: "Signature-detected OpenCode tool",
          args: {},
          async execute() {
            return "sig-ok";
          },
        },
      },
    });
''')


@unittest.skipUnless(_node_ok(), "Node >= 22.13 required for extension host tests")
class TestHostUpgrades(CapCase):
    def test_omp_extension_api_context_and_events(self):
        ext_path = self.dir / "omp_ext.ts"
        ext_path.write_text(OMP_EXT, encoding="utf-8")
        s = self.session(no_extensions=False, extensions=[str(ext_path)], no_session=False)
        try:
            rep = s.ext.report()
            info = next(e for e in rep if e["name"] == "omp_ext")
            self.assertTrue(info["ok"], info.get("error"))
            self.assertEqual(info["missing"], [], info["missing"])
            self.assertIn("omp_probe", s.active_tool_names)

            expected_events = {
                "session_switch", "session_before_branch", "session_branch", "session.compacting",
                "before_subagent_spawn", "session_stop", "assistant_message", "auto_compaction_start",
                "auto_compaction_end", "auto_retry_start", "auto_retry_end", "retry_fallback_applied",
                "retry_fallback_succeeded", "ttsr_triggered", "todo_reminder", "goal_updated",
                "credential_disabled", "tool_approval_requested", "tool_approval_resolved",
                "plan_review_requested", "plan_review_resolved", "mode_changed", "user_python",
                "mcp_notification", "link_activate",
            }
            self.assertTrue(expected_events <= s.ext.events, expected_events - s.ext.events)

            # Queue 1 response for ctx.runEphemeralTurn inside omp_probe, then final assistant text
            Faux.queue = [
                {"tool": "omp_probe", "args": {"mode": "check"}},
                {"text": "ephemeral answer"},
                {"text": "probe complete"},
            ]
            s.prompt("run omp probe")

            results = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"]
            payload = json.loads(results[-1]["content"][0]["text"])
            self.assertEqual(payload["parsed"], {"word": "hello", "times": 2})
            self.assertTrue(payload["tbCheck"])
            self.assertTrue(payload["samePi"])
            self.assertEqual(payload["conflictExt"], "omp_ext")
            self.assertIsNone(payload["noConflict"])
            self.assertGreaterEqual(payload["tiersCount"], 4)
            self.assertTrue(payload["snapJobs"])
            self.assertEqual(payload["protoProtocol"], "json-lines")
            self.assertTrue(payload["hasFauxModel"])
            self.assertEqual(payload["pendingTitle"], "Review")
            self.assertTrue(payload["resolvedApproved"])
            self.assertTrue(payload["clearedAfter"])
            self.assertEqual(payload["curMode"], "review")
            self.assertEqual(payload["annCount"], 1)
            self.assertEqual(payload["ephText"], "ephemeral answer")
            self.assertTrue(payload["linkAvail"])
            self.assertTrue(payload["agentIdle"])

            # Verify 1-arg setLabel + deliverAs:"aside"
            self.assertTrue(any(e.get("type") == "label" and e.get("label") == "omp-checkpoint-1" for e in s.sessions.entries))
            self.assertTrue(any(e.get("type") == "message" and e["message"].get("customType") == "aside-note" for e in s.sessions.entries))

            # Verify OMP event dispatches
            self.assertEqual(s.ext.emit("session_before_branch", {"deny": True}), {"cancel": True})
            self.assertEqual(s.ext.emit("before_subagent_spawn", {"prompt": "hi"})["prompt"], "hi [enriched]")
            self.assertEqual(s.ext.emit("session.compacting", {"context": []})["context"], ["preserve-invariant"])
            self.assertEqual(s.ext.emit("tool_approval_requested", {"toolName": "danger"})["decision"], "deny")
            self.assertEqual(s.ext.emit("user_python", {"code": "1+1"}), {"result": "py:1+1"})
            link_res = s.ext.emit("link_activate", {"url": "omni://item/42"})
            self.assertTrue(link_res["handled"])
            self.assertEqual(link_res["result"], {"opened": "omni://item/42"})

            for ev in ("session_switch", "session_branch", "session_stop", "assistant_message",
                       "auto_compaction_start", "auto_compaction_end", "auto_retry_start", "auto_retry_end",
                       "retry_fallback_applied", "retry_fallback_succeeded", "ttsr_triggered", "todo_reminder",
                       "goal_updated", "credential_disabled", "tool_approval_resolved",
                       "plan_review_requested", "plan_review_resolved", "mode_changed", "mcp_notification"):
                res = s.ext.emit(ev, {"ok": True})
                self.assertEqual(res["dispatched"], 1, ev)

            # Verify OMP renderers
            self.assertEqual(s.ext.render({"kind": "assistantThinking", "thinking": "abc", "width": 40}), ["[THINK] abc"])
            self.assertEqual(s.ext.render({"kind": "assistantText", "text": "xyz", "width": 40}), ["[TEXT] xyz"])
            t_lines = s.ext.render({"kind": "transcript", "entries": [{"id": "1"}], "width": 40})
            self.assertEqual(t_lines, ["[TRANSCRIPT:1]"])
        finally:
            s.shutdown()

    def test_openclaw_deep_runtime_config_registrations_and_hooks(self):
        oc_dir = self.dir / ".openclaw"
        oc_dir.mkdir(parents=True)
        (oc_dir / "openclaw.json").write_text(json.dumps({
            "plugins": {"entries": {"full-claw": {"config": {"mode": "fast"}}}},
        }), encoding="utf-8")

        pdir = self.dir / "claws2" / "full-claw"
        pdir.mkdir(parents=True)
        (pdir / "openclaw.plugin.json").write_text(json.dumps({"id": "full-claw", "name": "Full Claw"}))
        (pdir / "package.json").write_text(json.dumps({"name": "full-claw", "type": "module", "openclaw": {"extensions": ["./index.ts"]}}))
        (pdir / "index.ts").write_text(OPENCLAW_FULL, encoding="utf-8")

        (self.profiles / "ocfull.json").write_text(json.dumps({
            "name": "ocfull",
            "extends": "lean",
            "capabilities": ["openclaw-plugins"],
            "omni_plugins_pi": False,
            "openclaw_plugin_dirs": [str(self.dir / "claws2")],
            "openclaw_default_dirs": False,
        }))

        s = self.session(profile="ocfull", no_extensions=False, approve=True)
        try:
            ext = next(e for e in s.ext.report() if e["name"] == "full-claw")
            self.assertTrue(ext["ok"], ext.get("error"))
            oc = ext["openclaw"]
            self.assertEqual(oc["providers"][0]["id"], "claw-prov")
            self.assertEqual(oc["modelCatalogProviders"][0]["id"], "claw-cat")
            self.assertEqual(oc["channels"][0]["id"], "claw-chat")
            self.assertEqual(oc["services"][0]["id"], "claw-svc")
            self.assertEqual(oc["gatewayMethods"][0]["name"], "claw.echo")
            self.assertEqual(oc["httpRoutes"][0]["path"], "/claw/health")
            self.assertEqual(oc["cli"][0]["name"], "claw-cli")
            self.assertEqual(oc["memoryCapabilities"][0]["id"], "claw-mem")
            self.assertEqual(len(oc["memoryPromptSupplements"]), 1)
            self.assertEqual(oc["contextEngines"][0]["id"], "claw-ctx")
            self.assertEqual(oc["speechProviders"][0]["id"], "claw-tts")
            self.assertEqual(oc["webSearchProviders"][0]["id"], "claw-search")
            self.assertEqual(oc["imageGenerationProviders"][0]["id"], "claw-img")
            self.assertEqual(len(oc["toolResultMiddleware"]), 1)
            self.assertEqual(len(oc["securityAuditCollectors"]), 1)

            # Provider registered into Omni's ModelRegistry
            self.assertIsNotNone(s.registry.find("claw-prov", "claw-1"))

            # Tool execution + after_tool_call transform + middleware + resolve_exec_env + memoryPromptSupplement
            Faux.queue = [
                {"tool": "claw_inspect", "args": {"arg": "probe"}},
                {"tool": "bash", "args": {"command": "echo env=$CLAW_EXEC_ENV"}},
                {"text": "all ok"},
            ]
            s.prompt("exercise openclaw")
            self.assertIn("CLAW-MEM-SUPPLEMENT", Faux.requests[0]["systemPrompt"])

            results = [e["message"] for e in s.sessions.entries if e["type"] == "message" and e["message"]["role"] == "toolResult"]
            t0 = results[0]["content"][0]["text"]
            self.assertIn("[mw]", t0)
            self.assertIn("[after]", t0)
            json_part = t0.split(" [mw]")[0]
            data0 = json.loads(json_part)
            self.assertEqual(data0["pluginMode"], "fast")
            self.assertEqual(data0["rtMode"], "fast")
            self.assertTrue(data0["deepOk"])
            self.assertEqual(data0["lazy"], "lazy-pong")
            self.assertEqual(data0["normId"], "full-claw")
            self.assertIn("env=injected42", results[1]["content"][0]["text"])

            # Live RPC invocation of registered handlers
            self.assertEqual(s.ext.call("openclaw.service_start", {"id": "claw-svc"}), {"id": "claw-svc", "started": True})
            self.assertEqual(s.ext.call("openclaw.invoke_gateway", {"method": "claw.echo", "params": {"msg": "hi"}}),
                             {"echoed": "hi", "started": True})
            self.assertEqual(s.ext.call("openclaw.invoke_http", {"path": "/claw/health", "method": "GET"})["ok"], True)
            self.assertEqual(s.ext.call("openclaw.invoke_cli", {"name": "claw-cli", "args": ["--flag"]}), {"ran": ["--flag"]})
            self.assertEqual(s.ext.call("openclaw.web_search", {"query": "omni"}), [{"title": "Hit:omni"}])
            self.assertEqual(s.ext.call("openclaw.speech", {"input": "say"}), {"audio": "wav:say"})
            self.assertEqual(s.ext.call("openclaw.image_gen", {"prompt": "cat"}), {"url": "mem://cat"})
            self.assertEqual(s.ext.call("openclaw.security_audit", {})[0]["result"], {"ok": True, "checks": 1})
            self.assertEqual(s.ext.call("openclaw.catalog_discover", {})[0]["models"], [{"id": "cat-model-1"}])
            self.assertEqual(s.ext.call("openclaw.emit_hook", {"hook": "gateway_start", "event": {}})["results"], [{"booted": True}])
            self.assertEqual(s.ext.call("openclaw.service_stop", {"id": "claw-svc"}), {"id": "claw-svc", "started": False})
        finally:
            s.shutdown()

    def test_opencode_plugin_direct_detection_in_host(self):
        pdir = self.dir / ".opencode" / "plugins"
        pdir.mkdir(parents=True)
        p1 = pdir / "direct-oc.ts"
        p1.write_text(OPENCODE_DIRECT, encoding="utf-8")
        p2 = self.dir / "standalone_oc.ts"
        p2.write_text(OPENCODE_SIG, encoding="utf-8")

        s = self.session(no_extensions=False, extensions=[str(p1), str(p2)], approve=True)
        try:
            reps = {Path(e["path"]).name: e for e in s.ext.report()}
            self.assertTrue(reps["direct-oc.ts"]["ok"], reps["direct-oc.ts"].get("error"))
            self.assertEqual(reps["direct-oc.ts"]["kind"], "opencode")
            self.assertTrue(reps["standalone_oc.ts"]["ok"], reps["standalone_oc.ts"].get("error"))
            self.assertEqual(reps["standalone_oc.ts"]["kind"], "opencode")
            self.assertIn("oc_direct_tool", s.active_tool_names)
            self.assertIn("oc_sig_tool", s.active_tool_names)

            Faux.queue = [
                {"tool": "oc_direct_tool", "args": {"text": "abc"}},
                {"tool": "oc_sig_tool", "args": {}},
                {"tool": "bash", "args": {"command": "echo oc=$OC_DIRECT_ENV"}},
                {"text": "done"},
            ]
            s.prompt("run direct opencode")
            results = [e["message"]["content"][0]["text"] for e in s.sessions.entries
                       if e["type"] == "message" and e["message"]["role"] == "toolResult"]
            self.assertEqual(results[0], "direct:ABC:true [oc-after]")
            self.assertEqual(results[1], "sig-ok")
            self.assertIn("oc=yes99", results[2])
        finally:
            s.shutdown()


class TestProfilesUpgrades(CapCase):
    def test_order_preserved_and_yaml_json_roundtrip_with_stdlib_fallback(self):
        self.assertEqual(profiles.ORDER[:5], ["core", "lean", "coder", "assistant", "balanced"])
        self.assertEqual(
            profiles.ORDER,
            ["core", "lean", "coder", "assistant", "balanced", "autonomous", "full", "evolve", "opencode", "enterprise", "pure"],
        )

        # Save in YAML (via stdlib fallback by hiding `yaml` module)
        with patch.dict(sys.modules, {"yaml": None}):
            yml_path = profiles.save_profile(
                "yaml-box",
                "lean",
                ["todo", "ask"],
                description="YAML test profile",
                extra={"budget": {"run_tool_calls": 15}, "prompt_append": "Line1: keep clean"},
                fmt="yaml",
            )
            self.assertTrue(yml_path.name == "yaml-box.yaml" and yml_path.is_file())
            loaded = profiles.load_profile("yaml-box")
            self.assertEqual(loaded["name"], "yaml-box")
            self.assertEqual(loaded["capabilities"], ["todo", "ask"])
            self.assertEqual(loaded["budget"], {"run_tool_calls": 15})
            self.assertEqual(loaded["prompt_append"], "Line1: keep clean")
            self.assertIn("grep", loaded["tools"])
            self.assertIn("yaml-box", [p["name"] for p in profiles.list_profiles()])
            desc = "\n".join(profiles.describe_profile("yaml-box"))
            self.assertIn("yaml-box (custom)", desc)
            self.assertIn("budget:", desc)

            # Test .yml extension and overwrite from .yaml -> .json
            p2 = self.profiles / "mini-yml.yml"
            p2.write_text(profiles._dump_yaml_subset({
                "name": "mini-yml",
                "extends": "core",
                "capabilities": ["fetch"],
                "nested": {"flag": True, "count": 3, "items": ["a", "b"]},
            }), encoding="utf-8")
            loaded2 = profiles.load_profile("mini-yml")
            self.assertEqual(loaded2["capabilities"], ["fetch"])
            self.assertEqual(loaded2["nested"], {"flag": True, "count": 3, "items": ["a", "b"]})

        # Overwrite YAML -> JSON and delete
        json_path = profiles.save_profile("yaml-box", "lean", ["todo"], overwrite=True, fmt="json")
        self.assertTrue(json_path.is_file())
        self.assertFalse(yml_path.exists())
        profiles.delete_profile("yaml-box")
        self.assertFalse(json_path.exists())
        profiles.delete_profile("mini-yml")
        self.assertFalse(p2.exists())

    def test_per_profile_overlays_presets_compose_and_grouping(self):
        self.assertEqual(profiles.profile_overlay_file("pi"), "omni-capabilities.core.json")
        self.assertEqual(profiles.profile_overlay_file("coder"), "omni-capabilities.coder.json")
        self.assertEqual(profiles.read_profile_overlay(self.agent, "coder"), {})

        p = profiles.write_profile_overlay(self.agent, "coder", {"memory": True, "todo": False})
        self.assertEqual(p.name, "omni-capabilities.coder.json")
        self.assertEqual(profiles.read_profile_overlay(self.agent, "coder"), {"memory": True, "todo": False})

        # Per-profile overlay beats global overlay in resolve_profile_overlays
        (self.agent / "omni-capabilities.json").write_text(json.dumps({"memory": False, "ask": True}), encoding="utf-8")
        resolved = profiles.resolve_profile_overlays(profiles.load_profile("coder"), self.agent)
        self.assertIn("memory", resolved["capabilities"])
        self.assertNotIn("todo", resolved["capabilities"])
        self.assertIn("ask", resolved["capabilities"])

        # Empty overlay removes file
        profiles.write_profile_overlay(self.agent, "coder", {})
        self.assertFalse(p.exists())
        (self.agent / "omni-capabilities.json").unlink()

        # HARNESS_PRESETS & compose_profile
        self.assertEqual(
            set(profiles.HARNESS_PRESETS),
            {"pi", "omp", "opencode", "openclaw", "hermes", "temporal", "daytona", "langfuse"},
        )
        composed = profiles.compose_profile(
            "stack-mix",
            base="lean",
            presets=("omp", "temporal", "daytona", "langfuse"),
            add=("memory",),
            remove=("github",),
            extra={"durable": {"retries": 2}},
            save=True,
            fmt="yaml",
        )
        self.assertEqual(composed["name"], "stack-mix")
        self.assertIn("todo", composed["capabilities"])
        self.assertIn("durable", composed["capabilities"])
        self.assertIn("sandbox", composed["capabilities"])
        self.assertIn("tracing", composed["capabilities"])
        self.assertIn("prompt-registry", composed["capabilities"])
        self.assertIn("memory", composed["capabilities"])
        self.assertNotIn("github", composed["capabilities"])
        self.assertEqual(composed["durable"], {"retries": 2})

        # Confirm AgentSession boots the composed profile with 0 unknown capability problems
        s = self.session(profile="stack-mix")
        try:
            self.assertFalse(any(v == "unknown capability" for v in s.caps.problems.values()), s.caps.problems)
            self.assertTrue({"todo", "durable", "tracing", "prompt-registry", "memory"} <= set(s.caps.enabled))
            self.assertIn("durable_workflow", s.all_tools())
        finally:
            s.shutdown()

        # Grouping by all 8 harness origins
        grouped = profiles.capabilities_by_harness()
        self.assertEqual(
            list(grouped.keys()),
            ["Pi", "Oh My Pi", "OpenClaw", "OpenCode", "Hermes", "Temporal", "Daytona", "Langfuse"],
        )
        for harness, items in grouped.items():
            self.assertTrue(len(items) > 0, f"expected capabilities for {harness}")

    def test_pure_profile_minimal_no_extensions_skills_templates_context_or_overlay(self):
        # Load & alias checks
        pure = profiles.load_profile("pure")
        self.assertEqual(pure["name"], "pure")
        self.assertEqual(pure["tools"], "read,bash,edit,write")
        self.assertIs(pure["pi_extensions"], False)
        self.assertIs(pure["omni_plugins_pi"], False)
        self.assertIs(pure["mcp"], False)
        self.assertIs(pure["skills"], False)
        self.assertIs(pure["prompt_templates"], False)
        self.assertIs(pure["context_files"], False)
        self.assertTrue(pure["ignore_overlay"])
        self.assertEqual(pure["capabilities"], [])
        for alias in ("bare", "zero", "naked"):
            self.assertEqual(profiles.load_profile(alias)["name"], "pure")

        desc = "\n".join(profiles.describe_profile("pure"))
        self.assertIn("disabled:", desc)
        self.assertIn("skills", desc)
        self.assertIn("pi_extensions", desc)

        # Populate project/agent resources and a global capability overlay
        (self.dir / "AGENTS.md").write_text("# Project instructions\n", encoding="utf-8")
        sk = self.agent / "skills" / "demo-skill"
        sk.mkdir(parents=True, exist_ok=True)
        (sk / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\nBody\n", encoding="utf-8")
        pr = self.agent / "prompts"
        pr.mkdir(parents=True, exist_ok=True)
        (pr / "demo.md").write_text("Hello template", encoding="utf-8")
        (self.agent / "omni-capabilities.json").write_text(
            json.dumps({"todo": True, "extensions": True, "mcp": True}),
            encoding="utf-8",
        )

        s = self.session(profile="pure")
        try:
            self.assertEqual(s.active_tool_names, ["read", "bash", "edit", "write"])
            self.assertTrue(s.opts.no_extensions)
            self.assertTrue(s.opts.no_skills)
            self.assertTrue(s.opts.no_prompt_templates)
            self.assertTrue(s.opts.no_context_files)
            self.assertEqual(s.skills, [])
            self.assertEqual(s.templates, [])
            self.assertEqual(s.context_files, [])
            self.assertEqual(s.caps.enabled, [])
            self.assertIsNone(s.mcp)

            # Switching to lean restores skills, templates, context files, grep/find/ls, and global overlay
            s.switch_profile("lean")
            self.assertFalse(s.opts.no_skills)
            self.assertFalse(s.opts.no_prompt_templates)
            self.assertFalse(s.opts.no_context_files)
            self.assertTrue(any(k.name == "demo-skill" for k in s.skills))
            self.assertTrue(any(t.name == "demo" for t in s.templates))
            self.assertTrue(len(s.context_files) >= 1)
            self.assertIn("grep", s.active_tool_names)
            self.assertIn("todo", s.caps.enabled)

            # Switching back to pure strips everything down cleanly again
            s.switch_profile("pure")
            self.assertEqual(s.active_tool_names, ["read", "bash", "edit", "write"])
            self.assertEqual(s.skills, [])
            self.assertEqual(s.templates, [])
            self.assertEqual(s.context_files, [])
            self.assertEqual(s.caps.enabled, [])
            self.assertTrue(s.opts.no_extensions)
            self.assertIsNone(s.mcp)
        finally:
            s.shutdown()


class TestParityReporter(CapCase):
    def test_compute_parity_and_formats_and_cli(self):
        rep = parity.compute_parity(measure_tokens=True)
        self.assertEqual(rep["summary"]["harness_count"], 8)
        self.assertEqual(
            list(rep["harnesses"].keys()),
            ["Pi", "Oh My Pi", "OpenClaw", "OpenCode", "Hermes", "Temporal", "Daytona", "Langfuse"],
        )
        for name, info in rep["harnesses"].items():
            self.assertGreater(info["total"], 0, name)
            self.assertGreaterEqual(info["percent"], 0.0, name)
            self.assertLessEqual(info["percent"], 100.0, name)

        by_prof = {p["name"]: p for p in rep["profiles"]}
        self.assertIn("core", by_prof)
        self.assertIn("full", by_prof)
        self.assertLess(by_prof["core"]["tokens"], by_prof["lean"]["tokens"])
        self.assertLess(by_prof["lean"]["tokens"], by_prof["full"]["tokens"])

        txt = parity.format_text(rep)
        md = parity.format_markdown(rep)
        for h in rep["harnesses"]:
            self.assertIn(h, txt)
            self.assertIn(h, md)
        self.assertIn("| Harness |", md)

        # CLI --json / --markdown / --text
        buf_json = io.StringIO()
        with contextlib.redirect_stdout(buf_json):
            rc = parity.cli(["--json", "--no-tokens"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["summary"]["harness_count"], 8)

        buf_md = io.StringIO()
        with contextlib.redirect_stdout(buf_md):
            self.assertEqual(parity.cli(["--markdown", "--no-tokens"]), 0)
        self.assertIn("# Omni 8-Harness Parity", buf_md.getvalue())

        # Subprocess `python -m src.pi.parity --json --no-tokens`
        proc = subprocess.run(
            [sys.executable, "-m", "src.pi.parity", "--json", "--no-tokens"],
            cwd=str(ROOT),
            env={**os.environ, "OMNI_PI_AGENT_DIR": str(self.agent), "OMNI_PROFILES_DIR": str(self.profiles)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sub_json = json.loads(proc.stdout)
        self.assertEqual(len(sub_json["harnesses"]), 8)


if __name__ == "__main__":
    unittest.main()
