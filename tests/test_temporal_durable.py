"""Comprehensive offline test suite for Temporal durable execution and scheduling features."""
import contextlib
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import caps as capmod  # noqa: E402
from src.pi import temporal_backend  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import durable, scheduler  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.durable_engine import (  # noqa: E402
    EVENT_TYPES,
    ActivityCancelledError,
    ActivityContext,
    ActivityTimeoutConfig,
    ActivityTimeoutError,
    CancellationScope,
    LocalDurableEngine,
    RetryPolicy,
    UpdateRejectedError,
    WorkflowNotFoundError,
    WorkflowStateError,
    shielded,
)
from src.pi.tools.base import ToolDef, ToolError, text_result  # noqa: E402


class TestDurableEngineCore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.agent = Path(self._tmp.name)
        self.engine = LocalDurableEngine(self.agent)

    def test_wal_mode_and_all_20_typed_events(self):
        wf = self.engine.start_workflow("wf-events", {"step": 0})
        self.assertEqual(wf["status"], "RUNNING")

        with sqlite3.connect(self.engine.db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

        # Exercise all 20 canonical event types
        ctx = self.engine.schedule_activity("wf-events", "fetch", activity_id="a1")
        ctx = self.engine.start_activity("wf-events", "a1")
        ctx.record_heartbeat({"pct": 50})
        self.engine.complete_activity("wf-events", "a1", {"ok": True})

        self.engine.schedule_activity("wf-events", "flaky", activity_id="a2")
        self.engine.start_activity("wf-events", "a2")
        self.engine.fail_activity("wf-events", "a2", RuntimeError("boom"))

        self.engine.schedule_activity("wf-events", "slow", activity_id="a3")
        self.engine.start_activity("wf-events", "a3")
        self.engine.timeout_activity("wf-events", "a3", "START_TO_CLOSE", elapsed=2.0, limit=1.0)

        t1 = self.engine.start_timer("wf-events", "t1", 0.0, now=100.0)
        self.assertEqual(t1["status"], "PENDING")
        self.engine.poll_due_timers(now=100.0, workflow_id="wf-events")

        self.engine.start_timer("wf-events", "t2", 60.0, now=100.0)
        self.engine.cancel_timer("wf-events", "t2", reason="done")

        self.engine.send_signal("wf-events", "ping", {"n": 1})

        self.engine.register_update("inc", lambda p: None, lambda s, p: s.update({"step": s.get("step", 0) + p}) or s["step"])
        self.assertEqual(self.engine.update_workflow("wf-events", "inc", 2, update_id="u1"), 2)

        def failing_handler(_s, _p):
            raise RuntimeError("post-accept fail")

        self.engine.register_update("fail_after", lambda _p: None, failing_handler)
        with self.assertRaises(RuntimeError):
            self.engine.update_workflow("wf-events", "fail_after", {})

        self.engine.start_child_workflow("wf-events", "wf-child", "ABANDON")
        self.engine.complete_child_workflow("wf-child", result="child-ok")

        self.engine.patched("wf-events", "v2-branch")
        self.engine.continue_as_new("wf-events", {"step": 2}, reason="rollover")
        self.engine.complete_workflow("wf-events", result="final")

        self.engine.start_workflow("wf-cancel")
        self.engine.cancel_workflow("wf-cancel", reason="user-stop")

        all_events = self.engine.get_history("wf-events", all_runs=True) + self.engine.get_history("wf-cancel")
        seen_types = {ev.event_type for ev in all_events}
        self.assertTrue(set(EVENT_TYPES) <= seen_types, f"Missing: {set(EVENT_TYPES) - seen_types}")

        # Per-run event IDs are strictly monotonic starting at 1
        run1_events = self.engine.get_history("wf-events", run_id=wf["run_id"])
        self.assertEqual([e.event_id for e in run1_events], list(range(1, len(run1_events) + 1)))

        # Reopening engine preserves durable history
        reopened = LocalDurableEngine(self.agent)
        self.assertEqual(len(reopened.get_history("wf-events", all_runs=True)), len(self.engine.get_history("wf-events", all_runs=True)))

    def test_retry_policy_backoff_cap_jitter_non_retryable_expiration_and_idempotency(self):
        p = RetryPolicy(
            initial_interval=1.0,
            backoff_coefficient=2.0,
            maximum_interval=3.5,
            maximum_attempts=5,
            non_retryable_errors=("FatalAuthError", "invalid token"),
            jitter=0.0,
            allow_idempotent_writes={"put_record"},
        )
        self.assertEqual([p.next_delay(i) for i in range(1, 5)], [1.0, 2.0, 3.5, 3.5])
        self.assertTrue(p.is_tool_retryable("read", read_only=True))
        self.assertTrue(p.is_tool_retryable("put_record", read_only=False))
        self.assertFalse(p.is_tool_retryable("delete_record", read_only=False))

        class FatalAuthError(Exception):
            pass

        self.assertFalse(p.should_retry(1, FatalAuthError("expired")))
        self.assertFalse(p.should_retry(1, RuntimeError("got INVALID TOKEN from api")))
        self.assertTrue(p.should_retry(1, TimeoutError("timed out")))

        # Jitter stays bounded within [1 - jitter, 1 + jitter] and never exceeds maximum_interval
        pj = RetryPolicy(initial_interval=2.0, backoff_coefficient=2.0, maximum_interval=3.0, jitter=0.5)
        rng = random.Random(42)
        samples = [pj.next_delay(1, rng=rng) for _ in range(30)]
        self.assertGreater(len(set(samples)), 1)
        self.assertTrue(all(1.0 <= d <= 3.0 for d in samples))

        # Execution with expiration_seconds cuts off retries cleanly
        clock = {"t": 0.0}
        sleeps = []

        def fake_sleep(d):
            sleeps.append(d)
            clock["t"] += d

        attempts = {"n": 0}

        def always_fail():
            attempts["n"] += 1
            raise RuntimeError("transient error")

        p_exp = RetryPolicy(initial_interval=0.5, backoff_coefficient=2.0, maximum_attempts=10, expiration_seconds=1.2)
        with self.assertRaises(RuntimeError):
            p_exp.execute(always_fail, sleep_fn=fake_sleep, now_fn=lambda: clock["t"])
        self.assertLessEqual(sum(sleeps), 1.2 + 1e-9)
        self.assertEqual(attempts["n"], 3)  # t=0 -> sleep 0.5 (t=0.5) -> sleep 0.7 (t=1.2) -> stop

    def test_activity_heartbeats_and_all_four_timeout_types(self):
        self.engine.start_workflow("wf-act")
        # 1. Schedule-to-start timeout
        t_cfg = ActivityTimeoutConfig(schedule_to_start=1.0)
        self.engine.schedule_activity("wf-act", "work", activity_id="sts", timeouts=t_cfg, now=100.0)
        with self.assertRaises(ActivityTimeoutError) as ctx_err:
            self.engine.start_activity("wf-act", "sts", timeouts=t_cfg, now=102.0)
        self.assertEqual(ctx_err.exception.timeout_type, "SCHEDULE_TO_START")

        # 2. Heartbeat checkpoint & timeout
        hb_cfg = ActivityTimeoutConfig(heartbeat_timeout=2.0, start_to_close=10.0, schedule_to_close=15.0)
        act = ActivityContext(
            workflow_id="wf-act",
            run_id="r1",
            activity_id="hb1",
            activity_type="sync",
            scheduled_at=100.0,
            started_at=100.0,
            timeouts=hb_cfg,
            engine=self.engine,
        )
        self.engine.schedule_activity("wf-act", "sync", activity_id="hb1", now=100.0)
        self.engine.start_activity("wf-act", "hb1", now=100.0)
        act.record_heartbeat({"page": 1}, now=101.5)
        self.assertEqual(act.last_heartbeat_at, 101.5)
        self.assertEqual(act.details, {"page": 1})
        self.assertIsNone(act.check_timeouts(now=103.0))  # 1.5s since heartbeat <= 2.0s
        with self.assertRaises(ActivityTimeoutError) as hb_err:
            act.check_timeouts(now=104.0)  # 2.5s since heartbeat > 2.0s
        self.assertEqual(hb_err.exception.timeout_type, "HEARTBEAT")

        # 3. Start-to-close timeout via execute_activity
        clock = {"t": 200.0}
        stc_cfg = ActivityTimeoutConfig(start_to_close=1.0)

        def slow_fn(c):
            clock["t"] += 2.0
            c.check_timeouts(clock["t"])

        with self.assertRaises(ActivityTimeoutError) as stc_err:
            self.engine.execute_activity("wf-act", "slow", slow_fn, timeouts=stc_cfg, now_fn=lambda: clock["t"])
        self.assertEqual(stc_err.exception.timeout_type, "START_TO_CLOSE")

        # 4. Schedule-to-close timeout
        s2c_cfg = ActivityTimeoutConfig(schedule_to_close=2.0)
        clock["t"] = 300.0

        def slow_s2c(c):
            clock["t"] += 3.0
            return "ok"

        with self.assertRaises(ActivityTimeoutError) as s2c_err:
            self.engine.execute_activity("wf-act", "slow2", slow_s2c, timeouts=s2c_cfg, now_fn=lambda: clock["t"])
        self.assertEqual(s2c_err.exception.timeout_type, "SCHEDULE_TO_CLOSE")

        events = self.engine.get_history("wf-act")
        self.assertTrue(any(e.event_type == "ActivityHeartbeat" and e.attributes["details"] == {"page": 1} for e in events))
        self.assertGreaterEqual(sum(1 for e in events if e.event_type == "ActivityTaskTimedOut"), 3)

    def test_signals_signal_with_start_queries_and_validated_updates(self):
        # signal_with_start starts when absent, and reuses when present
        r1 = self.engine.signal_with_start("wf-sig", lambda wid: {"owner": wid, "items": []}, "add", {"v": "a"})
        self.assertTrue(r1["started"])
        r2 = self.engine.signal_with_start("wf-sig", lambda wid: {"owner": "other"}, "add", {"v": "b"})
        self.assertFalse(r2["started"])
        self.assertEqual(r1["run_id"], r2["run_id"])
        self.engine.send_signal("wf-sig", "other", 99)

        adds = self.engine.consume_signals("wf-sig", name="add")
        self.assertEqual([s["payload"] for s in adds], [{"v": "a"}, {"v": "b"}])
        self.assertEqual(self.engine.consume_signals("wf-sig", name="add"), [])
        others = self.engine.consume_signals("wf-sig")
        self.assertEqual([s["signal_name"] for s in others], ["other"])

        # Queries do NOT mutate history
        self.engine.register_query("snapshot", lambda state, args=None: {"owner": state["owner"], "arg": args})
        hist_before = len(self.engine.get_history("wf-sig"))
        qres = self.engine.query_workflow("wf-sig", "snapshot", {"detail": True})
        self.assertEqual(qres, {"owner": "wf-sig", "arg": {"detail": True}})
        self.assertEqual(len(self.engine.get_history("wf-sig")), hist_before)

        # Updates: validator runs before writing to history; duplicate update_id caches result
        handler_calls = {"n": 0}

        def validate_item(state, payload):
            if not isinstance(payload, dict) or not payload.get("item"):
                raise ValueError("item required")
            if payload["item"] in state["items"]:
                return False

        def add_item(state, payload):
            handler_calls["n"] += 1
            state["items"].append(payload["item"])
            return len(state["items"])

        self.engine.register_update("add_item", validate_item, add_item)

        # Rejected update leaves ZERO trace in event history
        with self.assertRaises(ValueError):
            self.engine.update_workflow("wf-sig", "add_item", {"item": ""})
        self.assertEqual(len(self.engine.get_history("wf-sig")), hist_before)
        self.assertEqual(handler_calls["n"], 0)

        # Accepted update executes and caches by update_id
        self.assertEqual(self.engine.update_workflow("wf-sig", "add_item", {"item": "x"}, update_id="upd-1"), 1)
        hist_after_accept = len(self.engine.get_history("wf-sig"))
        self.assertEqual(self.engine.update_workflow("wf-sig", "add_item", {"item": "x"}, update_id="upd-1"), 1)
        self.assertEqual(handler_calls["n"], 1)
        self.assertEqual(len(self.engine.get_history("wf-sig")), hist_after_accept)

        # Validator returning False also leaves ZERO trace
        with self.assertRaises(UpdateRejectedError):
            self.engine.update_workflow("wf-sig", "add_item", {"item": "x"}, update_id="upd-2")
        self.assertEqual(len(self.engine.get_history("wf-sig")), hist_after_accept)

    def test_durable_timers_survive_db_reopen(self):
        self.engine.start_workflow("wf-timer")
        self.engine.start_timer("wf-timer", "t-keep", 10.0, note="wake me", now=1000.0)
        self.engine.start_timer("wf-timer", "t-cancel", 5.0, note="never", now=1000.0)
        self.assertTrue(self.engine.cancel_timer("wf-timer", "t-cancel", now=1001.0))
        self.assertFalse(self.engine.cancel_timer("wf-timer", "t-cancel", now=1002.0))

        # Reopen fresh engine instance on same DB
        reopened = LocalDurableEngine(self.agent)
        self.assertEqual(reopened.poll_due_timers(now=1009.0), [])
        fired = reopened.poll_due_timers(now=1010.5)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["timer_id"], "t-keep")
        self.assertEqual(fired[0]["note"], "wake me")
        self.assertEqual(reopened.poll_due_timers(now=1020.0), [])

        types = [e.event_type for e in reopened.get_history("wf-timer")]
        self.assertEqual(types, ["WorkflowExecutionStarted", "TimerStarted", "TimerStarted", "TimerCanceled", "TimerFired"])

    def test_cancellation_scopes_and_shielded_compensation(self):
        with CancellationScope() as parent:
            with CancellationScope(parent=parent) as child1:
                child2 = parent.create_child()
                child1.cancel("child-only")
                self.assertTrue(child1.is_cancelled())
                self.assertFalse(parent.is_cancelled())
                self.assertFalse(child2.is_cancelled())

            parent.cancel("parent-aborted")
            self.assertTrue(parent.is_cancelled())
            self.assertTrue(child2.is_cancelled())

            # Shielded block executes even though parent scope is already cancelled
            cleaned = []
            with shielded() as cleanup_scope:
                self.assertFalse(cleanup_scope.is_cancelled())
                ctx = ActivityContext(workflow_id="wf-s", run_id="r1", activity_id="c1", activity_type="comp", cancellation_scope=cleanup_scope)
                self.assertFalse(ctx.is_cancelled())
                cleaned.append("released-lock")

            res = shielded(lambda: "compensated")
            self.assertEqual(cleaned, ["released-lock"])
            self.assertEqual(res, "compensated")
            self.assertTrue(parent.is_cancelled())

    def test_child_workflows_parent_close_policies(self):
        self.engine.start_workflow("parent-wf")
        self.engine.start_child_workflow("parent-wf", "child-term", "TERMINATE")
        self.engine.start_child_workflow("parent-wf", "child-aband", "ABANDON")
        self.engine.start_child_workflow("parent-wf", "child-req", "REQUEST_CANCEL")

        self.engine.cancel_workflow("parent-wf", reason="shutdown")

        self.assertEqual(self.engine.describe_workflow("child-term")["status"], "TERMINATED")
        self.assertEqual(self.engine.describe_workflow("child-aband")["status"], "RUNNING")
        self.assertFalse(self.engine.is_cancel_requested("child-aband"))
        self.assertEqual(self.engine.describe_workflow("child-req")["status"], "RUNNING")
        self.assertTrue(self.engine.is_cancel_requested("child-req"))
        # REQUEST_CANCEL child can still run cleanup and close cleanly as CANCELED
        self.engine.cancel_workflow("child-req", reason="cleanup-complete")
        self.assertEqual(self.engine.describe_workflow("child-req")["status"], "CANCELED")

    def test_continue_as_new_and_versioning_patched(self):
        r1 = self.engine.start_workflow("wf-long", {"count": 1})
        self.assertTrue(self.engine.patched("wf-long", "add-audit-v1"))
        # Calling patched again in live mode does not duplicate PatchMarker
        self.assertTrue(self.engine.patched("wf-long", "add-audit-v1"))
        markers = [e for e in self.engine.get_history("wf-long") if e.event_type == "PatchMarker"]
        self.assertEqual(len(markers), 1)
        # Replay mode checks recorded patches deterministically
        self.assertTrue(self.engine.patched("wf-long", "add-audit-v1", replaying=True))
        self.assertFalse(self.engine.patched("wf-long", "future-v2", replaying=True))

        # Pending signals & state survive continue_as_new atomically
        self.engine.send_signal("wf-long", "inbox", {"msg": "pending-1"})
        r2 = self.engine.continue_as_new("wf-long", {"count": 100, "compacted": True}, reason="compaction")
        self.assertEqual(r2["first_run_id"], r1["run_id"])
        self.assertEqual(r2["continued_from_run_id"], r1["run_id"])
        self.assertNotEqual(r2["run_id"], r1["run_id"])
        self.assertEqual(self.engine.describe_workflow("wf-long", run_id=r1["run_id"])["status"], "CONTINUED_AS_NEW")
        self.assertEqual(self.engine.get_state("wf-long"), {"count": 100, "compacted": True})

        r3 = self.engine.continue_as_new("wf-long", {"count": 200}, reason="second")
        self.assertEqual(r3["first_run_id"], r1["run_id"])
        self.assertEqual(r3["continued_from_run_id"], r2["run_id"])

        sigs = self.engine.consume_signals("wf-long", name="inbox")
        self.assertEqual([s["payload"] for s in sigs], [{"msg": "pending-1"}])


class TestTemporalBackend(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.agent = Path(self._tmp.name)

    def test_fallback_to_local_when_unconfigured_or_sdk_absent(self):
        env_backup = {k: os.environ.get(k) for k in ("TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE", "TEMPORAL_TASK_QUEUE", "OMNI_DURABLE_BACKEND")}
        try:
            for k in env_backup:
                os.environ.pop(k, None)
            eng = temporal_backend.get_durable_backend(self.agent)
            self.assertIsInstance(eng, LocalDurableEngine)

            # Even with TEMPORAL_ADDRESS configured, absent SDK falls back cleanly
            os.environ["TEMPORAL_ADDRESS"] = "127.0.0.1:7233"
            with mock.patch.object(temporal_backend, "is_temporal_sdk_available", return_value=False):
                eng2 = temporal_backend.get_durable_backend(self.agent)
                self.assertIsInstance(eng2, LocalDurableEngine)

            # Connection error during Temporal connect also falls back when fallback_on_error=True
            with mock.patch.object(temporal_backend, "is_temporal_sdk_available", return_value=True), \
                 mock.patch.object(temporal_backend.TemporalBackend, "connect", side_effect=ConnectionError("down")):
                eng3 = temporal_backend.get_durable_backend(self.agent)
                self.assertIsInstance(eng3, LocalDurableEngine)
        finally:
            for k, v in env_backup.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_temporal_backend_wrapper_with_mock_client(self):
        calls = []

        class FakeHandle:
            id = "wf-t1"
            result_run_id = "run-t1"

            async def signal(self, name, *args):
                calls.append(("signal", name, args))

            async def query(self, name, *args):
                calls.append(("query", name, args))
                return {"ok": True, "q": name}

            async def execute_update(self, name, *args, id=None):
                calls.append(("update", name, args, id))
                return {"updated": name}

            async def describe(self):
                return type("Desc", (), {"id": "wf-t1", "run_id": "run-t1", "status": "RUNNING", "workflow_type": "AgentWorkflow", "task_queue": "tq", "history_length": 4})()

            async def cancel(self):
                calls.append(("cancel",))

            async def terminate(self, reason):
                calls.append(("terminate", reason))

            async def fetch_history(self):
                return type("Hist", (), {"events": [type("Ev", (), {"event_id": 1, "event_type": "WorkflowExecutionStarted"})()]})()

        class FakeClient:
            async def start_workflow(self, wf_type, *args, **kw):
                calls.append(("start", wf_type, args, kw))
                return FakeHandle()

            def get_workflow_handle(self, wf_id, run_id=None):
                calls.append(("handle", wf_id, run_id))
                return FakeHandle()

            async def create_schedule(self, sid, sched):
                calls.append(("schedule", sid))
                return type("SH", (), {"id": sid})()

        tb = temporal_backend.TemporalBackend(address="127.0.0.1:7233", client=FakeClient())
        self.assertEqual(tb.start_workflow("wf-t1", {"a": 1})["run_id"], "run-t1")
        tb.send_signal("wf-t1", "ping", {"x": 2})
        tb.signal_with_start("wf-t1", {"a": 1}, "go", {"y": 3})
        self.assertEqual(tb.query_workflow("wf-t1", "status")["ok"], True)
        self.assertEqual(tb.update_workflow("wf-t1", "set", {"z": 4}, update_id="u1")["updated"], "set")
        self.assertEqual(tb.describe_workflow("wf-t1")["status"], "RUNNING")
        self.assertEqual(len(tb.get_history("wf-t1")), 1)
        tb.cancel_workflow("wf-t1")
        tb.terminate_workflow("wf-t1", reason="done")
        with mock.patch.object(temporal_backend, "is_temporal_sdk_available", return_value=False):
            self.assertEqual(tb.schedule("sched-1", "0 * * * *")["schedule_id"], "sched-1")
        self.assertTrue(any(c[0] == "schedule" for c in calls))


class TestDurableCapabilityIntegration(CapCase):
    def test_retry_policy_non_retryable_and_idempotent_tools(self):
        calls = {"write_safe": 0, "write_unsafe": 0, "maint": 0}

        def tools(_s):
            def write_safe(_id, p, signal=None, on_update=None, ctx=None):
                calls["write_safe"] += 1
                if calls["write_safe"] < 2:
                    raise ToolError("HTTP 503 temporary")
                return text_result("saved")

            def write_unsafe(_id, p, signal=None, on_update=None, ctx=None):
                calls["write_unsafe"] += 1
                raise ToolError("HTTP 503 temporary")

            def maint(_id, p, signal=None, on_update=None, ctx=None):
                calls["maint"] += 1
                raise ToolError("HTTP 503 MaintenanceMode")

            mk = lambda n, f, ro: ToolDef(name=n, label=n, description=n, parameters={"type": "object", "properties": {}}, execute=f, read_only=ro)  # noqa: E731
            return {
                "write_safe": mk("write_safe", write_safe, False),
                "write_unsafe": mk("write_unsafe", write_unsafe, False),
                "maint": mk("maint", maint, True),
            }

        capmod.register(capmod.Capability("t-idemp", "t", "t", tools=tools))
        (self.profiles / "di.json").write_text(
            json.dumps(
                {
                    "name": "di",
                    "extends": "lean",
                    "capabilities": ["durable", "t-idemp"],
                    "durable": {
                        "retries": 3,
                        "backoff": 0.005,
                        "backoff_coefficient": 2.0,
                        "maximum_interval": 0.02,
                        "jitter": 0.1,
                        "non_retryable_errors": ["MaintenanceMode"],
                        "idempotent_tools": ["write_safe"],
                    },
                }
            )
        )
        try:
            s = self.session(profile="di", no_session=False)
            Faux.queue = [{"tools": [{"tool": "write_safe"}, {"tool": "write_unsafe"}, {"tool": "maint"}]}, {"text": "done"}]
            s.prompt("run tools")
            self.assertEqual(calls, {"write_safe": 2, "write_unsafe": 1, "maint": 1})

            # Non-ephemeral session recorded workflow & activity events in sqlite
            eng = LocalDurableEngine(self.agent)
            wf_id = durable.active_workflow_id(s)
            events = eng.get_history(wf_id)
            types = {e.event_type for e in events}
            self.assertTrue({"WorkflowExecutionStarted", "ActivityTaskScheduled", "ActivityTaskStarted", "ActivityTaskCompleted"} <= types)
        finally:
            capmod.unregister("t-idemp")

    def test_ephemeral_session_skips_auto_sqlite_and_workflow_tool_and_commands(self):
        eph = self.session(capabilities=["durable"], no_session=True)
        Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "done"}]
        eph.prompt("read a")
        self.assertFalse((self.agent / "durable_workflows.sqlite").exists())

        # Persistent session exercises durable_workflow tool + /workflow slash commands
        s = self.session(capabilities=["durable"], no_session=False)
        wf_id = durable.active_workflow_id(s)
        st = self.call(s, "durable_workflow", {"action": "status"})
        self.assertIn(wf_id, self.text(st))

        slp = self.call(s, "durable_workflow", {"action": "sleep", "delay_seconds": 0.0, "timer_id": "t-now", "note": "wake"})
        self.assertIn("t-now", self.text(slp))

        sig = self.call(s, "durable_workflow", {"action": "signal", "name": "deploy", "payload": {"env": "prod"}})
        self.assertIn("Sent signal 'deploy'", self.text(sig))

        q = self.call(s, "durable_workflow", {"action": "query", "name": "pending_signals"})
        self.assertIn("deploy", self.text(q))

        port = Port()
        cmds = Commands(s, port)
        self.assertTrue(cmds.run("workflow", "status"))
        self.assertTrue(cmds.run("workflow", "history 10"))
        self.assertTrue(cmds.run("workflow", 'update set_state {"mode":"fast"}'))
        self.assertTrue(cmds.run("workflow", "query state"))
        self.assertIn("fast", port.notes[-1][1])
        self.assertTrue(cmds.run("workflow", "timers poll"))
        self.assertIn("Fired timer t-now", port.notes[-1][1])
        self.assertTrue(cmds.run("workflow", "continue-as-new test-reason"))
        self.assertIn("Continued workflow", port.notes[-1][1])


class TestSchedulerTemporalFeatures(CapCase):
    def setUp(self):
        super().setUp()
        (self.profiles / "sc.json").write_text(json.dumps({"name": "sc", "extends": "core", "capabilities": ["scheduler"]}))

    def test_all_six_overlap_policies(self):
        now = time.time()

        # 1. SKIP
        j_skip = scheduler.create_job(self.agent, "skip", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 120, overlap_policy="SKIP")
        jobs = scheduler.load_jobs(self.agent)
        jobs[0]["running_since"] = now - 10
        scheduler.save_jobs(self.agent, jobs)
        self.assertEqual(scheduler.run_due(self.agent, now=now), [])
        reloaded = scheduler.load_jobs(self.agent)[0]
        self.assertEqual(reloaded["recent_actions"][-1]["status"], "skipped")
        scheduler.remove_job(self.agent, j_skip["id"])

        # 2. BUFFER_ONE (coalesces multiple overlapping ticks into 1 buffered run)
        j_b1 = scheduler.create_job(self.agent, "b1", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 300, overlap_policy="BUFFER_ONE")
        jobs = scheduler.load_jobs(self.agent)
        jobs[0]["running_since"] = now - 10
        scheduler.save_jobs(self.agent, jobs)
        self.assertEqual(scheduler.run_due(self.agent, now=now), [])
        self.assertEqual(scheduler.run_due(self.agent, now=now + 120), [])
        b1_state = scheduler.load_jobs(self.agent)[0]
        self.assertEqual(len(b1_state["buffered_ticks"]), 1)
        b1_state.pop("running_since", None)
        scheduler.save_jobs(self.agent, [b1_state])
        Faux.queue = [{"text": "buffered-one-ran"}]
        res = scheduler.run_due(self.agent, now=now + 130)
        self.assertEqual([r["text"] for r in res], ["buffered-one-ran"])
        scheduler.remove_job(self.agent, j_b1["id"])

        # 3. BUFFER_ALL (buffers multiple overlapping ticks, runs sequentially when idle)
        j_ba = scheduler.create_job(self.agent, "ba", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 300, overlap_policy="BUFFER_ALL")
        jobs = scheduler.load_jobs(self.agent)
        jobs[0]["running_since"] = now - 10
        scheduler.save_jobs(self.agent, jobs)
        self.assertEqual(scheduler.run_due(self.agent, now=now), [])
        self.assertEqual(scheduler.run_due(self.agent, now=now + 120), [])
        ba_state = scheduler.load_jobs(self.agent)[0]
        self.assertEqual(len(ba_state["buffered_ticks"]), 2)
        ba_state.pop("running_since", None)
        scheduler.save_jobs(self.agent, [ba_state])
        Faux.queue = [{"text": "run1"}, {"text": "run2"}]
        res = scheduler.run_due(self.agent, now=now + 130)
        self.assertEqual([r["text"] for r in res], ["run1", "run2"])
        scheduler.remove_job(self.agent, j_ba["id"])

        # 4. CANCEL_OTHER
        j_co = scheduler.create_job(self.agent, "co", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 120, overlap_policy="CANCEL_OTHER")
        jobs = scheduler.load_jobs(self.agent)
        jobs[0]["running_since"] = now - 10
        scheduler.save_jobs(self.agent, jobs)
        Faux.queue = [{"text": "canceler-won"}]
        res = scheduler.run_due(self.agent, now=now)
        self.assertEqual([r["text"] for r in res], ["canceler-won"])
        co_actions = [a["kind"] for a in scheduler.load_jobs(self.agent)[0]["recent_actions"]]
        self.assertIn("canceled", co_actions)
        scheduler.remove_job(self.agent, j_co["id"])

        # 5. TERMINATE_OTHER
        j_to = scheduler.create_job(self.agent, "to", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 120, overlap_policy="TERMINATE_OTHER")
        jobs = scheduler.load_jobs(self.agent)
        jobs[0]["running_since"] = now - 10
        scheduler.save_jobs(self.agent, jobs)
        Faux.queue = [{"text": "terminator-won"}]
        res = scheduler.run_due(self.agent, now=now)
        self.assertEqual([r["text"] for r in res], ["terminator-won"])
        to_actions = [a["kind"] for a in scheduler.load_jobs(self.agent)[0]["recent_actions"]]
        self.assertIn("terminated", to_actions)
        scheduler.remove_job(self.agent, j_to["id"])

        # 6. ALLOW_ALL (runs concurrently even while another run is active)
        j_aa = scheduler.create_job(self.agent, "aa", "p", "every 1m", str(self.dir), "sc", "faux/faux-1", now=now - 120, overlap_policy="ALLOW_ALL")
        entered = threading.Event()
        release = threading.Event()
        orig_run_job = scheduler.run_job

        def slow_run_job(agent_dir, job):
            if not entered.is_set():
                entered.set()
                release.wait(5)
            return ("ok", f"done-{job['_run_token'][:4]}")

        with mock.patch.object(scheduler, "run_job", side_effect=slow_run_job):
            out1 = {}
            t1 = threading.Thread(target=lambda: out1.update(res=scheduler.run_due(self.agent, now=now)))
            t1.start()
            self.assertTrue(entered.wait(5))
            # While run 1 is blocked, run 2 at now + 70 runs concurrently!
            res2 = scheduler.run_due(self.agent, now=now + 70)
            self.assertEqual(len(res2), 1)
            release.set()
            t1.join(5)
            self.assertEqual(len(out1["res"]), 1)
        scheduler.remove_job(self.agent, j_aa["id"])

    def test_backfill_timezone_jitter_catchup_remaining_bounds_and_pause_on_failure(self):
        # Timezone validation & cron calculation
        base_utc = datetime.fromisoformat("2026-07-01T12:00:00+00:00").timestamp()
        sched_cron = scheduler.parse_schedule("0 9 * * *")
        ny_ts = scheduler.next_run(sched_cron, base_utc, timezone="America/New_York")
        tokyo_ts = scheduler.next_run(sched_cron, base_utc, timezone="Asia/Tokyo")
        self.assertNotEqual(ny_ts, tokyo_ts)
        with self.assertRaises(ValueError):
            scheduler.create_job(self.agent, "badtz", "p", "every 1m", str(self.dir), timezone="Invalid/Zone")

        # Jitter stays within [base, base + jitter_seconds]
        rng = random.Random(7)
        s_int = scheduler.parse_schedule("every 1h")
        j_vals = [scheduler.next_run(s_int, 1000.0, jitter_seconds=30.0, rng=rng) for _ in range(10)]
        self.assertGreater(len(set(j_vals)), 1)
        self.assertTrue(all(4600.0 <= v <= 4630.0 for v in j_vals))

        # Backfill generates & executes historical ticks
        j_bf = scheduler.create_job(self.agent, "bf", "p", "every 1h", str(self.dir), "sc", "faux/faux-1", now=20000.0)
        Faux.queue = [{"text": "bf-1"}, {"text": "bf-2"}, {"text": "bf-3"}]
        bf_res = scheduler.backfill(self.agent, j_bf["id"], 1000.0, 11800.0)
        self.assertEqual([r["text"] for r in bf_res], ["bf-1", "bf-2", "bf-3"])
        self.assertEqual(scheduler.load_jobs(self.agent)[0]["runs"], 3)

        # Backfill queue-only mode
        q_res = scheduler.backfill(self.agent, j_bf["id"], 1000.0, 4600.0, execute=False)
        self.assertEqual(len(q_res), 1)
        self.assertEqual(len(scheduler.load_jobs(self.agent)[0]["buffered_ticks"]), 1)
        scheduler.remove_job(self.agent, j_bf["id"])

        # Catchup window skips stale tick and advances next_run
        now = time.time()
        j_cu = scheduler.create_job(
            self.agent, "cu", "p", "every 1m", str(self.dir), "sc", "faux/faux-1",
            now=now - 1000, catchup_window_seconds=30,
        )
        self.assertEqual(scheduler.run_due(self.agent, now=now), [])
        cu_job = scheduler.load_jobs(self.agent)[0]
        self.assertEqual(cu_job["recent_actions"][-1]["kind"], "skipped_catchup")
        self.assertGreater(cu_job["next_run"], now)
        scheduler.remove_job(self.agent, j_cu["id"])

        # remaining_actions, start_at, end_at
        j_rem = scheduler.create_job(
            self.agent, "rem", "p", "every 1m", str(self.dir), "sc", "faux/faux-1",
            now=1000.0, remaining_actions=2, start_at=1100.0, end_at=5000.0,
        )
        self.assertEqual(scheduler.run_due(self.agent, now=1050.0), [])  # before start_at
        Faux.queue = [{"text": "ok1"}, {"text": "ok2"}]
        self.assertEqual(len(scheduler.run_due(self.agent, now=1150.0)), 1)
        self.assertEqual(len(scheduler.run_due(self.agent, now=1250.0)), 1)
        rem_job = scheduler.load_jobs(self.agent)[0]
        self.assertEqual((rem_job["remaining_actions"], rem_job["enabled"], rem_job["next_run"]), (0, False, None))
        scheduler.remove_job(self.agent, j_rem["id"])

        # pause_on_failure
        j_pf = scheduler.create_job(
            self.agent, "pf", "p", "every 1m", str(self.dir), "sc", "faux/faux-1",
            now=now - 120, pause_on_failure=True,
        )
        with mock.patch.object(scheduler, "run_job", return_value=("error", "boom")):
            res_pf = scheduler.run_due(self.agent, now=now)
        self.assertEqual(res_pf[0]["status"], "error")
        pf_job = scheduler.load_jobs(self.agent)[0]
        self.assertFalse(pf_job["enabled"])
        self.assertEqual(pf_job.get("paused_reason"), "failure")

    def test_send_signal_to_workflow_id_via_scheduler_tool_and_cli(self):
        eng = LocalDurableEngine(self.agent)
        eng.start_workflow("wf-target", {"ok": False})

        n = scheduler.send_signal(self.agent, "approve", {"by": "ops"}, workflow_id="wf-target")
        self.assertEqual(n, 1)

        s = self.session(profile="sc")
        res = self.call(s, "cronjob", {"action": "signal", "name": "confirm", "payload": "go", "workflow_id": "wf-target"})
        self.assertIn("wf-target", self.text(res))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = scheduler.cli(["signal", "cli-sig", "hello", "--workflow", "wf-target"], self.agent)
        self.assertEqual(rc, 0)

        sigs = eng.consume_signals("wf-target")
        self.assertEqual([x["signal_name"] for x in sigs], ["approve", "confirm", "cli-sig"])

    def test_cross_process_os_file_lock(self):
        # Spawn a child Python process that acquires _file_lock(self.agent) and signals via stdout
        script = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from pathlib import Path\n"
            "from src.pi.caps import scheduler\n"
            f"with scheduler._file_lock(Path({str(self.agent)!r})):\n"
            "    print('LOCKED', flush=True)\n"
            "    time.sleep(0.45)\n"
        )
        t0 = time.monotonic()
        with subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")
                with scheduler._file_lock(self.agent):
                    elapsed = time.monotonic() - t0
                self.assertGreaterEqual(elapsed, 0.35)
            finally:
                proc.wait(timeout=10)
                stderr_txt = proc.stderr.read()
                self.assertEqual(proc.returncode, 0, stderr_txt)


if __name__ == "__main__":
    unittest.main()
