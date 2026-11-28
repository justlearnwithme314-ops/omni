"""Optional Temporal Server / Temporal Cloud adapter with clean local fallback.

Lazily checks for the `temporalio` SDK (`is_temporal_sdk_available()`). When
`TEMPORAL_ADDRESS` (or `profile["durable"]["temporal"]["address"]`) is set and
`temporalio` is installed, `get_durable_backend()` returns a connected
`TemporalBackend`. Otherwise — or when connection fails with fallback enabled —
it cleanly falls back to `LocalDurableEngine`.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, TypeVar, Union

from .durable_engine import LocalDurableEngine

T = TypeVar("T")

DEFAULT_NAMESPACE = "default"
DEFAULT_TASK_QUEUE = "omni-durable"


def is_temporal_sdk_available() -> bool:
    """Return True iff the optional `temporalio` package can be imported."""
    try:
        return importlib.util.find_spec("temporalio") is not None
    except (ValueError, ImportError):
        return False


def get_temporal_config(profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read Temporal connection settings from environment variables and profile config."""
    prof = profile if isinstance(profile, dict) else {}
    durable_cfg = prof.get("durable") if isinstance(prof.get("durable"), dict) else {}
    t_cfg = durable_cfg.get("temporal") if isinstance(durable_cfg.get("temporal"), dict) else {}

    address = str(os.environ.get("TEMPORAL_ADDRESS") or t_cfg.get("address") or "").strip()
    namespace = str(os.environ.get("TEMPORAL_NAMESPACE") or t_cfg.get("namespace") or DEFAULT_NAMESPACE).strip() or DEFAULT_NAMESPACE
    task_queue = str(os.environ.get("TEMPORAL_TASK_QUEUE") or t_cfg.get("task_queue") or DEFAULT_TASK_QUEUE).strip() or DEFAULT_TASK_QUEUE
    api_key = os.environ.get("TEMPORAL_API_KEY") or t_cfg.get("api_key") or None
    tls_env = os.environ.get("TEMPORAL_TLS", "").strip().lower()
    tls = (tls_env in ("1", "true", "yes")) if tls_env else bool(t_cfg.get("tls", False))
    backend = str(os.environ.get("OMNI_DURABLE_BACKEND") or durable_cfg.get("backend") or "auto").strip().lower()
    return {
        "address": address,
        "namespace": namespace,
        "task_queue": task_queue,
        "api_key": api_key,
        "tls": tls,
        "backend": backend,
    }


def is_temporal_configured(profile: Optional[Dict[str, Any]] = None) -> bool:
    cfg = get_temporal_config(profile)
    return cfg["backend"] != "local" and bool(cfg["address"])


def _run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Execute an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class TemporalBackend:
    """Adapter around `temporalio.client.Client` matching LocalDurableEngine operations."""

    def __init__(
        self,
        address: str = "",
        namespace: str = DEFAULT_NAMESPACE,
        task_queue: str = DEFAULT_TASK_QUEUE,
        *,
        api_key: Optional[str] = None,
        tls: bool = False,
        client: Any = None,
    ):
        self.address = address
        self.namespace = namespace or DEFAULT_NAMESPACE
        self.task_queue = task_queue or DEFAULT_TASK_QUEUE
        self.api_key = api_key
        self.tls = bool(tls)
        self._client = client

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    def connect(self) -> Any:
        if self._client is not None:
            return self._client
        if not self.address:
            raise ValueError("TEMPORAL_ADDRESS is not configured")
        if not is_temporal_sdk_available():
            raise RuntimeError("temporalio SDK is not installed; install `temporalio` or fall back to LocalDurableEngine")
        from temporalio.client import Client  # type: ignore

        kwargs: Dict[str, Any] = {"namespace": self.namespace}
        if self.api_key:
            kwargs["api_key"] = self.api_key
            kwargs["tls"] = True if not self.tls else self.tls
        elif self.tls:
            kwargs["tls"] = True
        self._client = _run_sync(Client.connect(self.address, **kwargs))
        return self._client

    def close(self) -> None:
        self._client = None

    def start_workflow(
        self,
        workflow_id: str,
        initial_state: Any = None,
        *,
        workflow_type: str = "AgentWorkflow",
        task_queue: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        client = self.connect()
        tq = task_queue or self.task_queue
        args = [initial_state] if initial_state is not None else []
        handle = _run_sync(client.start_workflow(workflow_type, *args, id=workflow_id, task_queue=tq, **kwargs))
        return {
            "workflow_id": getattr(handle, "id", workflow_id),
            "run_id": getattr(handle, "result_run_id", None) or getattr(handle, "first_execution_run_id", None),
            "task_queue": tq,
            "namespace": self.namespace,
            "status": "RUNNING",
        }

    def signal_workflow(self, workflow_id: str, signal_name: str, payload: Any = None) -> Dict[str, Any]:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id)
        if payload is None:
            _run_sync(handle.signal(signal_name))
        else:
            _run_sync(handle.signal(signal_name, payload))
        return {"workflow_id": workflow_id, "signal_name": signal_name, "payload": payload}

    def send_signal(self, workflow_id: str, name: str, payload: Any = None) -> Dict[str, Any]:
        return self.signal_workflow(workflow_id, name, payload)

    def signal_with_start(
        self,
        workflow_id: str,
        start_fn_or_state: Any = None,
        signal_name: str = "",
        payload: Any = None,
        *,
        workflow_type: str = "AgentWorkflow",
        task_queue: Optional[str] = None,
    ) -> Dict[str, Any]:
        client = self.connect()
        tq = task_queue or self.task_queue
        init_state = start_fn_or_state(workflow_id) if callable(start_fn_or_state) else start_fn_or_state
        args = [init_state] if init_state is not None else []
        sig_args = [payload] if payload is not None else []
        handle = _run_sync(
            client.start_workflow(
                workflow_type,
                *args,
                id=workflow_id,
                task_queue=tq,
                start_signal=signal_name,
                start_signal_args=sig_args,
            )
        )
        return {
            "workflow_id": getattr(handle, "id", workflow_id),
            "run_id": getattr(handle, "result_run_id", None) or getattr(handle, "first_execution_run_id", None),
            "signal_name": signal_name,
            "payload": payload,
            "started": True,
        }

    def query_workflow(self, workflow_id: str, query_name: str, args: Any = None) -> Any:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id)
        if args is None:
            return _run_sync(handle.query(query_name))
        return _run_sync(handle.query(query_name, args))

    def update_workflow(
        self,
        workflow_id: str,
        update_name: str,
        payload: Any = None,
        update_id: Optional[str] = None,
    ) -> Any:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id)
        uid = update_id or str(uuid.uuid4())
        if payload is None:
            return _run_sync(handle.execute_update(update_name, id=uid))
        return _run_sync(handle.execute_update(update_name, payload, id=uid))

    def describe_workflow(self, workflow_id: str, run_id: Optional[str] = None) -> Dict[str, Any]:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id, run_id=run_id)
        desc = _run_sync(handle.describe())
        status = getattr(desc, "status", None)
        status_name = getattr(status, "name", str(status or "UNKNOWN"))
        return {
            "workflow_id": getattr(desc, "id", workflow_id),
            "run_id": getattr(desc, "run_id", run_id),
            "status": status_name,
            "workflow_type": getattr(desc, "workflow_type", None),
            "task_queue": getattr(desc, "task_queue", self.task_queue),
            "history_length": getattr(desc, "history_length", None),
        }

    def cancel_workflow(self, workflow_id: str, reason: str = "") -> Dict[str, Any]:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id)
        _run_sync(handle.cancel())
        return {"workflow_id": workflow_id, "status": "CANCEL_REQUESTED", "reason": reason}

    def terminate_workflow(self, workflow_id: str, reason: str = "terminated") -> Dict[str, Any]:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id)
        _run_sync(handle.terminate(reason))
        return {"workflow_id": workflow_id, "status": "TERMINATED", "reason": reason}

    def get_history(self, workflow_id: str, run_id: Optional[str] = None) -> List[Dict[str, Any]]:
        client = self.connect()
        handle = client.get_workflow_handle(workflow_id, run_id=run_id)
        hist = _run_sync(handle.fetch_history())
        events = getattr(hist, "events", hist) or []
        return [
            {
                "event_id": getattr(e, "event_id", idx + 1),
                "event_type": str(getattr(e, "event_type", "")),
                "workflow_id": workflow_id,
                "run_id": run_id or "",
            }
            for idx, e in enumerate(events)
        ]

    def schedule(
        self,
        schedule_id: str,
        spec: Any,
        workflow_type: str = "AgentWorkflow",
        *,
        arg: Any = None,
        overlap_policy: Optional[str] = None,
        timezone: Optional[str] = None,
        task_queue: Optional[str] = None,
    ) -> Dict[str, Any]:
        client = self.connect()
        tq = task_queue or self.task_queue
        if is_temporal_sdk_available():
            from temporalio.client import (  # type: ignore
                Schedule,
                ScheduleActionStartWorkflow,
                ScheduleIntervalSpec,
                ScheduleOverlapPolicy,
                SchedulePolicy,
                ScheduleSpec,
            )

            if isinstance(spec, (int, float)):
                sched_spec = ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=float(spec)))], time_zone_name=timezone)
            elif isinstance(spec, str):
                sched_spec = ScheduleSpec(cron_expressions=[spec], time_zone_name=timezone)
            else:
                sched_spec = spec

            pol = None
            if overlap_policy:
                pol = SchedulePolicy(overlap=getattr(ScheduleOverlapPolicy, overlap_policy.upper()))
            action = ScheduleActionStartWorkflow(
                workflow_type,
                *([arg] if arg is not None else []),
                id=f"{schedule_id}-run",
                task_queue=tq,
            )
            sched_obj = Schedule(action=action, spec=sched_spec, policy=pol) if pol else Schedule(action=action, spec=sched_spec)
        else:
            sched_obj = {
                "schedule_id": schedule_id,
                "spec": spec,
                "workflow_type": workflow_type,
                "arg": arg,
                "overlap_policy": overlap_policy,
                "timezone": timezone,
                "task_queue": tq,
            }
        handle = _run_sync(client.create_schedule(schedule_id, sched_obj))
        return {"schedule_id": getattr(handle, "id", schedule_id), "task_queue": tq, "namespace": self.namespace}

    create_schedule = schedule


def get_durable_backend(
    agent_dir: Union[str, Path],
    profile: Optional[Dict[str, Any]] = None,
    *,
    connect: bool = True,
    fallback_on_error: bool = True,
) -> Union[TemporalBackend, LocalDurableEngine]:
    """Return `TemporalBackend` when configured & installed, cleanly falling back to `LocalDurableEngine`."""
    cfg = get_temporal_config(profile)
    if cfg["backend"] == "local" or not cfg["address"] or not is_temporal_sdk_available():
        return LocalDurableEngine(agent_dir)

    backend = TemporalBackend(
        address=cfg["address"],
        namespace=cfg["namespace"],
        task_queue=cfg["task_queue"],
        api_key=cfg["api_key"],
        tls=cfg["tls"],
    )
    if connect:
        try:
            backend.connect()
        except Exception:
            if fallback_on_error:
                return LocalDurableEngine(agent_dir)
            raise
    return backend
