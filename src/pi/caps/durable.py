"""`durable`: runs that survive a crash (Temporal's durable-execution idea, applied to an agent run).

Temporal keeps an event history for every workflow, so after a crash it replays completed steps from the record and
only re-runs what never finished. A session file already is such a history (every message and tool result is
appended as it happens); this capability adds:

1. **Run markers & resume.** `started` / `ended` entries around each agent run, `/resume-run`, and automatic
   repair of dangling tool calls before continuing.
2. **Activity retry policy.** Transient failures of read-only tools (or explicitly opted-in `idempotent_tools`) are
   retried with `RetryPolicy` (`backoff_coefficient`, `maximum_interval`, `non_retryable_errors`, `jitter`,
   `expiration_seconds`) before the model ever sees the error.
3. **Durable workflow event store & controls.** Non-ephemeral sessions record typed workflow & activity events in
   `<agent-dir>/durable_workflows.sqlite` (or Temporal Server when configured), track an active `workflow_id`, and
   expose `/workflow [status|history|query|signal|update|timers|continue-as-new]` plus the `durable_workflow` tool.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..durable_engine import LocalDurableEngine, RetryPolicy
from ..temporal_backend import get_durable_backend
from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

TRANSIENT = re.compile(
    r"timed? ?out|temporar|connection (?:reset|refused|aborted|error)|unreachable|"
    r"HTTP (?:429|500|502|503|504)|rate limit|try again|EAI_AGAIN|ECONNRESET",
    re.I,
)
INTERRUPTED = (
    "[interrupted] The process stopped while this tool call was running, before a result was recorded. "
    "Its effect is unknown: check the current state first, and repeat the call only if it is still needed."
)


def _messages(session: Any) -> List[Dict[str, Any]]:
    return [e["message"] for e in session.sessions.get_branch() if e.get("type") == "message"]


def last_marker(session: Any) -> Optional[Dict[str, Any]]:
    for e in reversed(session.sessions.get_branch()):
        if e.get("type") == "custom" and e.get("customType") == "durable-run":
            return e.get("data") or {}
    return None


def pending_tool_calls(session: Any) -> List[Dict[str, Any]]:
    """Tool calls of the last assistant message that have no recorded result."""
    msgs = _messages(session)
    idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("role") == "assistant"), None)
    if idx is None:
        return []
    calls = [b for b in msgs[idx].get("content") or [] if isinstance(b, dict) and b.get("type") == "toolCall"]
    done = {m.get("toolCallId") for m in msgs[idx + 1:] if m.get("role") == "toolResult"}
    return [c for c in calls if c.get("id") not in done]


def interrupted(session: Any) -> Optional[str]:
    """Why the last run looks unfinished (None = nothing to resume)."""
    if getattr(session, "is_streaming", False):
        return None
    marker = last_marker(session)
    if not marker or marker.get("state") != "started":
        return None
    pending = pending_tool_calls(session)
    if pending:
        return f"{len(pending)} tool call(s) had no result: {', '.join(c.get('name', '?') for c in pending)}"
    msgs = _messages(session)
    if msgs and msgs[-1].get("role") in ("user", "toolResult"):
        return "the model had not answered yet"
    return "the run never reached its end"


def repair(session: Any) -> int:
    """Close an interrupted run in the record: give every unanswered tool call an 'interrupted' result."""
    now = int(time.time() * 1000)
    pending = pending_tool_calls(session)
    for call in pending:
        session.sessions.append_message(
            {
                "role": "toolResult",
                "toolCallId": call["id"],
                "toolName": call.get("name"),
                "content": [{"type": "text", "text": INTERRUPTED}],
                "isError": True,
                "details": {"interrupted": True},
                "timestamp": now,
            }
        )
    session.sessions.append_custom("durable-run", {"state": "ended", "outcome": "interrupted", "repaired": len(pending)})
    return len(pending)


def resume(session: Any) -> str:
    why = interrupted(session)
    if why is None:
        return "Nothing to resume: the last run finished."
    repair(session)
    session.run([])
    return f"Resumed the interrupted run ({why})."


def _is_persistent(session: Any) -> bool:
    opts = getattr(session, "opts", None)
    if opts is not None and getattr(opts, "no_session", False):
        return False
    sm = getattr(session, "sessions", None)
    return bool(getattr(sm, "persist", True))


def _state(session: Any) -> Dict[str, Any]:
    st = getattr(session, "_durable", None)
    if st is None:
        st = session._durable = {"unsub": None, "workflow_id": None, "engine": None, "activities": {}}
    return st


def active_workflow_id(session: Any) -> str:
    """Return (and cache) the active workflow_id associated with this session."""
    st = _state(session)
    if st.get("workflow_id"):
        return str(st["workflow_id"])
    sm = getattr(session, "sessions", None)
    if sm is not None:
        for e in reversed(sm.get_branch()):
            if e.get("type") == "custom" and e.get("customType") == "durable-workflow":
                wf = (e.get("data") or {}).get("workflow_id")
                if wf:
                    st["workflow_id"] = str(wf)
                    return str(wf)
        sid = getattr(sm, "session_id", "")
        if sid:
            st["workflow_id"] = str(sid)
            return str(sid)
    wf_id = f"session-{uuid.uuid4().hex[:12]}"
    st["workflow_id"] = wf_id
    return wf_id


def _register_default_handlers(engine: Any, session: Any) -> None:
    if not isinstance(engine, LocalDurableEngine):
        return
    engine.register_query("state", lambda state, _a=None: state)
    engine.register_query(
        "status",
        lambda state, _a=None: {
            "workflow_id": active_workflow_id(session),
            "state": state,
        },
    )
    engine.register_query(
        "pending_signals",
        lambda _state, args=None: engine.pending_signals(
            active_workflow_id(session),
            name=args.get("name") if isinstance(args, dict) else None,
        ),
    )
    engine.register_query(
        "timers",
        lambda _state, args=None: engine.list_timers(
            active_workflow_id(session),
            status=args.get("status") if isinstance(args, dict) else None,
        ),
    )

    def validate_set_state(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ValueError("set_state payload must be a JSON object")

    def handle_set_state(state: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        state.update(payload)
        return dict(state)

    engine.register_update("set_state", validate_set_state, handle_set_state)


def get_engine(session: Any) -> Any:
    """Lazily obtain and configure the durable workflow engine for `session`."""
    st = _state(session)
    eng = st.get("engine")
    if eng is None:
        agent_dir = Path(getattr(session, "agent_dir", "."))
        prof = getattr(session, "profile", None)
        eng = get_durable_backend(agent_dir, prof)
        _register_default_handlers(eng, session)
        st["engine"] = eng
    return eng


def _ensure_session_workflow(session: Any) -> str:
    wf_id = active_workflow_id(session)
    eng = get_engine(session)
    if isinstance(eng, LocalDurableEngine):
        eng.ensure_workflow(
            wf_id,
            initial_state={
                "cwd": str(getattr(session, "cwd", "")),
                "session_id": str(getattr(getattr(session, "sessions", None), "session_id", "")),
            },
            workflow_type="agent_session",
        )
    else:
        try:
            eng.describe_workflow(wf_id)
        except Exception:
            eng.start_workflow(wf_id, initial_state={"cwd": str(getattr(session, "cwd", ""))})
    return wf_id


def _setup(session: Any) -> str:
    _unload(session)
    st = _state(session)

    def on_event(ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        try:
            if t == "agent_start":
                session.sessions.append_custom("durable-run", {"state": "started", "at": time.time()})
                if _is_persistent(session):
                    _ensure_session_workflow(session)
            elif t == "agent_end":
                session.sessions.append_custom("durable-run", {"state": "ended", "outcome": ev.get("outcome")})
                if _is_persistent(session):
                    eng = get_engine(session)
                    if isinstance(eng, LocalDurableEngine):
                        wf_id = _ensure_session_workflow(session)
                        eng.update_state(wf_id, {"last_outcome": ev.get("outcome"), "last_ended_at": time.time()})
            elif t == "session_start":  # the session file is open now: was its last run cut off?
                if _is_persistent(session):
                    _ensure_session_workflow(session)
                why = interrupted(session)
                if why:
                    text = f"The last run in this session was interrupted ({why}). /resume-run continues it."
                    session.diagnostics.append(text)
                    session._notify({"type": "notice", "level": "warning", "message": text})
            elif t == "tool_execution_start" and _is_persistent(session):
                eng = get_engine(session)
                if isinstance(eng, LocalDurableEngine):
                    wf_id = _ensure_session_workflow(session)
                    call_id = str(ev.get("toolCallId") or uuid.uuid4().hex[:10])
                    tool_name = str(ev.get("toolName") or "tool")
                    eng.schedule_activity(wf_id, f"tool:{tool_name}", activity_id=call_id, args=ev.get("args"))
                    eng.start_activity(wf_id, call_id)
                    st["activities"][call_id] = tool_name
            elif t == "tool_execution_end" and _is_persistent(session):
                eng = get_engine(session)
                if isinstance(eng, LocalDurableEngine):
                    wf_id = _ensure_session_workflow(session)
                    call_id = str(ev.get("toolCallId") or "")
                    if call_id in st["activities"]:
                        if ev.get("isError"):
                            res = ev.get("result") or {}
                            err_txt = "".join(
                                b.get("text", "") for b in (res.get("content") or []) if isinstance(b, dict) and b.get("type") == "text"
                            )
                            eng.fail_activity(wf_id, call_id, err_txt or "tool error", retryable=False)
                        else:
                            eng.complete_activity(wf_id, call_id, {"ok": True})
                        st["activities"].pop(call_id, None)
        except Exception:
            pass

    st["unsub"] = session.subscribe(on_event)
    return ""


def _on_prompt(session: Any, text: str) -> None:
    if interrupted(session):  # a new message on a cut-off run: make the record valid before continuing
        repair(session)
    return None


def _unload(session: Any) -> None:
    st = getattr(session, "_durable", None)
    if st:
        if st.get("unsub"):
            st["unsub"]()
        eng = st.get("engine")
        if eng is not None and hasattr(eng, "close"):
            try:
                eng.close()
            except Exception:
                pass
    session._durable = None


def _build_retry_policy(session: Any, tool_name: str) -> RetryPolicy:
    opt = session.profile.get("durable") if isinstance(session.profile.get("durable"), dict) else {}
    per_tool = (opt.get("tools") or {}).get(tool_name) if isinstance(opt.get("tools"), dict) else None
    per_tool = per_tool if isinstance(per_tool, dict) else {}
    return RetryPolicy.from_config(opt, per_tool=per_tool)


def _after_tool(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not result.get("isError"):
        return None
    tool = session.all_tools().get(tool_name)
    if tool is None:
        return None
    policy = _build_retry_policy(session, tool_name)
    if not policy.is_tool_retryable(tool_name, bool(tool.read_only)):
        return None  # only read-only tools or explicitly opted-in idempotent tools

    text = "".join(b.get("text", "") for b in result.get("content") or [] if b.get("type") == "text")
    if policy.maximum_attempts <= 1 or policy.is_non_retryable(text) or not TRANSIENT.search(text):
        return None

    from ..tools.base import ToolContext, ToolError

    signal = getattr(session, "signal", None)
    started_at = time.time()
    max_retries = policy.maximum_attempts - 1
    attempts_done = 0

    for attempt in range(1, max_retries + 1):
        elapsed = time.time() - started_at
        if policy.expiration_seconds is not None and elapsed >= policy.expiration_seconds:
            break
        delay = policy.next_delay(attempt)
        if policy.expiration_seconds is not None:
            delay = min(delay, max(0.0, policy.expiration_seconds - elapsed))
        if delay > 0.0:
            time.sleep(delay)
        if signal is not None and getattr(signal, "aborted", False):
            return None
        attempts_done = attempt
        if _is_persistent(session):
            try:
                eng = get_engine(session)
                if isinstance(eng, LocalDurableEngine):
                    wf_id = _ensure_session_workflow(session)
                    eng.record_event(
                        wf_id,
                        "ActivityHeartbeat",
                        {"tool": tool_name, "retry_attempt": attempt, "delay": delay, "previous_error": text[:500]},
                    )
            except Exception:
                pass
        try:
            r = tool.execute(
                f"retry-{attempt}-{int(time.time() * 1000)}",
                args,
                signal,
                None,
                ToolContext(cwd=session.cwd, signal=signal, model=session.model, session=session),
            )
        except ToolError as e:
            r = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except Exception as e:
            r = {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}

        if not r.get("isError"):
            if isinstance(r.get("details"), (dict, type(None))):
                r["details"] = {**(r.get("details") or {}), "retries": attempt}
            return r

        text = "".join(b.get("text", "") for b in r.get("content") or [] if b.get("type") == "text")
        if policy.is_non_retryable(text) or not TRANSIENT.search(text):
            return r

    if attempts_done <= 0:
        return None
    note = f"\n[failed after {attempts_done} automatic retr{'y' if attempts_done == 1 else 'ies'}]"
    return {**result, "content": list(result.get("content") or []) + [{"type": "text", "text": note}]}


def _parse_maybe_json(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        return s


def _workflow_command(session: Any, args: str) -> str:
    parts = (args or "").strip().split(None, 2)
    sub = parts[0].lower() if parts else "status"
    eng = get_engine(session)
    wf_id = _ensure_session_workflow(session)

    if sub == "status":
        desc = eng.describe_workflow(wf_id)
        return (
            f"Workflow: {desc['workflow_id']} (run={desc['run_id']}, status={desc['status']})\n"
            f"First run: {desc.get('first_run_id')} | Continued from: {desc.get('continued_from_run_id') or '—'}\n"
            f"Events: {desc.get('history_length', '?')} | Pending signals: {desc.get('pending_signals', 0)} | "
            f"Pending timers: {desc.get('pending_timers', 0)}"
        )

    if sub == "history":
        limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 20
        events = eng.get_history(wf_id)
        shown = events[-limit:] if limit > 0 else events
        if not shown:
            return "No history events recorded."
        lines = []
        for ev in shown:
            etype = ev["event_type"] if isinstance(ev, dict) else ev.event_type
            eid = ev["event_id"] if isinstance(ev, dict) else ev.event_id
            ts = ev["timestamp"] if isinstance(ev, dict) else ev.timestamp
            attrs = ev.get("attributes", {}) if isinstance(ev, dict) else ev.attributes
            stamp = time.strftime("%H:%M:%S", time.localtime(ts)) if ts else ""
            lines.append(f"#{eid}  {stamp}  {etype}  {json.dumps(attrs, ensure_ascii=False)[:140]}")
        return "\n".join(lines)

    if sub == "query":
        if len(parts) < 2:
            return "usage: /workflow query <name> [json-args]"
        qname = parts[1]
        qargs = _parse_maybe_json(parts[2]) if len(parts) > 2 else None
        res = eng.query_workflow(wf_id, qname, qargs)
        return json.dumps(res, indent=2, ensure_ascii=False, default=str)

    if sub == "signal":
        if len(parts) < 2:
            return "usage: /workflow signal <name> [payload]"
        sname = parts[1]
        payload = _parse_maybe_json(parts[2]) if len(parts) > 2 else None
        out = eng.send_signal(wf_id, sname, payload)
        return f"Signal '{sname}' delivered to {wf_id} (run={out.get('run_id', '?')})."

    if sub == "update":
        if len(parts) < 2:
            return "usage: /workflow update <name> [json-payload]"
        uname = parts[1]
        payload = _parse_maybe_json(parts[2]) if len(parts) > 2 else None
        res = eng.update_workflow(wf_id, uname, payload)
        return f"Update '{uname}' accepted: {json.dumps(res, ensure_ascii=False, default=str)}"

    if sub == "timers":
        if not isinstance(eng, LocalDurableEngine):
            return "Timers inspection is supported on the local durable engine."
        if len(parts) > 1 and parts[1].lower() == "poll":
            fired = eng.poll_due_timers(workflow_id=wf_id)
            if not fired:
                return "No timers are due."
            return "\n".join(f"Fired timer {t['timer_id']} (note={t['note']})" for t in fired)
        timers = eng.list_timers(wf_id)
        if not timers:
            return "No timers for this workflow."
        return "\n".join(
            f"{t['timer_id']}  {t['status']:<9}  delay={t['delay_seconds']}s  "
            f"fire_at={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t['fire_at']))}  {t['note']}"
            for t in timers
        )

    if sub == "continue-as-new":
        if not isinstance(eng, LocalDurableEngine):
            return "continue-as-new is supported on the local durable engine."
        reason = " ".join(parts[1:]) if len(parts) > 1 else "compaction"
        state = eng.get_state(wf_id)
        new_run = eng.continue_as_new(wf_id, state, reason=reason)
        return (
            f"Continued workflow {wf_id} as new run {new_run['run_id']} "
            f"(from={new_run['continued_from_run_id']}, first={new_run['first_run_id']}, reason={reason})."
        )

    return "usage: /workflow [status|history|query|signal|update|timers|continue-as-new]"


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id: str, p: Dict[str, Any], signal=None, on_update=None, ctx=None) -> Dict[str, Any]:
        action = str(p.get("action") or "status").strip().lower()
        eng = get_engine(session)
        wf_id = str(p.get("workflow_id") or "").strip() or _ensure_session_workflow(session)

        if action == "status":
            try:
                desc = eng.describe_workflow(wf_id)
            except Exception as e:
                raise ToolError(str(e)) from None
            return text_result(
                f"Workflow {desc['workflow_id']} status={desc['status']} run={desc.get('run_id')} "
                f"(events={desc.get('history_length', '?')}, pending_signals={desc.get('pending_signals', 0)}, "
                f"pending_timers={desc.get('pending_timers', 0)})",
                desc,
            )

        if action == "sleep":
            if p.get("delay_seconds") is None:
                raise ToolError("action='sleep' requires delay_seconds")
            delay = float(p["delay_seconds"])
            if delay < 0:
                raise ToolError("delay_seconds must be >= 0")
            if not isinstance(eng, LocalDurableEngine):
                raise ToolError("durable sleep timer requires LocalDurableEngine")
            tid = str(p.get("timer_id") or f"sleep-{uuid.uuid4().hex[:8]}")
            note = str(p.get("note") or "")
            try:
                timer = eng.start_timer(wf_id, tid, delay, note=note)
            except Exception as e:
                raise ToolError(str(e)) from None
            return text_result(
                f"Started durable timer '{timer['timer_id']}' for {timer['delay_seconds']}s on workflow {wf_id}.",
                timer,
            )

        if action == "signal":
            name = str(p.get("name") or "").strip()
            if not name:
                raise ToolError("action='signal' requires name")
            payload = p.get("payload")
            try:
                out = eng.send_signal(wf_id, name, payload)
            except Exception as e:
                raise ToolError(str(e)) from None
            return text_result(f"Sent signal '{name}' to workflow {wf_id}.", out)

        if action == "query":
            name = str(p.get("name") or "status").strip()
            args = p.get("payload") if "payload" in p else p.get("args")
            try:
                res = eng.query_workflow(wf_id, name, args)
            except Exception as e:
                raise ToolError(str(e)) from None
            return text_result(json.dumps(res, ensure_ascii=False, default=str), {"workflow_id": wf_id, "query": name, "result": res})

        if action == "continue_as_new":
            if not isinstance(eng, LocalDurableEngine):
                raise ToolError("continue_as_new requires LocalDurableEngine")
            reason = str(p.get("reason") or p.get("note") or "compaction")
            carried = p.get("state") if isinstance(p.get("state"), dict) else None
            if carried is None:
                carried = p.get("payload") if isinstance(p.get("payload"), dict) else eng.get_state(wf_id)
            try:
                new_run = eng.continue_as_new(wf_id, carried, reason=reason)
            except Exception as e:
                raise ToolError(str(e)) from None
            return text_result(
                f"Continued workflow {wf_id} as new run {new_run['run_id']} (from {new_run['continued_from_run_id']}).",
                new_run,
            )

        raise ToolError("action must be status, sleep, signal, query, or continue_as_new")

    return {
        "durable_workflow": ToolDef(
            name="durable_workflow",
            label="Durable workflow",
            description="Inspect or control a Temporal-style durable workflow: status, sleep (durable timer), "
                        "signal, query, or continue_as_new.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "sleep", "signal", "query", "continue_as_new"]},
                    "workflow_id": {"type": "string", "description": "Target workflow id (defaults to current session workflow)"},
                    "name": {"type": "string", "description": "Signal or query name"},
                    "payload": {"description": "Signal payload, query args, or carried state"},
                    "delay_seconds": {"type": "number", "description": "Timer duration in seconds for action=sleep"},
                    "timer_id": {"type": "string", "description": "Optional custom timer id for action=sleep"},
                    "note": {"type": "string", "description": "Optional note for sleep or continue_as_new"},
                    "reason": {"type": "string", "description": "Reason for continue_as_new"},
                    "state": {"type": "object", "description": "Carried state object for continue_as_new"},
                },
                "required": ["action"],
            },
            execute=execute,
            prompt_snippet="Inspect, sleep, signal, query, or continue_as_new the durable workflow",
        )
    }


def _commands(session: Any) -> Dict[str, Any]:
    return {
        "resume-run": ("Continue a run that was cut off (crash, closed terminal)", lambda _a: resume(session)),
        "workflow": (
            "Inspect or control the durable workflow [status|history|query|signal|update|timers|continue-as-new]",
            lambda a: _workflow_command(session, a),
        ),
    }


CAPABILITIES = [
    Capability(
        "durable",
        "Durable runs",
        "Detect a run that was cut off and resume it from the record; retry transient failures with RetryPolicy; "
        "persist typed workflow event history, signals, queries, updates, and timers.",
        "Temporal durable execution",
        tools=_tools,
        prompt=_setup,
        after_tool=_after_tool,
        on_prompt=_on_prompt,
        commands=_commands,
        unload=_unload,
        group="host",
    )
]
