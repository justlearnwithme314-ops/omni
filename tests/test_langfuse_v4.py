"""Langfuse v4 observability, pricing catalog, prompt registry, datasets/evals, and HTML dashboard tests. Offline."""
from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import caps as capmod  # noqa: E402
from src.pi import evals, pricing, prompts_registry, usage  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import tracing  # noqa: E402
from src.pi.commands import Commands  # noqa: E402


class _MockServer:
    """Thread-safe local HTTP server that drains every request body and decompresses gzip payloads."""

    def __init__(self, handler_fn):
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _drain(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n > 0 else b""

            def _record(self, method: str) -> Dict[str, Any]:
                raw = self._drain()
                decoded_raw = gzip.decompress(raw) if self.headers.get("Content-Encoding") == "gzip" else raw
                try:
                    body = json.loads(decoded_raw.decode("utf-8")) if decoded_raw else None
                except ValueError:
                    body = decoded_raw.decode("utf-8", errors="replace")
                rec = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "gzip": self.headers.get("Content-Encoding") == "gzip",
                    "raw_len": len(raw),
                    "body": body,
                }
                with outer._lock:
                    outer.requests.append(rec)
                return rec

            def do_GET(self):
                rec = self._record("GET")
                self._send(handler_fn(rec))

            def do_POST(self):
                rec = self._record("POST")
                self._send(handler_fn(rec))

            def _send(self, res):
                status, headers, payload = res if len(res) == 3 else (res[0], {}, res[1])
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, str(v))
                self.end_headers()
                self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class V4Case(CapCase):
    """Isolated temp dirs + env var restoration for all Langfuse v4 tests."""

    _ENV_KEYS = (
        "OMNI_PI_AGENT_DIR",
        "OMNI_AUTH_DB",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_PROTOCOL",
        "LANGFUSE_OTLP_ENDPOINT",
        "LANGFUSE_OTLP_GZIP",
        "LANGFUSE_USER_ID",
        "LANGFUSE_ENVIRONMENT",
        "LANGFUSE_RELEASE",
        "LANGFUSE_TAGS",
    )

    def setUp(self):
        super().setUp()
        self._saved_env = {k: os.environ.get(k) for k in self._ENV_KEYS}
        for k in self._ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["OMNI_PI_AGENT_DIR"] = str(self.agent)
        os.environ["OMNI_AUTH_DB"] = str(self.agent / "agent_auth.db")
        self._servers: List[_MockServer] = []
        self._sessions: List[Any] = []

    def tearDown(self):
        for s in self._sessions:
            try:
                s.shutdown()
            except Exception:
                pass
        for srv in self._servers:
            try:
                srv.close()
            except Exception:
                pass
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.agent, ignore_errors=True)
        shutil.rmtree(self.profiles, ignore_errors=True)
        super().tearDown()

    def track_server(self, fn) -> _MockServer:
        srv = _MockServer(fn)
        self._servers.append(srv)
        return srv

    def session(self, **kw):
        s = super().session(**kw)
        self._sessions.append(s)
        return s


class TestPricingCatalog(V4Case):
    def test_regex_patterns_across_providers_and_tiers(self):
        u_small = {"input": 1000, "output": 500, "cacheRead": 200, "cacheWrite": 100, "reasoning": 50}
        # Anthropic / Bedrock / Vertex / OpenRouter
        for mid in (
            "claude-sonnet-4-5",
            "anthropic/claude-sonnet-4-5-20250929",
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "claude-sonnet-4-5@20250929",
            "openrouter/anthropic/claude-sonnet-4.5",
        ):
            r = pricing.match_model_price(mid, u_small)
            self.assertEqual(r["matched_model"], "claude-sonnet-4-5", mid)
            self.assertEqual(r["matched_tier"], "Standard")
            self.assertAlmostEqual(r["cost_details"]["input"], 0.003, places=8)
            self.assertAlmostEqual(r["cost_details"]["cache_write"], 0.000375, places=8)

        # Long context >200K tier
        u_large = {"input": 250_000, "output": 1000, "cacheRead": 50_000, "cacheWrite": 1000}
        r_lc = pricing.match_model_price("claude-sonnet-4-5", u_large)
        self.assertEqual(r_lc["matched_tier"], "Large Context (>200K)")
        self.assertAlmostEqual(r_lc["cost_details"]["input"], 1.5, places=6)

        # OpenAI + >272K tier + service_tier=flex
        r_gpt54 = pricing.match_model_price("gpt-5.4", {"input": 300_000, "output": 1000, "reasoning": 500}, provider="openai")
        self.assertEqual(r_gpt54["matched_tier"], "Large Context (>272K)")
        self.assertGreater(r_gpt54["cost_details"]["reasoning"], 0)
        r_flex = pricing.match_model_price("gpt-5.4", {"input": 1000, "output": 1000}, model_parameters={"service_tier": "flex"})
        self.assertEqual(r_flex["matched_tier"], "Flex")

        # Gemini, DeepSeek, Mistral, xAI, Groq, o3
        for mid, expected in (
            ("gemini-2.5-pro", "gemini-2.5-pro"),
            ("gemini-2.5-flash", "gemini-2.5-flash"),
            ("deepseek-reasoner", "deepseek-reasoner"),
            ("mistral-large-latest", "mistral-large"),
            ("grok-4", "grok-4"),
            ("groq/llama-3.3-70b-versatile", "llama-3.3-70b"),
            ("openai/o3-mini", "o3-mini"),
        ):
            r = pricing.match_model_price(mid, u_small)
            self.assertEqual(r["matched_model"], expected, mid)
            self.assertGreater(r["cost_details"]["total"], 0)

        # Unknown test model
        unk = pricing.match_model_price("faux-1", u_small, provider="faux")
        self.assertIsNone(unk["matched_model"])
        self.assertEqual(unk["cost_details"]["total"], 0.0)

    def test_agent_dir_pricing_overrides(self):
        (self.agent / "pricing.json").write_text(json.dumps({
            "custom-pro": {
                "match_pattern": r"(?i)^custom-pro(?:-v\d+)?$",
                "per_million": True,
                "pricing_tiers": [
                    {"name": "Base", "is_default": True, "priority": 0, "conditions": [],
                     "prices": {"input": 2.0, "output": 8.0, "cache_read": 0.2, "cache_write": 2.5, "reasoning": 8.0}},
                    {"name": "Long (>200K)", "is_default": False, "priority": 1,
                     "conditions": [{"usageDetailPattern": "(input|prompt|cached)", "operator": "gt", "value": 200_000}],
                     "prices": {"input": 4.0, "output": 16.0, "cache_read": 0.4, "cache_write": 5.0, "reasoning": 16.0}},
                ],
            }
        }), encoding="utf-8")
        r1 = pricing.match_model_price("custom-pro-v2", {"input": 1000, "output": 500, "reasoning": 100}, agent_dir=self.agent)
        self.assertEqual((r1["matched_model"], r1["matched_tier"]), ("custom-pro", "Base"))
        self.assertAlmostEqual(r1["cost_details"]["total"], 0.0068, places=8)
        r2 = pricing.match_model_price("custom-pro-v2", {"input": 250_000, "output": 500}, agent_dir=self.agent)
        self.assertEqual(r2["matched_tier"], "Long (>200K)")
        self.assertAlmostEqual(r2["cost_details"]["input"], 1.0, places=6)


class TestPromptsRegistry(V4Case):
    def test_versioning_labels_protected_moves_compilation_and_diff(self):
        self.assertEqual(prompts_registry.CAPABILITIES[0].id, "prompt-registry")
        reg = prompts_registry.PromptRegistry(self.agent)
        reg.create("tone", "Always reply concisely in {{lang}}.", labels=["production"], commit_message="initial tone")
        v1 = reg.create(
            "assistant-core",
            [
                {"role": "system", "content": "Role: {{role}}. {{>tone:production}}"},
                {"type": "placeholder", "name": "history"},
                {"role": "user", "content": "{{question}}"},
            ],
            prompt_type="chat",
            config={"model": "claude-sonnet-4-5", "temperature": 0.2},
            labels=["production"],
            tags=["core", "v4"],
            commit_message="v1 chat",
            protected_labels=["production"],
        )
        self.assertEqual(v1["version"], 1)
        self.assertEqual(sorted(v1["labels"]), ["latest", "production"])

        v2 = reg.create(
            "assistant-core",
            [
                {"role": "system", "content": "Senior Role: {{role}}. {{>tone:production}}"},
                {"type": "placeholder", "name": "history"},
                {"role": "user", "content": "{{question}}"},
            ],
            prompt_type="chat",
            config={"model": "claude-sonnet-4-5", "temperature": 0.0},
            commit_message="v2 strict temp",
        )
        self.assertEqual(v2["version"], 2)
        # `latest` auto-moves to v2 and cannot be moved manually
        self.assertEqual(reg.get("assistant-core", label="latest")["version"], 2)
        with self.assertRaisesRegex(ValueError, "automatically"):
            reg.set_label("assistant-core", 1, "latest")
        # Protected `production` cannot move without force=True
        with self.assertRaisesRegex(ValueError, "protected"):
            reg.set_label("assistant-core", 2, "production")
        moved = reg.set_label("assistant-core", 2, "production", force=True)
        self.assertEqual(moved["previous_version"], 1)
        self.assertEqual(reg.get("assistant-core", label="production")["version"], 2)
        self.assertNotIn("production", reg.get("assistant-core", version=1)["labels"])

        compiled = reg.compile(
            "assistant-core",
            label="production",
            variables={"role": "reviewer", "lang": "English", "question": "Check line 5"},
            placeholders={"history": [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello {{role}}"}]},
        )
        self.assertEqual(compiled["compiled"][0]["content"], "Senior Role: reviewer. Always reply concisely in English.")
        self.assertEqual(compiled["compiled"][2]["content"], "Hello reviewer")
        self.assertEqual(compiled["compiled"][3]["content"], "Check line 5")

        diff_txt = reg.diff("assistant-core", 1, 2)
        self.assertIn("-[system] Role: {{role}}", diff_txt)
        self.assertIn("+[system] Senior Role: {{role}}", diff_txt)
        self.assertIn('+  "temperature": 0.0', diff_txt)

        # Cycle detection
        reg.create("cyc_a", "{{>cyc_b}}")
        reg.create("cyc_b", "{{>cyc_a}}")
        with self.assertRaisesRegex(ValueError, "cyclic"):
            reg.compile("cyc_a")

    def test_remote_sync_slash_command_and_tool(self):
        store: Dict[str, Dict[str, Any]] = {}

        def handle(req):
            if req["method"] == "POST" and req["path"] == "/api/public/v2/prompts":
                b = req["body"]
                store[b["name"]] = {**b, "version": 1}
                return 200, store[b["name"]]
            if req["method"] == "GET" and req["path"].startswith("/api/public/v2/prompts/"):
                name = req["path"].rsplit("/", 1)[-1].split("?")[0]
                if name in store:
                    return 200, store[name]
                return 404, {"error": "not found"}
            if req["method"] == "GET" and req["path"].startswith("/api/public/v2/prompts"):
                return 200, {"data": list(store.values())}
            return 404, {}

        srv = self.track_server(handle)
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-1", LANGFUSE_SECRET_KEY="sk-1", LANGFUSE_HOST=srv.url)

        was_registered = "prompt-registry" in capmod.load_builtin()
        if not was_registered:
            capmod.register(prompts_registry.CAPABILITIES[0])
        try:
            s = self.session(capabilities=["prompt-registry"])
            port = Port()
            cmds = Commands(s, port)
            self.assertTrue(cmds.run("prompt", 'create greeting "Hello {{user}}" --label staging --message "init"'))
            self.assertIn("Created greeting v1", port.notes[-1][1])
            self.assertTrue(cmds.run("prompt", 'compile greeting --label staging --vars \'{"user": "Ada"}\''))
            self.assertEqual(port.notes[-1][1], "Hello Ada")

            # Tool invocation + push/pull sync
            r = self.call(s, "prompt_manage", {"action": "sync", "direction": "push", "name": "greeting"})
            self.assertIn("Synced (push): 1", self.text(r))
            self.assertIn("greeting", store)
            store["remote-only"] = {"name": "remote-only", "type": "text", "prompt": "Remote {{x}}", "labels": ["production"], "tags": ["sync"], "config": {}}
            r_pull = self.call(s, "prompt_manage", {"action": "sync", "direction": "pull", "name": "remote-only"})
            self.assertIn("Synced (pull): 1", self.text(r_pull))
            self.assertEqual(prompts_registry.compile_prompt(self.agent, "remote-only", variables={"x": "42"})["compiled"], "Remote 42")
        finally:
            if not was_registered:
                capmod.unregister("prompt-registry")


class TestTracingLangfuseV4(V4Case):
    def test_otlp_gzip_export_and_flush(self):
        srv = self.track_server(lambda req: (200, {"partialSuccess": {}}))
        (self.profiles / "otlp.json").write_text(json.dumps({
            "name": "otlp",
            "extends": "lean",
            "capabilities": ["tracing"],
            "tracing": {
                "protocol": "otlp",
                "gzip": True,
                "userId": "user-42",
                "environment": "staging",
                "release": "sha-abc123",
                "tags": ["smoke"],
                "promptName": "agent-sys",
                "promptVersion": 3,
            },
        }), encoding="utf-8")
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-v4", LANGFUSE_SECRET_KEY="sk-v4", LANGFUSE_HOST=srv.url)

        s = self.session(profile="otlp", no_session=False)
        Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "done reading"}]
        s.prompt("read a.txt")
        tr_obj = tracing.tracer_of(s)
        self.assertTrue(tr_obj.flush(timeout=5.0))

        self.assertEqual(len(srv.requests), 1)
        req = srv.requests[0]
        self.assertEqual(req["path"], "/api/public/otel/v1/traces")
        self.assertTrue(req["gzip"])
        self.assertEqual(req["headers"].get("x-langfuse-ingestion-version"), "4")
        self.assertEqual(base64.b64decode(req["headers"]["authorization"].split()[1]).decode(), "pk-v4:sk-v4")

        spans = req["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 4)  # 1 root AGENT + gen1 + tool:read + gen2
        root = spans[0]
        root_attrs = {a["key"]: a["value"] for a in root["attributes"]}
        self.assertEqual(root_attrs["langfuse.internal.is_app_root"]["stringValue"], "true")
        self.assertEqual(root_attrs["user.id"]["stringValue"], "user-42")
        self.assertEqual(root_attrs["langfuse.environment"]["stringValue"], "staging")
        self.assertEqual(root_attrs["langfuse.release"]["stringValue"], "sha-abc123")
        self.assertIn("smoke", json.loads(root_attrs["langfuse.trace.tags"]["stringValue"]))

        gen = spans[1]
        self.assertEqual(gen["parentSpanId"], root["spanId"])
        gen_attrs = {a["key"]: a["value"] for a in gen["attributes"]}
        self.assertEqual(gen_attrs["langfuse.observation.type"]["stringValue"], "generation")
        self.assertIn("langfuse.observation.completion_start_time", gen_attrs)
        self.assertEqual(gen_attrs["langfuse.observation.prompt.name"]["stringValue"], "agent-sys")
        self.assertEqual(gen_attrs["langfuse.observation.prompt.version"]["intValue"], "3")
        self.assertIn("thinkingLevel", json.loads(gen_attrs["langfuse.observation.model.parameters"]["stringValue"]))
        self.assertIsInstance(json.loads(gen_attrs["langfuse.observation.input"]["stringValue"]), list)

    def test_auto_upgrade_from_410_sunset_and_429_retry_and_payload_split(self):
        attempts = {"ingestion": 0, "otlp": 0}

        def handle(req):
            if req["path"] == "/api/public/ingestion":
                attempts["ingestion"] += 1
                return 410, {"error": "legacy ingestion sunset"}
            if req["path"] == "/api/public/otel/v1/traces":
                attempts["otlp"] += 1
                if attempts["otlp"] == 1:
                    return 429, {"Retry-After": "0.02"}, {"error": "rate limit"}
                return 200, {"partialSuccess": {}}
            if req["path"] == "/api/public/scores":
                return 202, {"message": "Accepted"}
            return 404, {}

        srv = self.track_server(handle)
        (self.profiles / "auto_split.json").write_text(json.dumps({
            "name": "auto_split",
            "extends": "lean",
            "capabilities": ["tracing"],
            "tracing": {"protocol": "auto", "max_payload_bytes": 1200, "retry_base_delay": 0.01},
        }), encoding="utf-8")
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-u", LANGFUSE_SECRET_KEY="sk-u", LANGFUSE_HOST=srv.url)

        s = self.session(profile="auto_split")
        Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "ok " * 30}]
        s.prompt("hello")
        tr = tracing.tracer_of(s)
        self.assertTrue(tr.flush(timeout=5.0))
        self.assertEqual(attempts["ingestion"], 1)
        # Split into multiple OTLP chunks + 1 retry on the 429
        self.assertGreaterEqual(attempts["otlp"], 3)

        # Subsequent export skips /api/public/ingestion completely and scores go to /api/public/scores
        Faux.queue = [{"text": "second"}]
        s.prompt("next")
        tr.score_rich(name="quality", value=0.95, data_type="NUMERIC", comment="great")
        self.assertTrue(tr.flush(timeout=5.0))
        self.assertEqual(attempts["ingestion"], 1)
        self.assertTrue(any(r["path"] == "/api/public/scores" for r in srv.requests))

    def test_nested_child_span_subagent_and_multimodal_media(self):
        srv = self.track_server(lambda req: (200, {"partialSuccess": {}}))
        os.environ.update(
            LANGFUSE_PUBLIC_KEY="pk-m",
            LANGFUSE_SECRET_KEY="sk-m",
            LANGFUSE_OTLP_ENDPOINT=f"{srv.url}/api/public/otel/v1/traces",
        )
        s = self.session(capabilities=["tracing"], no_session=False)
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
        b64_png = base64.b64encode(png_bytes).decode()
        expected_sha = hashlib.sha256(png_bytes).hexdigest()

        Faux.queue = [{"text": "saw image"}]
        s.prompt("look at this", images=[{"type": "image", "data": b64_png, "mimeType": "image/png"}])
        tr1 = tracing.tracer_of(s).last
        expected_ref = f"@@@langfuseMedia:type=image/png|id={expected_sha}|source=local@@@"
        self.assertIn(expected_ref, json.dumps(tr1["input"]))
        self.assertTrue((self.agent / "traces" / "media" / f"{expected_sha}.png").is_file())

        # Nested child_span + attach_child_session
        parent_tr = tracing.tracer_of(s)
        parent_tr.on_event({"type": "agent_start"})
        with tracing.child_span(s, "subagent:research", obs_type="AGENT", metadata={"role": "scout"}) as agent_sp:
            self.assertEqual(tracing.get_active_span_id(s), agent_sp["id"])
            with tracing.child_span(s, "eval:guard", obs_type="GUARDRAIL") as guard_sp:
                self.assertEqual(guard_sp["parentObservationId"], agent_sp["id"])
            sub = self.session(capabilities=[], no_session=True)
            unsub = tracing.attach_child_session(s, sub)
            try:
                Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "sub ok"}]
                sub.prompt("check a.txt")
            finally:
                unsub()
        parent_tr.finish("completed")
        self.assertTrue(parent_tr.flush(timeout=5.0))

        nested_tr = parent_tr.last
        obs_by_name = {o["name"]: o for o in nested_tr["observations"]}
        self.assertEqual(obs_by_name["subagent:research"]["obsType"], "AGENT")
        self.assertEqual(obs_by_name["eval:guard"]["parentObservationId"], obs_by_name["subagent:research"]["id"])
        self.assertEqual(obs_by_name["tool:read"]["parentObservationId"], obs_by_name["subagent:research"]["id"])
        self.assertEqual(obs_by_name["faux/faux-1"]["parentObservationId"], obs_by_name["subagent:research"]["id"])

    def test_rich_scores_and_score_configs(self):
        srv = self.track_server(lambda req: (202, {"message": "Accepted"}))
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-s", LANGFUSE_SECRET_KEY="sk-s", LANGFUSE_HOST=srv.url, LANGFUSE_PROTOCOL="otlp")
        s = self.session(capabilities=["tracing"], no_session=False)
        Faux.queue = [{"text": "hello"}]
        s.prompt("hi")
        tr = tracing.tracer_of(s)
        tid = tr.last["id"]
        oid = tr.last["observations"][0]["id"]

        num_cfg = tracing.create_score_config(self.agent, "accuracy", "NUMERIC", min_value=0.0, max_value=1.0)
        cat_cfg = tracing.create_score_config(
            self.agent,
            "tone",
            "CATEGORICAL",
            categories=[{"label": "concise", "value": 1}, {"label": "verbose", "value": 0}],
        )
        with self.assertRaisesRegex(ValueError, "above maxValue"):
            tr.score_rich(name="accuracy", value=1.5, data_type="NUMERIC", config_id=num_cfg["id"])
        with self.assertRaisesRegex(ValueError, "not in allowed categories"):
            tr.score_rich(name="tone", value="rude", data_type="CATEGORICAL", config_id=cat_cfg["id"])

        sc_num = tr.score_rich(name="accuracy", value=0.9, data_type="NUMERIC", config_id=num_cfg["id"], trace_id=tid, observation_id=oid)
        sc_cat = tr.score_rich(name="tone", value="concise", data_type="CATEGORICAL", config_id=cat_cfg["id"], trace_id=tid)
        sc_bool = tr.score_rich(name="helpful", value=True, data_type="BOOLEAN", session_id=s.sessions.session_id)
        sc_corr = tr.score_rich(name="fix", value="Use UTC timestamps", data_type="CORRECTION", trace_id=tid)
        sc_txt = tr.score_rich(name="notes", value="Solid reasoning", data_type="TEXT", dataset_run_id="run-1")
        self.assertEqual((sc_num["value"], sc_cat["value"], sc_cat["stringValue"]), (0.9, 1, "concise"))
        self.assertEqual((sc_bool["value"], sc_bool["stringValue"]), (1, "True"))
        self.assertEqual((sc_corr["dataType"], sc_txt["datasetRunId"]), ("CORRECTION", "run-1"))
        self.assertTrue(tr.flush(timeout=5.0))
        score_posts = [r for r in srv.requests if r["path"] == "/api/public/scores"]
        self.assertTrue(score_posts)
        posted_names = {item["name"] for r in score_posts for item in r["body"]}
        self.assertTrue({"accuracy", "tone", "helpful", "fix", "notes"} <= posted_names)


class TestEvalsV4(V4Case):
    def test_managed_datasets_trace_promotion_llm_judge_parallel_and_compare(self):
        # 1. Trace a real run, then promote trace into managed dataset
        s = self.session(capabilities=["tracing"], no_session=False)
        Faux.queue = [{"text": "42"}]
        s.prompt("What is 6 * 7?")
        tr = tracing.tracer_of(s).last

        ds = evals.create_dataset(self.agent, "math-suite", description="Core arithmetic")
        self.assertEqual(ds["name"], "math-suite")
        promoted = evals.add_trace_to_dataset(self.agent, "math-suite", tr["id"], expected_output="42")
        self.assertEqual(promoted["source_trace_id"], tr["id"])
        evals.add_dataset_item(self.agent, "math-suite", input="Capital of France?", expected_output="Paris", item_id="geo-1")
        listed = evals.list_datasets(self.agent)
        self.assertEqual((listed[0]["name"], listed[0]["item_count"]), ("math-suite", 2))

        # 2. Custom code evaluator + LLM judge + parallel run + trace linking
        def len_ok(_case, answer, _ctx):
            return len(answer.strip()) > 0, "empty answer"

        # Baseline run A: case 1 passes, case 2 fails (sequential so Faux.queue pairs agent+judge deterministically)
        Faux.queue = [
            {"text": "42"},
            {"text": '{"score": 0.9, "passed": true, "reasoning": "exact match"}'},
            {"text": "Lyon"},
            {"text": '{"score": 0.1, "passed": false, "reasoning": "wrong city"}'},
        ]
        run_a = evals.run(
            self.agent,
            "math-suite",
            profiles=["core"],
            models=["faux/faux-1"],
            cwd=str(self.dir),
            parallel=1,
            evaluators=[len_ok],
            rubric="Check factual correctness",
            judge_model="faux/faux-1",
            trace=True,
        )
        va = run_a["variants"][0]
        self.assertEqual((va["total"], va["passed"]), (2, 1))
        self.assertIn("p50_seconds", va)
        self.assertIn("p95_seconds", va)
        self.assertTrue(all(r["trace_id"] for r in va["results"]))

        # Candidate run B: both pass -> improvement on geo-1!
        Faux.queue = [
            {"text": "42"},
            {"text": '{"score": 1.0, "passed": true, "reasoning": "exact"}'},
            {"text": "Paris"},
            {"text": '{"score": 0.95, "passed": true, "reasoning": "correct"}'},
        ]
        run_b = evals.run(
            self.agent,
            "math-suite",
            profiles=["core"],
            models=["faux/faux-1"],
            cwd=str(self.dir),
            parallel=1,
            evaluators=[len_ok],
            rubric="Check factual correctness",
            judge_model="faux/faux-1",
            trace=True,
        )
        cmp = evals.compare_runs(run_a["file"], run_b["file"])
        c0 = cmp["comparisons"][0]
        self.assertAlmostEqual(c0["pass_rate_delta"], 0.5, places=4)
        self.assertEqual([x["id"] for x in c0["improvements"]], ["geo-1"])
        self.assertEqual(c0["regressions"], [])

        # Verify parallel=3 execution preserves case order & aggregates metrics cleanly
        par_ds = self.dir / "par.jsonl"
        par_ds.write_text(
            "\n".join(json.dumps({"id": f"p-{i}", "prompt": f"echo p-{i}", "expect": "faux:"}) for i in range(4)),
            encoding="utf-8",
        )
        Faux.queue = []  # empty queue echoes `faux: <prompt>` thread-safely
        par_run = evals.run(self.agent, str(par_ds), profiles=["core"], models=["faux/faux-1"], cwd=str(self.dir), parallel=3)
        self.assertEqual(par_run["parallel"], 3)
        self.assertEqual([r["id"] for r in par_run["variants"][0]["results"]], ["p-0", "p-1", "p-2", "p-3"])
        self.assertEqual(par_run["variants"][0]["passed"], 4)

        # Deterministic sampling
        self.assertEqual(
            [evals.should_sample(f"c-{i}", 0.5, seed=99) for i in range(10)],
            [evals.should_sample(f"c-{i}", 0.5, seed=99) for i in range(10)],
        )

        # CLI compare & dataset subcommands
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(evals.cli(["compare", run_a["file"], run_b["file"]], self.agent), 0)
            self.assertEqual(evals.cli(["dataset", "list"], self.agent), 0)
        txt = out.getvalue()
        self.assertIn("pass_rate 50.0% -> 100.0% (+50.0%)", txt)
        self.assertIn("math-suite  (2 items)", txt)


class TestUsageWaterfallDashboard(V4Case):
    def test_interactive_html_dashboard_waterfall_prompts_and_evals(self):
        # Populate prompt registry, trace with nested child_span + score + XSS payload, and 2 eval runs
        prompts_registry.create_prompt(self.agent, "sys-prompt", "Answer {{topic}}", labels=["production"], commit_message="v1")
        s = self.session(capabilities=["tracing"], no_session=False)
        tr_obj = tracing.tracer_of(s)
        Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "safe </script><script>alert(1)</script>"}]
        s.prompt("check a.txt")
        tr_obj.score_rich(name="accuracy", value=1.0, data_type="NUMERIC", comment="good")

        # Create a second trace with nested child_span
        tr_obj.on_event({"type": "agent_start"})
        with tracing.child_span(s, "subagent:auditor", obs_type="AGENT") as sp:
            tr_obj.on_event({"type": "message_start", "message": {"role": "assistant"}})
            tr_obj.on_event({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "hi"}})
            tr_obj.on_event({"type": "message_end", "message": {
                "role": "assistant", "provider": "anthropic", "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "audit ok"}],
                "usage": {"input": 1200, "output": 200, "cacheRead": 100, "cacheWrite": 50, "totalTokens": 1550},
                "stopReason": "stop",
            }})
            self.assertEqual(tr_obj.current["observations"][-1]["parentObservationId"], sp["id"])
        tr_obj.finish("completed")

        # Create 2 eval runs for comparison panel
        ds = self.dir / "mini.jsonl"
        ds.write_text(json.dumps({"id": "c1", "prompt": "hi", "expect": "hi"}) + "\n", encoding="utf-8")
        Faux.queue = [{"text": "nope"}, {"text": "hi"}]
        evals.run(self.agent, str(ds), profiles=["core"], models=["faux/faux-1"], cwd=str(self.dir))
        evals.run(self.agent, str(ds), profiles=["core"], models=["faux/faux-1"], cwd=str(self.dir))

        page = usage.render_html(self.agent, days=7)
        self.assertIn("<h1>Omni usage — last 7 day(s)</h1>", page)
        self.assertNotIn("https://", page)  # zero external CDN links
        self.assertIn("Traces &amp; Waterfall", page)
        self.assertIn("Prompt Registry", page)
        self.assertIn("Evals &amp; Compare", page)
        self.assertIn("sys-prompt", page)
        self.assertIn("subagent:auditor", page)
        self.assertIn("claude-sonnet-4-5", page)
        # </script> inside trace content must be escaped in embedded JSON
        self.assertNotIn("</script><script>alert(1)</script>", page)
        self.assertIn("<\\/script>", page)


if __name__ == "__main__":
    unittest.main()
