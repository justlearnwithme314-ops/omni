"""SQLite-backed Temporal-style durable execution engine (`durable_workflows.sqlite`).

Implements an append-only typed event history store, workflow run lifecycle,
retry policies, activity timeouts and heartbeats, targeted signals and
signal-with-start, read-only queries, validated/deduplicated updates, durable
timers, hierarchical cancellation scopes with `shielded()` compensation,
child workflows with `ParentClosePolicy`, `continue_as_new`, and deterministic
versioning (`patched()`).
"""
from __future__ import annotations

import copy
import inspect
import json
import random
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, TypeVar, Union

T = TypeVar("T")

EVENT_TYPES: Tuple[str, ...] = (
    "WorkflowExecutionStarted",
    "ActivityTaskScheduled",
    "ActivityTaskStarted",
    "ActivityTaskCompleted",
    "ActivityTaskFailed",
    "ActivityTaskTimedOut",
    "ActivityHeartbeat",
    "TimerStarted",
    "TimerFired",
    "TimerCanceled",
    "SignalReceived",
    "UpdateAccepted",
    "UpdateCompleted",
    "UpdateRejected",
    "ChildWorkflowStarted",
    "ChildWorkflowCompleted",
    "ContinueAsNew",
    "PatchMarker",
    "WorkflowExecutionCompleted",
    "WorkflowExecutionCanceled",
)

_EXTRA_EVENT_TYPES: Tuple[str, ...] = (
    "WorkflowExecutionFailed",
    "WorkflowExecutionTerminated",
)

ALL_EVENT_TYPES = frozenset(EVENT_TYPES + _EXTRA_EVENT_TYPES)
PARENT_CLOSE_POLICIES = ("TERMINATE", "ABANDON", "REQUEST_CANCEL")
TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELED", "TERMINATED", "CONTINUED_AS_NEW", "TIMED_OUT"})


class DurableEngineError(Exception):
    """Base error for durable workflow engine operations."""


class WorkflowNotFoundError(DurableEngineError, KeyError):
    """Raised when a workflow_id does not exist in the store."""


class WorkflowStateError(DurableEngineError, ValueError):
    """Raised when an operation is invalid for the workflow's current status."""


class UpdateRejectedError(DurableEngineError, ValueError):
    """Raised when a workflow update validator rejects an update."""


class ActivityTimeoutError(DurableEngineError, TimeoutError):
    """Raised when an activity violates a configured timeout."""

    def __init__(self, timeout_type: str, activity_id: str, elapsed: float, limit: float, message: str = ""):
        self.timeout_type = timeout_type
        self.activity_id = activity_id
        self.elapsed = elapsed
        self.limit = limit
        super().__init__(message or f"Activity '{activity_id}' timed out ({timeout_type}: {elapsed:.3f}s > {limit:.3f}s)")


class ActivityCancelledError(DurableEngineError, RuntimeError):
    """Raised when an activity or cancellation scope has been cancelled."""


@dataclass
class HistoryEvent:
    """Single immutable typed event in a workflow run's history."""

    event_id: int
    event_type: str
    workflow_id: str
    run_id: str
    timestamp: float
    attributes: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "workflow_id": self.workflow_id,
            "run_id": self.run_id,
            "timestamp": self.timestamp,
            "attributes": dict(self.attributes),
        }

    def __getitem__(self, key: str) -> Any:
        if key == "type":
            return self.event_type
        if hasattr(self, key) and key in ("event_id", "event_type", "workflow_id", "run_id", "timestamp", "attributes"):
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return key in ("event_id", "event_type", "workflow_id", "run_id", "timestamp", "attributes", "type")


def _normalize_idempotent_writes(value: Any) -> Union[bool, frozenset]:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return frozenset([value]) if value else False
    return frozenset(str(x) for x in value if str(x))


@dataclass
class RetryPolicy:
    """Temporal-compatible activity retry policy with exponential backoff, jitter and error filtering."""

    initial_interval: float = 0.5
    backoff_coefficient: float = 2.0
    maximum_interval: Optional[float] = None
    maximum_attempts: int = 3
    expiration_seconds: Optional[float] = None
    non_retryable_errors: Tuple[str, ...] = ()
    jitter: float = 0.0
    allow_idempotent_writes: Union[bool, Iterable[str]] = False

    def __post_init__(self) -> None:
        self.initial_interval = max(0.0, float(self.initial_interval))
        self.backoff_coefficient = max(1.0, float(self.backoff_coefficient))
        if self.maximum_interval is not None:
            self.maximum_interval = max(0.0, float(self.maximum_interval))
        self.maximum_attempts = max(0, int(self.maximum_attempts))
        if self.expiration_seconds is not None:
            self.expiration_seconds = max(0.0, float(self.expiration_seconds))
        normalized_errs: List[str] = []
        for item in (self.non_retryable_errors or ()):
            if isinstance(item, type):
                normalized_errs.append(item.__name__)
            elif item is not None:
                s = str(item).strip()
                if s:
                    normalized_errs.append(s)
        self.non_retryable_errors = tuple(normalized_errs)
        self.jitter = max(0.0, min(1.0, float(self.jitter)))
        self.allow_idempotent_writes = _normalize_idempotent_writes(self.allow_idempotent_writes)

    @classmethod
    def from_config(
        cls,
        cfg: Optional[Dict[str, Any]] = None,
        per_tool: Optional[Dict[str, Any]] = None,
    ) -> "RetryPolicy":
        """Build a RetryPolicy merging profile-level `durable` config and per-tool overrides."""
        opt = cfg if isinstance(cfg, dict) else {}
        tool_opt = per_tool if isinstance(per_tool, dict) else {}

        def pick(key: str, default: Any = None) -> Any:
            return tool_opt[key] if key in tool_opt else opt.get(key, default)

        if "maximum_attempts" in tool_opt:
            max_attempts = int(tool_opt["maximum_attempts"])
        elif "retries" in tool_opt:
            max_attempts = 1 + max(0, int(tool_opt["retries"]))
        elif "maximum_attempts" in opt:
            max_attempts = int(opt["maximum_attempts"])
        else:
            max_attempts = 1 + max(0, int(opt.get("retries", 2)))

        if "initial_interval" in tool_opt:
            initial = float(tool_opt["initial_interval"])
        elif "backoff" in tool_opt:
            initial = float(tool_opt["backoff"])
        elif "initial_interval" in opt:
            initial = float(opt["initial_interval"])
        else:
            initial = float(opt.get("backoff", 0.5))

        idemp: Any = opt.get("allow_idempotent_writes", opt.get("idempotent_tools", False))
        if tool_opt.get("idempotent") is True or tool_opt.get("allow_idempotent_writes") is True:
            idemp = True
        elif "allow_idempotent_writes" in tool_opt:
            idemp = tool_opt["allow_idempotent_writes"]

        return cls(
            initial_interval=initial,
            backoff_coefficient=float(pick("backoff_coefficient", 2.0)),
            maximum_interval=pick("maximum_interval", None),
            maximum_attempts=max_attempts,
            expiration_seconds=pick("expiration_seconds", None),
            non_retryable_errors=tuple(pick("non_retryable_errors", ()) or ()),
            jitter=float(pick("jitter", 0.0)),
            allow_idempotent_writes=idemp,
        )

    def is_tool_retryable(self, tool_name: str, read_only: bool) -> bool:
        if read_only:
            return True
        if self.allow_idempotent_writes is True:
            return True
        if isinstance(self.allow_idempotent_writes, (set, frozenset, list, tuple)):
            return tool_name in self.allow_idempotent_writes
        return False

    def is_non_retryable(self, error: Union[BaseException, str]) -> bool:
        if not self.non_retryable_errors:
            return False
        names: List[str] = []
        if isinstance(error, BaseException):
            for cls_ in type(error).__mro__:
                if cls_ not in (BaseException, Exception, object):
                    names.append(cls_.__name__)
            text = f"{type(error).__name__}: {error}"
        else:
            text = str(error)
        lowered = text.lower()
        for pat in self.non_retryable_errors:
            if pat in names or pat.lower() in lowered:
                return True
        return False

    def next_delay(self, attempt: int, rng: Optional[random.Random] = None) -> float:
        """Compute backoff delay after failed `attempt` (1-indexed)."""
        exp = max(0, int(attempt) - 1)
        delay = self.initial_interval * (self.backoff_coefficient ** exp)
        if self.maximum_interval is not None:
            delay = min(delay, self.maximum_interval)
        if self.jitter > 0.0 and delay > 0.0:
            r = rng or random
            low = max(0.0, 1.0 - self.jitter)
            high = 1.0 + self.jitter
            delay *= r.uniform(low, high)
            if self.maximum_interval is not None:
                delay = min(delay, self.maximum_interval)
        return max(0.0, delay)

    def should_retry(
        self,
        attempt: int,
        error: Union[BaseException, str],
        elapsed_seconds: float = 0.0,
        is_transient: Optional[Callable[[str], bool]] = None,
    ) -> bool:
        if self.maximum_attempts > 0 and attempt >= self.maximum_attempts:
            return False
        if self.is_non_retryable(error):
            return False
        if is_transient is not None:
            msg = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
            if not is_transient(msg):
                return False
        if self.expiration_seconds is not None and elapsed_seconds >= self.expiration_seconds:
            return False
        return True

    def execute(
        self,
        fn: Callable[[], T],
        *,
        is_transient: Optional[Callable[[str], bool]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.time,
        rng: Optional[random.Random] = None,
    ) -> T:
        """Execute `fn` synchronously with configured retry policy."""
        start = now_fn()
        attempt = 0
        while True:
            attempt += 1
            try:
                return fn()
            except Exception as err:
                elapsed = now_fn() - start
                if not self.should_retry(attempt, err, elapsed_seconds=elapsed, is_transient=is_transient):
                    raise
                delay = self.next_delay(attempt, rng=rng)
                if self.expiration_seconds is not None:
                    remaining = self.expiration_seconds - (now_fn() - start)
                    if remaining <= 0.0:
                        raise
                    delay = min(delay, remaining)
                if delay > 0.0:
                    sleep_fn(delay)


@dataclass
class ActivityTimeoutConfig:
    """Timeout configuration for durable activity execution."""

    schedule_to_start: Optional[float] = None
    start_to_close: Optional[float] = None
    schedule_to_close: Optional[float] = None
    heartbeat_timeout: Optional[float] = None

    def __post_init__(self) -> None:
        for name in ("schedule_to_start", "start_to_close", "schedule_to_close", "heartbeat_timeout"):
            val = getattr(self, name)
            if val is not None:
                fval = float(val)
                if fval <= 0.0:
                    raise ValueError(f"{name} must be > 0, got {val}")
                setattr(self, name, fval)


_SCOPE_LOCAL = threading.local()


def _scope_stack() -> List["CancellationScope"]:
    stack = getattr(_SCOPE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _SCOPE_LOCAL.stack = stack
    return stack


def current_cancellation_scope() -> Optional["CancellationScope"]:
    """Return the innermost active CancellationScope on the current thread, if any."""
    stack = _scope_stack()
    return stack[-1] if stack else None


class CancellationScope:
    """Hierarchical cancellation scope supporting independent child cancellation and shielded blocks."""

    def __init__(self, parent: Optional["CancellationScope"] = None, shielded: bool = False, name: str = ""):
        if parent is None:
            stack = _scope_stack()
            if stack:
                parent = stack[-1]
        self.parent = parent
        self.shielded = bool(shielded)
        self.name = name
        self._lock = threading.RLock()
        self._cancelled = False
        self.cancel_reason: Optional[str] = None
        self._cancel_event = threading.Event()
        self._callbacks: List[Callable[[], None]] = []

    def __enter__(self) -> "CancellationScope":
        _scope_stack().append(self)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        stack = _scope_stack()
        if stack and stack[-1] is self:
            stack.pop()
        elif self in stack:
            stack.remove(self)
        return False

    def cancel(self, reason: str = "canceled") -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self.cancel_reason = reason
            self._cancel_event.set()
            callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass

    def is_cancelled(self) -> bool:
        with self._lock:
            if self._cancelled:
                return True
            if self.shielded:
                return False
            parent = self.parent
        return parent.is_cancelled() if parent is not None else False

    def has_shielded_ancestor(self) -> bool:
        cur: Optional[CancellationScope] = self
        while cur is not None:
            with cur._lock:
                if cur._cancelled:
                    return False
                if cur.shielded:
                    return True
                cur = cur.parent
        return False

    def check(self) -> None:
        if self.is_cancelled():
            raise ActivityCancelledError(self.cancel_reason or "CancellationScope cancelled")

    def on_cancel(self, cb: Callable[[], None]) -> None:
        call_now = False
        with self._lock:
            if self.is_cancelled():
                call_now = True
            else:
                self._callbacks.append(cb)
        if call_now:
            cb()

    def create_child(self, shielded: bool = False, name: str = "") -> "CancellationScope":
        return CancellationScope(parent=self, shielded=shielded, name=name)

    def run_shielded(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        with CancellationScope(parent=self, shielded=True, name="shielded"):
            return fn(*args, **kwargs)


def shielded(
    fn: Optional[Callable[..., T]] = None,
    *args: Any,
    parent: Optional[CancellationScope] = None,
    **kwargs: Any,
) -> Union[CancellationScope, T]:
    """Run a cleanup/compensation block immune to parent cancellation.

    Can be used either as a context manager (`with shielded(): ...`) or directly
    with a callable (`shielded(cleanup_fn, *args, **kwargs)`).
    """
    scope = CancellationScope(parent=parent, shielded=True, name="shielded")
    if fn is None:
        return scope
    with scope:
        return fn(*args, **kwargs)


@dataclass
class ActivityContext:
    """Execution context passed to durable activities for heartbeats, cancellation and timeouts."""

    workflow_id: str
    run_id: str
    activity_id: str
    activity_type: str
    attempt: int = 1
    scheduled_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    last_heartbeat_at: Optional[float] = None
    details: Any = None
    timeouts: Optional[ActivityTimeoutConfig] = None
    cancellation_scope: Optional[CancellationScope] = None
    engine: Optional["LocalDurableEngine"] = None
    heartbeats: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def heartbeat_details(self) -> Any:
        return self.details

    @heartbeat_details.setter
    def heartbeat_details(self, value: Any) -> None:
        self.details = value

    def record_heartbeat(self, details: Any = None, *, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        self.last_heartbeat_at = ts
        self.details = details
        checkpoint = {"timestamp": ts, "details": copy.deepcopy(details), "attempt": self.attempt}
        self.heartbeats.append(checkpoint)
        if self.engine is not None:
            self.engine.record_heartbeat(self.workflow_id, self.activity_id, details, now=ts)
        return checkpoint

    def is_cancelled(self) -> bool:
        scope = self.cancellation_scope or current_cancellation_scope()
        if scope is not None:
            if scope.is_cancelled():
                return True
            if scope.has_shielded_ancestor():
                return False
        if self.engine is not None:
            return self.engine.is_cancel_requested(self.workflow_id)
        return False

    def check_timeouts(self, now: Optional[float] = None, *, raise_on_timeout: bool = True) -> Optional[str]:
        if self.timeouts is None:
            return None
        ts = time.time() if now is None else float(now)
        t = self.timeouts
        if t.schedule_to_start is not None:
            start_ref = self.started_at if self.started_at is not None else ts
            elapsed = start_ref - self.scheduled_at
            if elapsed > t.schedule_to_start:
                if raise_on_timeout:
                    raise ActivityTimeoutError("SCHEDULE_TO_START", self.activity_id, elapsed, t.schedule_to_start)
                return "SCHEDULE_TO_START"
        if t.schedule_to_close is not None:
            elapsed = ts - self.scheduled_at
            if elapsed > t.schedule_to_close:
                if raise_on_timeout:
                    raise ActivityTimeoutError("SCHEDULE_TO_CLOSE", self.activity_id, elapsed, t.schedule_to_close)
                return "SCHEDULE_TO_CLOSE"
        if t.start_to_close is not None and self.started_at is not None:
            elapsed = ts - self.started_at
            if elapsed > t.start_to_close:
                if raise_on_timeout:
                    raise ActivityTimeoutError("START_TO_CLOSE", self.activity_id, elapsed, t.start_to_close)
                return "START_TO_CLOSE"
        if t.heartbeat_timeout is not None and self.started_at is not None:
            hb_ref = self.last_heartbeat_at if self.last_heartbeat_at is not None else self.started_at
            elapsed = ts - hb_ref
            if elapsed > t.heartbeat_timeout:
                if raise_on_timeout:
                    raise ActivityTimeoutError("HEARTBEAT", self.activity_id, elapsed, t.heartbeat_timeout)
                return "HEARTBEAT"
        return None


def _call_with_arity(fn: Callable[..., Any], *candidates: Any) -> Any:
    """Invoke `fn` passing only as many positional args as its signature accepts."""
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_varargs:
        return fn(*candidates)
    pos = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    return fn(*candidates[: len(pos)])


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _json_loads(raw: Optional[str], default: Any = None) -> Any:
    if raw is None or raw == "":
        return copy.deepcopy(default)
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return copy.deepcopy(default)


class LocalDurableEngine:
    """SQLite-backed durable workflow execution engine with WAL mode."""

    def __init__(self, agent_dir: Union[str, Path], db_path: Optional[Union[str, Path]] = None):
        self.agent_dir = Path(agent_dir)
        self.db_path = Path(db_path) if db_path is not None else self.agent_dir / "durable_workflows.sqlite"
        self._lock = threading.RLock()
        self._queries: Dict[str, Callable[..., Any]] = {}
        self._updates: Dict[str, Tuple[Optional[Callable[..., Any]], Callable[..., Any]]] = {}
        self._schema_ready = False

    def close(self) -> None:
        """No-op cleanup hook; connections are closed after every operation to avoid OS file locks."""
        return None

    @contextmanager
    def _conn(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA foreign_keys=ON")
                if not self._schema_ready:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    self._init_schema(conn)
                    self._schema_ready = True
                if not readonly:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if not readonly:
                    conn.execute("COMMIT")
            except Exception:
                if not readonly:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workflow_runs (
                run_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                first_run_id TEXT NOT NULL,
                continued_from_run_id TEXT,
                parent_workflow_id TEXT,
                parent_run_id TEXT,
                parent_close_policy TEXT,
                workflow_type TEXT NOT NULL DEFAULT 'agent_session',
                status TEXT NOT NULL,
                state_json TEXT NOT NULL DEFAULT '{}',
                version_patches TEXT NOT NULL DEFAULT '[]',
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                cancel_reason TEXT,
                result_json TEXT,
                error_json TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_wf_runs_wf_id ON workflow_runs(workflow_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_wf_runs_parent ON workflow_runs(parent_workflow_id, status);

            CREATE TABLE IF NOT EXISTS workflow_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                event_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                timestamp REAL NOT NULL,
                attributes_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(run_id, event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wf_events_wf ON workflow_events(workflow_id, id);
            CREATE INDEX IF NOT EXISTS idx_wf_events_run ON workflow_events(run_id, event_id);

            CREATE TABLE IF NOT EXISTS workflow_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL,
                run_id TEXT,
                signal_name TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                received_at REAL NOT NULL,
                consumed_at REAL,
                consumed_by_run_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_wf_signals_wf ON workflow_signals(workflow_id, consumed_at, id);

            CREATE TABLE IF NOT EXISTS workflow_updates (
                workflow_id TEXT NOT NULL,
                update_id TEXT NOT NULL,
                update_name TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                created_at REAL NOT NULL,
                completed_at REAL,
                PRIMARY KEY (workflow_id, update_id)
            );

            CREATE TABLE IF NOT EXISTS workflow_timers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workflow_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                timer_id TEXT NOT NULL,
                fire_at REAL NOT NULL,
                delay_seconds REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                fired_at REAL,
                canceled_at REAL,
                UNIQUE(run_id, timer_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wf_timers_due ON workflow_timers(status, fire_at);

            CREATE TABLE IF NOT EXISTS activity_tasks (
                activity_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                activity_type TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 1,
                scheduled_at REAL NOT NULL,
                started_at REAL,
                completed_at REAL,
                last_heartbeat_at REAL,
                heartbeat_details_json TEXT,
                result_json TEXT,
                error_text TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_activity_wf ON activity_tasks(workflow_id, run_id);
            """
        )

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "workflow_id": row["workflow_id"],
            "run_id": row["run_id"],
            "first_run_id": row["first_run_id"],
            "continued_from_run_id": row["continued_from_run_id"],
            "parent_workflow_id": row["parent_workflow_id"],
            "parent_run_id": row["parent_run_id"],
            "parent_close_policy": row["parent_close_policy"],
            "workflow_type": row["workflow_type"],
            "status": row["status"],
            "state": _json_loads(row["state_json"], {}),
            "version_patches": _json_loads(row["version_patches"], []),
            "cancel_requested": bool(row["cancel_requested"]),
            "cancel_reason": row["cancel_reason"],
            "result": _json_loads(row["result_json"], None),
            "error": _json_loads(row["error_json"], None),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def _get_run_row(self, conn: sqlite3.Connection, workflow_id: str, run_id: Optional[str] = None) -> sqlite3.Row:
        if run_id is not None:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ? AND run_id = ?",
                (workflow_id, run_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ? ORDER BY rowid DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
        if row is None:
            raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
        return row

    def _append_event_tx(
        self,
        conn: sqlite3.Connection,
        workflow_id: str,
        run_id: str,
        event_type: str,
        attributes: Optional[Dict[str, Any]] = None,
        timestamp: Optional[float] = None,
    ) -> HistoryEvent:
        if event_type not in ALL_EVENT_TYPES:
            raise ValueError(f"Unknown workflow event type: {event_type}")
        ts = time.time() if timestamp is None else float(timestamp)
        attrs = dict(attributes or {})
        nxt = conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) + 1 FROM workflow_events WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO workflow_events (workflow_id, run_id, event_id, event_type, timestamp, attributes_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (workflow_id, run_id, int(nxt), event_type, ts, _json_dumps(attrs)),
        )
        return HistoryEvent(
            event_id=int(nxt),
            event_type=event_type,
            workflow_id=workflow_id,
            run_id=run_id,
            timestamp=ts,
            attributes=attrs,
        )

    # ---------------------------------------------------------------------------------- workflow lifecycle
    def start_workflow(
        self,
        workflow_id: str,
        initial_state: Optional[Dict[str, Any]] = None,
        *,
        workflow_type: str = "agent_session",
        run_id: Optional[str] = None,
        parent_workflow_id: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        parent_close_policy: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        state = dict(initial_state or {})
        if parent_close_policy is not None and parent_close_policy not in PARENT_CLOSE_POLICIES:
            raise ValueError(f"Invalid parent_close_policy '{parent_close_policy}'; expected one of {PARENT_CLOSE_POLICIES}")
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT run_id, first_run_id FROM workflow_runs WHERE workflow_id = ? AND status = 'RUNNING' ORDER BY rowid DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
            if existing is not None:
                raise WorkflowStateError(f"Workflow '{workflow_id}' already has a RUNNING execution ({existing['run_id']})")
            rid = run_id or str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, workflow_id, first_run_id, continued_from_run_id,
                    parent_workflow_id, parent_run_id, parent_close_policy,
                    workflow_type, status, state_json, version_patches,
                    cancel_requested, created_at, updated_at
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 'RUNNING', ?, '[]', 0, ?, ?)
                """,
                (rid, workflow_id, rid, parent_workflow_id, parent_run_id, parent_close_policy, workflow_type, _json_dumps(state), ts, ts),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "WorkflowExecutionStarted",
                {
                    "workflow_type": workflow_type,
                    "initial_state": state,
                    "parent_workflow_id": parent_workflow_id,
                    "parent_close_policy": parent_close_policy,
                },
                timestamp=ts,
            )
            row = self._get_run_row(conn, workflow_id, rid)
            return self._row_to_run(row)

    def ensure_workflow(
        self,
        workflow_id: str,
        initial_state: Optional[Dict[str, Any]] = None,
        *,
        workflow_type: str = "agent_session",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._conn(readonly=True) as conn:
            row = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ? AND status = 'RUNNING' ORDER BY rowid DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
            if row is not None:
                return self._row_to_run(row)
        return self.start_workflow(workflow_id, initial_state=initial_state, workflow_type=workflow_type, now=now)

    def describe_workflow(self, workflow_id: str, run_id: Optional[str] = None) -> Dict[str, Any]:
        with self._conn(readonly=True) as conn:
            row = self._get_run_row(conn, workflow_id, run_id)
            run = self._row_to_run(row)
            run["history_length"] = int(
                conn.execute("SELECT COUNT(*) FROM workflow_events WHERE run_id = ?", (run["run_id"],)).fetchone()[0]
            )
            run["pending_signals"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM workflow_signals WHERE workflow_id = ? AND consumed_at IS NULL",
                    (workflow_id,),
                ).fetchone()[0]
            )
            run["pending_timers"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM workflow_timers WHERE workflow_id = ? AND status = 'PENDING'",
                    (workflow_id,),
                ).fetchone()[0]
            )
            return run

    def list_workflows(
        self,
        *,
        status: Optional[str] = None,
        parent_workflow_id: Optional[str] = None,
        latest_only: bool = True,
    ) -> List[Dict[str, Any]]:
        with self._conn(readonly=True) as conn:
            if latest_only:
                sql = (
                    "SELECT w.* FROM workflow_runs w "
                    "INNER JOIN (SELECT workflow_id, MAX(rowid) AS max_rid FROM workflow_runs GROUP BY workflow_id) latest "
                    "ON w.rowid = latest.max_rid WHERE 1=1"
                )
            else:
                sql = "SELECT w.* FROM workflow_runs w WHERE 1=1"
            params: List[Any] = []
            if status is not None:
                sql += " AND w.status = ?"
                params.append(status)
            if parent_workflow_id is not None:
                sql += " AND w.parent_workflow_id = ?"
                params.append(parent_workflow_id)
            sql += " ORDER BY w.created_at DESC, w.rowid DESC"
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_run(r) for r in rows]

    def get_state(self, workflow_id: str, run_id: Optional[str] = None) -> Dict[str, Any]:
        with self._conn(readonly=True) as conn:
            row = self._get_run_row(conn, workflow_id, run_id)
            return _json_loads(row["state_json"], {})

    def update_state(self, workflow_id: str, patch_or_state: Dict[str, Any], *, replace: bool = False) -> Dict[str, Any]:
        ts = time.time()
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            state = dict(patch_or_state) if replace else {**_json_loads(row["state_json"], {}), **patch_or_state}
            conn.execute(
                "UPDATE workflow_runs SET state_json = ?, updated_at = ? WHERE run_id = ?",
                (_json_dumps(state), ts, row["run_id"]),
            )
            return state

    def is_cancel_requested(self, workflow_id: str) -> bool:
        with self._conn(readonly=True) as conn:
            row = conn.execute(
                "SELECT cancel_requested, status FROM workflow_runs WHERE workflow_id = ? ORDER BY rowid DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
            if row is None:
                return False
            return bool(row["cancel_requested"]) or row["status"] in ("CANCELED", "TERMINATED")

    def _close_workflow_tx(
        self,
        conn: sqlite3.Connection,
        workflow_id: str,
        status: str,
        event_type: str,
        attributes: Dict[str, Any],
        *,
        result: Any = None,
        error: Any = None,
        cancel_reason: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        row = self._get_run_row(conn, workflow_id)
        if row["status"] != "RUNNING":
            raise WorkflowStateError(f"Workflow '{workflow_id}' is not RUNNING (status={row['status']})")
        rid = row["run_id"]
        conn.execute(
            """
            UPDATE workflow_runs
            SET status = ?, result_json = ?, error_json = ?,
                cancel_requested = CASE WHEN ? IN ('CANCELED', 'TERMINATED') THEN 1 ELSE cancel_requested END,
                cancel_reason = COALESCE(?, cancel_reason),
                updated_at = ?, completed_at = ?
            WHERE run_id = ?
            """,
            (
                status,
                _json_dumps(result) if result is not None else None,
                _json_dumps(error) if error is not None else None,
                status,
                cancel_reason,
                ts,
                ts,
                rid,
            ),
        )
        self._append_event_tx(conn, workflow_id, rid, event_type, attributes, timestamp=ts)
        # Cancel pending timers owned by the closed run
        pending_timers = conn.execute(
            "SELECT timer_id FROM workflow_timers WHERE run_id = ? AND status = 'PENDING'",
            (rid,),
        ).fetchall()
        for t in pending_timers:
            conn.execute(
                "UPDATE workflow_timers SET status = 'CANCELED', canceled_at = ? WHERE run_id = ? AND timer_id = ?",
                (ts, rid, t["timer_id"]),
            )
            self._append_event_tx(conn, workflow_id, rid, "TimerCanceled", {"timer_id": t["timer_id"], "reason": status.lower()}, timestamp=ts)
        # Notify parent workflow on child completion/closure
        if row["parent_workflow_id"]:
            parent = conn.execute(
                "SELECT run_id, status FROM workflow_runs WHERE workflow_id = ? ORDER BY rowid DESC LIMIT 1",
                (row["parent_workflow_id"],),
            ).fetchone()
            if parent is not None and parent["status"] == "RUNNING":
                self._append_event_tx(
                    conn,
                    row["parent_workflow_id"],
                    parent["run_id"],
                    "ChildWorkflowCompleted",
                    {"child_workflow_id": workflow_id, "child_run_id": rid, "status": status, "result": result, "error": error},
                    timestamp=ts,
                )
        self._cascade_parent_close_tx(conn, workflow_id, ts)
        return self._row_to_run(self._get_run_row(conn, workflow_id, rid))

    def _cascade_parent_close_tx(self, conn: sqlite3.Connection, parent_workflow_id: str, ts: float) -> None:
        children = conn.execute(
            "SELECT * FROM workflow_runs WHERE parent_workflow_id = ? AND status = 'RUNNING'",
            (parent_workflow_id,),
        ).fetchall()
        for child in children:
            policy = child["parent_close_policy"] or "TERMINATE"
            cid = child["workflow_id"]
            crid = child["run_id"]
            if policy == "ABANDON":
                continue
            if policy == "REQUEST_CANCEL":
                conn.execute(
                    "UPDATE workflow_runs SET cancel_requested = 1, cancel_reason = ?, updated_at = ? WHERE run_id = ?",
                    ("parent_closed:REQUEST_CANCEL", ts, crid),
                )
                self._append_event_tx(
                    conn,
                    cid,
                    crid,
                    "SignalReceived",
                    {"signal_name": "__cancel_requested__", "reason": "parent_closed:REQUEST_CANCEL"},
                    timestamp=ts,
                )
            elif policy == "TERMINATE":
                self._close_workflow_tx(
                    conn,
                    cid,
                    "TERMINATED",
                    "WorkflowExecutionTerminated",
                    {"reason": "parent_closed:TERMINATE", "parent_workflow_id": parent_workflow_id},
                    cancel_reason="parent_closed:TERMINATE",
                    now=ts,
                )

    def complete_workflow(self, workflow_id: str, result: Any = None, *, now: Optional[float] = None) -> Dict[str, Any]:
        with self._conn() as conn:
            return self._close_workflow_tx(
                conn, workflow_id, "COMPLETED", "WorkflowExecutionCompleted", {"result": result}, result=result, now=now
            )

    def fail_workflow(self, workflow_id: str, error: Any, *, now: Optional[float] = None) -> Dict[str, Any]:
        err_val = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else error
        with self._conn() as conn:
            return self._close_workflow_tx(
                conn, workflow_id, "FAILED", "WorkflowExecutionFailed", {"error": err_val}, error=err_val, now=now
            )

    def cancel_workflow(self, workflow_id: str, reason: str = "canceled", *, now: Optional[float] = None) -> Dict[str, Any]:
        with self._conn() as conn:
            return self._close_workflow_tx(
                conn,
                workflow_id,
                "CANCELED",
                "WorkflowExecutionCanceled",
                {"reason": reason},
                cancel_reason=reason,
                now=now,
            )

    def terminate_workflow(self, workflow_id: str, reason: str = "terminated", *, now: Optional[float] = None) -> Dict[str, Any]:
        with self._conn() as conn:
            return self._close_workflow_tx(
                conn,
                workflow_id,
                "TERMINATED",
                "WorkflowExecutionTerminated",
                {"reason": reason},
                cancel_reason=reason,
                now=now,
            )

    # ---------------------------------------------------------------------------------- event history
    def record_event(
        self,
        workflow_id: str,
        event_type: str,
        attributes: Optional[Dict[str, Any]] = None,
        *,
        run_id: Optional[str] = None,
        timestamp: Optional[float] = None,
    ) -> HistoryEvent:
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id, run_id)
            return self._append_event_tx(conn, workflow_id, row["run_id"], event_type, attributes, timestamp=timestamp)

    def get_history(
        self,
        workflow_id: str,
        *,
        run_id: Optional[str] = None,
        all_runs: bool = False,
        event_types: Optional[Iterable[str]] = None,
    ) -> List[HistoryEvent]:
        with self._conn(readonly=True) as conn:
            if all_runs:
                sql = "SELECT * FROM workflow_events WHERE workflow_id = ?"
                params: List[Any] = [workflow_id]
                exists = conn.execute("SELECT 1 FROM workflow_runs WHERE workflow_id = ? LIMIT 1", (workflow_id,)).fetchone()
                if exists is None:
                    raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found")
            else:
                row = self._get_run_row(conn, workflow_id, run_id)
                sql = "SELECT * FROM workflow_events WHERE run_id = ?"
                params = [row["run_id"]]
            if event_types is not None:
                types = list(event_types)
                if not types:
                    return []
                sql += f" AND event_type IN ({','.join('?' for _ in types)})"
                params.extend(types)
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, params).fetchall()
            return [
                HistoryEvent(
                    event_id=int(r["event_id"]),
                    event_type=r["event_type"],
                    workflow_id=r["workflow_id"],
                    run_id=r["run_id"],
                    timestamp=float(r["timestamp"]),
                    attributes=_json_loads(r["attributes_json"], {}),
                )
                for r in rows
            ]

    # ---------------------------------------------------------------------------------- activities
    def schedule_activity(
        self,
        workflow_id: str,
        activity_type: str,
        *,
        activity_id: Optional[str] = None,
        args: Any = None,
        attempt: int = 1,
        timeouts: Optional[ActivityTimeoutConfig] = None,
        scope: Optional[CancellationScope] = None,
        now: Optional[float] = None,
    ) -> ActivityContext:
        ts = time.time() if now is None else float(now)
        aid = activity_id or uuid.uuid4().hex[:12]
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{aid}"
            conn.execute(
                """
                INSERT OR REPLACE INTO activity_tasks (
                    activity_id, workflow_id, run_id, activity_type, status, attempt, scheduled_at
                ) VALUES (?, ?, ?, ?, 'SCHEDULED', ?, ?)
                """,
                (task_key, workflow_id, rid, activity_type, int(attempt), ts),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "ActivityTaskScheduled",
                {"activity_id": aid, "activity_type": activity_type, "attempt": int(attempt), "args": args},
                timestamp=ts,
            )
        return ActivityContext(
            workflow_id=workflow_id,
            run_id=rid,
            activity_id=aid,
            activity_type=activity_type,
            attempt=int(attempt),
            scheduled_at=ts,
            timeouts=timeouts,
            cancellation_scope=scope,
            engine=self,
        )

    def start_activity(
        self,
        workflow_id: str,
        activity_id: str,
        *,
        attempt: Optional[int] = None,
        timeouts: Optional[ActivityTimeoutConfig] = None,
        scope: Optional[CancellationScope] = None,
        now: Optional[float] = None,
    ) -> ActivityContext:
        ts = time.time() if now is None else float(now)
        timeout_err: Optional[ActivityTimeoutError] = None
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{activity_id}"
            task = conn.execute("SELECT * FROM activity_tasks WHERE activity_id = ?", (task_key,)).fetchone()
            if task is None:
                raise KeyError(f"Scheduled activity '{activity_id}' not found on workflow '{workflow_id}'")
            att = int(attempt if attempt is not None else task["attempt"])
            if timeouts and timeouts.schedule_to_start is not None:
                elapsed = ts - float(task["scheduled_at"])
                if elapsed > timeouts.schedule_to_start:
                    conn.execute(
                        "UPDATE activity_tasks SET status = 'TIMED_OUT', completed_at = ?, error_text = ? WHERE activity_id = ?",
                        (ts, "SCHEDULE_TO_START", task_key),
                    )
                    self._append_event_tx(
                        conn,
                        workflow_id,
                        rid,
                        "ActivityTaskTimedOut",
                        {"activity_id": activity_id, "timeout_type": "SCHEDULE_TO_START", "attempt": att},
                        timestamp=ts,
                    )
                    timeout_err = ActivityTimeoutError("SCHEDULE_TO_START", activity_id, elapsed, timeouts.schedule_to_start)
            if timeout_err is None:
                conn.execute(
                    "UPDATE activity_tasks SET status = 'STARTED', attempt = ?, started_at = ? WHERE activity_id = ?",
                    (att, ts, task_key),
                )
                self._append_event_tx(
                    conn,
                    workflow_id,
                    rid,
                    "ActivityTaskStarted",
                    {"activity_id": activity_id, "activity_type": task["activity_type"], "attempt": att},
                    timestamp=ts,
                )
        if timeout_err is not None:
            raise timeout_err
        return ActivityContext(
            workflow_id=workflow_id,
            run_id=rid,
            activity_id=activity_id,
            activity_type=task["activity_type"],
            attempt=att,
            scheduled_at=float(task["scheduled_at"]),
            started_at=ts,
            timeouts=timeouts,
            cancellation_scope=scope,
            engine=self,
        )

    def record_heartbeat(
        self,
        workflow_id: str,
        activity_id: str,
        details: Any = None,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{activity_id}"
            conn.execute(
                "UPDATE activity_tasks SET last_heartbeat_at = ?, heartbeat_details_json = ? WHERE activity_id = ?",
                (ts, _json_dumps(details), task_key),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "ActivityHeartbeat",
                {"activity_id": activity_id, "details": details},
                timestamp=ts,
            )
        return {"workflow_id": workflow_id, "run_id": rid, "activity_id": activity_id, "timestamp": ts, "details": details}

    def complete_activity(
        self,
        workflow_id: str,
        activity_id: str,
        result: Any = None,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{activity_id}"
            conn.execute(
                "UPDATE activity_tasks SET status = 'COMPLETED', completed_at = ?, result_json = ? WHERE activity_id = ?",
                (ts, _json_dumps(result), task_key),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "ActivityTaskCompleted",
                {"activity_id": activity_id, "result": result},
                timestamp=ts,
            )
        return {"workflow_id": workflow_id, "run_id": rid, "activity_id": activity_id, "status": "COMPLETED", "result": result}

    def fail_activity(
        self,
        workflow_id: str,
        activity_id: str,
        error: Any,
        *,
        attempt: Optional[int] = None,
        retryable: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        err_text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{activity_id}"
            conn.execute(
                "UPDATE activity_tasks SET status = 'FAILED', completed_at = ?, error_text = ? WHERE activity_id = ?",
                (ts, err_text, task_key),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "ActivityTaskFailed",
                {"activity_id": activity_id, "error": err_text, "attempt": attempt, "retryable": bool(retryable)},
                timestamp=ts,
            )
        return {"workflow_id": workflow_id, "run_id": rid, "activity_id": activity_id, "status": "FAILED", "error": err_text}

    def timeout_activity(
        self,
        workflow_id: str,
        activity_id: str,
        timeout_type: str,
        *,
        elapsed: Optional[float] = None,
        limit: Optional[float] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            task_key = f"{rid}:{activity_id}"
            conn.execute(
                "UPDATE activity_tasks SET status = 'TIMED_OUT', completed_at = ?, error_text = ? WHERE activity_id = ?",
                (ts, timeout_type, task_key),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "ActivityTaskTimedOut",
                {"activity_id": activity_id, "timeout_type": timeout_type, "elapsed": elapsed, "limit": limit},
                timestamp=ts,
            )
        return {"workflow_id": workflow_id, "run_id": rid, "activity_id": activity_id, "status": "TIMED_OUT", "timeout_type": timeout_type}

    def execute_activity(
        self,
        workflow_id: str,
        activity_type: str,
        fn: Callable[..., T],
        *,
        activity_id: Optional[str] = None,
        args: Any = None,
        retry_policy: Optional[RetryPolicy] = None,
        timeouts: Optional[ActivityTimeoutConfig] = None,
        scope: Optional[CancellationScope] = None,
        is_transient: Optional[Callable[[str], bool]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.time,
        rng: Optional[random.Random] = None,
    ) -> T:
        """Schedule, run, heartbeat, enforce timeouts/cancellation, and retry a durable activity."""
        aid = activity_id or uuid.uuid4().hex[:12]
        policy = retry_policy or RetryPolicy(maximum_attempts=1)
        first_scheduled = now_fn()
        ctx = self.schedule_activity(
            workflow_id, activity_type, activity_id=aid, args=args, attempt=1, timeouts=timeouts, scope=scope, now=first_scheduled
        )
        attempt = 0
        while True:
            attempt += 1
            if ctx.is_cancelled():
                raise ActivityCancelledError(f"Activity '{aid}' cancelled before attempt {attempt}")
            ctx = self.start_activity(workflow_id, aid, attempt=attempt, timeouts=timeouts, scope=scope, now=now_fn())
            ctx.scheduled_at = first_scheduled
            try:
                ctx.check_timeouts(now_fn())
                res = _call_with_arity(fn, ctx)
                ctx.check_timeouts(now_fn())
                if ctx.is_cancelled():
                    raise ActivityCancelledError(f"Activity '{aid}' cancelled during execution")
                self.complete_activity(workflow_id, aid, res, now=now_fn())
                return res
            except ActivityTimeoutError as err:
                self.timeout_activity(workflow_id, aid, err.timeout_type, elapsed=err.elapsed, limit=err.limit, now=now_fn())
                raise
            except ActivityCancelledError:
                self.fail_activity(workflow_id, aid, "cancelled", attempt=attempt, retryable=False, now=now_fn())
                raise
            except Exception as err:
                elapsed = now_fn() - first_scheduled
                can_retry = policy.should_retry(attempt, err, elapsed_seconds=elapsed, is_transient=is_transient)
                self.fail_activity(workflow_id, aid, err, attempt=attempt, retryable=can_retry, now=now_fn())
                if not can_retry:
                    raise
                delay = policy.next_delay(attempt, rng=rng)
                if policy.expiration_seconds is not None:
                    remaining = policy.expiration_seconds - (now_fn() - first_scheduled)
                    if remaining <= 0.0:
                        raise
                    delay = min(delay, remaining)
                if delay > 0.0:
                    sleep_fn(delay)

    # ---------------------------------------------------------------------------------- signals
    def send_signal(
        self,
        workflow_id: str,
        name: str,
        payload: Any = None,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        sig_name = str(name).strip()
        if not sig_name:
            raise ValueError("Signal name cannot be empty")
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            if row["status"] != "RUNNING":
                raise WorkflowStateError(f"Cannot signal workflow '{workflow_id}' with status={row['status']}")
            rid = row["run_id"]
            cur = conn.execute(
                "INSERT INTO workflow_signals (workflow_id, run_id, signal_name, payload_json, received_at) VALUES (?, ?, ?, ?, ?)",
                (workflow_id, rid, sig_name, _json_dumps(payload), ts),
            )
            sig_id = int(cur.lastrowid)
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "SignalReceived",
                {"signal_id": sig_id, "signal_name": sig_name, "payload": payload},
                timestamp=ts,
            )
        return {
            "signal_id": sig_id,
            "workflow_id": workflow_id,
            "run_id": rid,
            "signal_name": sig_name,
            "payload": payload,
            "received_at": ts,
        }

    def signal_with_start(
        self,
        workflow_id: str,
        start_fn_or_state: Any = None,
        signal_name: str = "",
        payload: Any = None,
        *,
        workflow_type: str = "agent_session",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        sig_name = str(signal_name).strip()
        if not sig_name:
            raise ValueError("signal_name cannot be empty")
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ? AND status = 'RUNNING' ORDER BY rowid DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
            started = False
            if existing is None:
                if callable(start_fn_or_state):
                    init_raw = _call_with_arity(start_fn_or_state, workflow_id)
                else:
                    init_raw = start_fn_or_state
                if init_raw is None:
                    initial_state: Dict[str, Any] = {}
                elif isinstance(init_raw, dict):
                    initial_state = dict(init_raw)
                else:
                    initial_state = {"value": init_raw}
                rid = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO workflow_runs (
                        run_id, workflow_id, first_run_id, continued_from_run_id,
                        workflow_type, status, state_json, version_patches,
                        cancel_requested, created_at, updated_at
                    ) VALUES (?, ?, ?, NULL, ?, 'RUNNING', ?, '[]', 0, ?, ?)
                    """,
                    (rid, workflow_id, rid, workflow_type, _json_dumps(initial_state), ts, ts),
                )
                self._append_event_tx(
                    conn,
                    workflow_id,
                    rid,
                    "WorkflowExecutionStarted",
                    {"workflow_type": workflow_type, "initial_state": initial_state, "signal_with_start": True},
                    timestamp=ts,
                )
                started = True
            else:
                rid = existing["run_id"]
            cur = conn.execute(
                "INSERT INTO workflow_signals (workflow_id, run_id, signal_name, payload_json, received_at) VALUES (?, ?, ?, ?, ?)",
                (workflow_id, rid, sig_name, _json_dumps(payload), ts),
            )
            sig_id = int(cur.lastrowid)
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "SignalReceived",
                {"signal_id": sig_id, "signal_name": sig_name, "payload": payload},
                timestamp=ts,
            )
        return {
            "workflow_id": workflow_id,
            "run_id": rid,
            "started": started,
            "signal_id": sig_id,
            "signal_name": sig_name,
            "payload": payload,
            "received_at": ts,
        }

    def pending_signals(self, workflow_id: str, name: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn(readonly=True) as conn:
            self._get_run_row(conn, workflow_id)
            sql = "SELECT * FROM workflow_signals WHERE workflow_id = ? AND consumed_at IS NULL"
            params: List[Any] = [workflow_id]
            if name is not None:
                sql += " AND signal_name = ?"
                params.append(name)
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "signal_name": r["signal_name"],
                    "payload": _json_loads(r["payload_json"], None),
                    "received_at": float(r["received_at"]),
                    "run_id": r["run_id"],
                }
                for r in rows
            ]

    def consume_signals(self, workflow_id: str, name: Optional[str] = None, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            rid = row["run_id"]
            sql = "SELECT * FROM workflow_signals WHERE workflow_id = ? AND consumed_at IS NULL"
            params: List[Any] = [workflow_id]
            if name is not None:
                sql += " AND signal_name = ?"
                params.append(name)
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, params).fetchall()
            out = []
            ids = []
            for r in rows:
                ids.append(int(r["id"]))
                out.append(
                    {
                        "id": int(r["id"]),
                        "signal_name": r["signal_name"],
                        "payload": _json_loads(r["payload_json"], None),
                        "received_at": float(r["received_at"]),
                        "run_id": r["run_id"],
                    }
                )
            if ids:
                conn.execute(
                    f"UPDATE workflow_signals SET consumed_at = ?, consumed_by_run_id = ? "
                    f"WHERE id IN ({','.join('?' for _ in ids)})",
                    [ts, rid] + ids,
                )
            return out

    # ---------------------------------------------------------------------------------- queries
    def register_query(self, name: str, fn: Callable[..., Any]) -> None:
        self._queries[str(name)] = fn

    def list_registered_queries(self) -> List[str]:
        return sorted(self._queries)

    def query_workflow(self, workflow_id: str, name: str, args: Any = None) -> Any:
        if name not in self._queries:
            raise KeyError(f"Unknown query '{name}'")
        fn = self._queries[name]
        with self._conn(readonly=True) as conn:
            row = self._get_run_row(conn, workflow_id)
            state = _json_loads(row["state_json"], {})
        return _call_with_arity(fn, copy.deepcopy(state), copy.deepcopy(args))

    # ---------------------------------------------------------------------------------- validated updates
    def register_update(
        self,
        name: str,
        validator: Optional[Callable[..., Any]],
        handler: Callable[..., Any],
    ) -> None:
        self._updates[str(name)] = (validator, handler)

    def list_registered_updates(self) -> List[str]:
        return sorted(self._updates)

    def update_workflow(
        self,
        workflow_id: str,
        name: str,
        payload: Any = None,
        update_id: Optional[str] = None,
    ) -> Any:
        if name not in self._updates:
            raise KeyError(f"Unknown update '{name}'")
        validator, handler = self._updates[name]

        with self._conn(readonly=True) as conn:
            row = self._get_run_row(conn, workflow_id)
            if row["status"] != "RUNNING":
                raise WorkflowStateError(f"Cannot update workflow '{workflow_id}' with status={row['status']}")
            if update_id is not None:
                cached = conn.execute(
                    "SELECT status, result_json FROM workflow_updates WHERE workflow_id = ? AND update_id = ?",
                    (workflow_id, update_id),
                ).fetchone()
                if cached is not None and cached["status"] == "COMPLETED":
                    return _json_loads(cached["result_json"], None)
            state_snapshot = _json_loads(row["state_json"], {})

        # Validate BEFORE writing any history event. Rejected updates leave ZERO trace.
        if validator is not None:
            sig = inspect.signature(validator)
            params = [
                p
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            if has_varargs or len(params) >= 2:
                verdict = validator(copy.deepcopy(state_snapshot), copy.deepcopy(payload))
            elif len(params) == 1:
                verdict = validator(copy.deepcopy(payload))
            else:
                verdict = validator()
            if verdict is False:
                raise UpdateRejectedError(f"Update '{name}' rejected by validator")

        uid = update_id or str(uuid.uuid4())
        ts = time.time()
        handler_err: Optional[Exception] = None
        result: Any = None
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            if row["status"] != "RUNNING":
                raise WorkflowStateError(f"Cannot update workflow '{workflow_id}' with status={row['status']}")
            if update_id is not None:
                cached = conn.execute(
                    "SELECT status, result_json FROM workflow_updates WHERE workflow_id = ? AND update_id = ?",
                    (workflow_id, update_id),
                ).fetchone()
                if cached is not None and cached["status"] == "COMPLETED":
                    return _json_loads(cached["result_json"], None)

            rid = row["run_id"]
            state = _json_loads(row["state_json"], {})
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "UpdateAccepted",
                {"update_id": uid, "update_name": name, "payload": payload},
                timestamp=ts,
            )
            try:
                result = _call_with_arity(handler, state, copy.deepcopy(payload))
            except Exception as err:
                self._append_event_tx(
                    conn,
                    workflow_id,
                    rid,
                    "UpdateRejected",
                    {"update_id": uid, "update_name": name, "error": f"{type(err).__name__}: {err}"},
                    timestamp=time.time(),
                )
                handler_err = err
            if handler_err is None:
                done_ts = time.time()
                conn.execute(
                    "UPDATE workflow_runs SET state_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(state), done_ts, rid),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO workflow_updates (
                        workflow_id, update_id, update_name, status, result_json, created_at, completed_at
                    ) VALUES (?, ?, ?, 'COMPLETED', ?, ?, ?)
                    """,
                    (workflow_id, uid, name, _json_dumps(result), ts, done_ts),
                )
                self._append_event_tx(
                    conn,
                    workflow_id,
                    rid,
                    "UpdateCompleted",
                    {"update_id": uid, "update_name": name, "result": result},
                    timestamp=done_ts,
                )
        if handler_err is not None:
            raise handler_err
        return result

    # ---------------------------------------------------------------------------------- durable timers
    def start_timer(
        self,
        workflow_id: str,
        timer_id: str,
        delay_seconds: float,
        note: str = "",
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        delay = max(0.0, float(delay_seconds))
        fire_at = ts + delay
        tid = str(timer_id).strip() or f"timer-{uuid.uuid4().hex[:8]}"
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            if row["status"] != "RUNNING":
                raise WorkflowStateError(f"Cannot start timer on workflow '{workflow_id}' with status={row['status']}")
            rid = row["run_id"]
            existing = conn.execute(
                "SELECT id FROM workflow_timers WHERE workflow_id = ? AND timer_id = ? AND status = 'PENDING'",
                (workflow_id, tid),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Timer '{tid}' is already pending on workflow '{workflow_id}'")
            conn.execute(
                """
                INSERT INTO workflow_timers (
                    workflow_id, run_id, timer_id, fire_at, delay_seconds, note, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (workflow_id, rid, tid, fire_at, delay, str(note), ts),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                rid,
                "TimerStarted",
                {"timer_id": tid, "delay_seconds": delay, "fire_at": fire_at, "note": str(note)},
                timestamp=ts,
            )
        return {
            "workflow_id": workflow_id,
            "run_id": rid,
            "timer_id": tid,
            "delay_seconds": delay,
            "fire_at": fire_at,
            "note": str(note),
            "status": "PENDING",
            "created_at": ts,
        }

    def cancel_timer(
        self,
        workflow_id: str,
        timer_id: str,
        reason: str = "canceled",
        *,
        now: Optional[float] = None,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id)
            timer = conn.execute(
                "SELECT * FROM workflow_timers WHERE workflow_id = ? AND timer_id = ? AND status = 'PENDING' ORDER BY id DESC LIMIT 1",
                (workflow_id, timer_id),
            ).fetchone()
            if timer is None:
                return False
            conn.execute(
                "UPDATE workflow_timers SET status = 'CANCELED', canceled_at = ? WHERE id = ?",
                (ts, timer["id"]),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                row["run_id"],
                "TimerCanceled",
                {"timer_id": timer_id, "reason": reason},
                timestamp=ts,
            )
            return True

    def poll_due_timers(self, now: Optional[float] = None, *, workflow_id: Optional[str] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        fired: List[Dict[str, Any]] = []
        with self._conn() as conn:
            sql = (
                "SELECT t.* FROM workflow_timers t "
                "INNER JOIN workflow_runs w ON w.run_id = t.run_id "
                "WHERE t.status = 'PENDING' AND t.fire_at <= ? AND w.status = 'RUNNING'"
            )
            params: List[Any] = [ts]
            if workflow_id is not None:
                sql += " AND t.workflow_id = ?"
                params.append(workflow_id)
            sql += " ORDER BY t.fire_at ASC, t.id ASC"
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE workflow_timers SET status = 'FIRED', fired_at = ? WHERE id = ?",
                    (ts, r["id"]),
                )
                self._append_event_tx(
                    conn,
                    r["workflow_id"],
                    r["run_id"],
                    "TimerFired",
                    {"timer_id": r["timer_id"], "fire_at": float(r["fire_at"]), "fired_at": ts, "note": r["note"]},
                    timestamp=ts,
                )
                fired.append(
                    {
                        "workflow_id": r["workflow_id"],
                        "run_id": r["run_id"],
                        "timer_id": r["timer_id"],
                        "fire_at": float(r["fire_at"]),
                        "fired_at": ts,
                        "delay_seconds": float(r["delay_seconds"]),
                        "note": r["note"],
                        "status": "FIRED",
                    }
                )
        return fired

    def list_timers(self, workflow_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn(readonly=True) as conn:
            sql = "SELECT * FROM workflow_timers WHERE 1=1"
            params: List[Any] = []
            if workflow_id is not None:
                sql += " AND workflow_id = ?"
                params.append(workflow_id)
            if status is not None:
                sql += " AND status = ?"
                params.append(status)
            sql += " ORDER BY fire_at ASC, id ASC"
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "workflow_id": r["workflow_id"],
                    "run_id": r["run_id"],
                    "timer_id": r["timer_id"],
                    "fire_at": float(r["fire_at"]),
                    "delay_seconds": float(r["delay_seconds"]),
                    "note": r["note"],
                    "status": r["status"],
                    "created_at": float(r["created_at"]),
                    "fired_at": r["fired_at"],
                    "canceled_at": r["canceled_at"],
                }
                for r in rows
            ]

    # ---------------------------------------------------------------------------------- child workflows
    def start_child_workflow(
        self,
        parent_workflow_id: str,
        child_id: str,
        parent_close_policy: str = "TERMINATE",
        *,
        initial_state: Optional[Dict[str, Any]] = None,
        workflow_type: str = "child",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        policy = str(parent_close_policy).upper()
        if policy not in PARENT_CLOSE_POLICIES:
            raise ValueError(f"Invalid parent_close_policy '{parent_close_policy}'; expected one of {PARENT_CLOSE_POLICIES}")
        ts = time.time() if now is None else float(now)
        state = dict(initial_state or {})
        with self._conn() as conn:
            parent = self._get_run_row(conn, parent_workflow_id)
            if parent["status"] != "RUNNING":
                raise WorkflowStateError(f"Parent workflow '{parent_workflow_id}' is not RUNNING (status={parent['status']})")
            existing = conn.execute(
                "SELECT run_id FROM workflow_runs WHERE workflow_id = ? AND status = 'RUNNING' ORDER BY rowid DESC LIMIT 1",
                (child_id,),
            ).fetchone()
            if existing is not None:
                raise WorkflowStateError(f"Child workflow '{child_id}' already has a RUNNING execution")
            child_rid = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, workflow_id, first_run_id, continued_from_run_id,
                    parent_workflow_id, parent_run_id, parent_close_policy,
                    workflow_type, status, state_json, version_patches,
                    cancel_requested, created_at, updated_at
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 'RUNNING', ?, '[]', 0, ?, ?)
                """,
                (child_rid, child_id, child_rid, parent_workflow_id, parent["run_id"], policy, workflow_type, _json_dumps(state), ts, ts),
            )
            self._append_event_tx(
                conn,
                child_id,
                child_rid,
                "WorkflowExecutionStarted",
                {"workflow_type": workflow_type, "initial_state": state, "parent_workflow_id": parent_workflow_id, "parent_close_policy": policy},
                timestamp=ts,
            )
            self._append_event_tx(
                conn,
                parent_workflow_id,
                parent["run_id"],
                "ChildWorkflowStarted",
                {"child_workflow_id": child_id, "child_run_id": child_rid, "parent_close_policy": policy, "workflow_type": workflow_type},
                timestamp=ts,
            )
            return self._row_to_run(self._get_run_row(conn, child_id, child_rid))

    def complete_child_workflow(self, child_id: str, result: Any = None, *, now: Optional[float] = None) -> Dict[str, Any]:
        return self.complete_workflow(child_id, result=result, now=now)

    # ---------------------------------------------------------------------------------- continue-as-new
    def continue_as_new(
        self,
        workflow_id: str,
        carried_state: Optional[Dict[str, Any]] = None,
        reason: str = "compaction",
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._conn() as conn:
            old_row = self._get_run_row(conn, workflow_id)
            if old_row["status"] != "RUNNING":
                raise WorkflowStateError(f"Cannot continue_as_new on workflow '{workflow_id}' with status={old_row['status']}")
            old_rid = old_row["run_id"]
            first_rid = old_row["first_run_id"]
            state = dict(carried_state) if carried_state is not None else _json_loads(old_row["state_json"], {})
            new_rid = str(uuid.uuid4())

            self._append_event_tx(
                conn,
                workflow_id,
                old_rid,
                "ContinueAsNew",
                {"new_run_id": new_rid, "first_run_id": first_rid, "reason": reason, "carried_state": state},
                timestamp=ts,
            )
            conn.execute(
                "UPDATE workflow_runs SET status = 'CONTINUED_AS_NEW', updated_at = ?, completed_at = ? WHERE run_id = ?",
                (ts, ts, old_rid),
            )
            conn.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, workflow_id, first_run_id, continued_from_run_id,
                    parent_workflow_id, parent_run_id, parent_close_policy,
                    workflow_type, status, state_json, version_patches,
                    cancel_requested, cancel_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, '[]', ?, ?, ?, ?)
                """,
                (
                    new_rid,
                    workflow_id,
                    first_rid,
                    old_rid,
                    old_row["parent_workflow_id"],
                    old_row["parent_run_id"],
                    old_row["parent_close_policy"],
                    old_row["workflow_type"],
                    _json_dumps(state),
                    old_row["cancel_requested"],
                    old_row["cancel_reason"],
                    ts,
                    ts,
                ),
            )
            self._append_event_tx(
                conn,
                workflow_id,
                new_rid,
                "WorkflowExecutionStarted",
                {
                    "workflow_type": old_row["workflow_type"],
                    "first_run_id": first_rid,
                    "continued_from_run_id": old_rid,
                    "reason": reason,
                    "initial_state": state,
                },
                timestamp=ts,
            )
            # Rebind unconsumed signals & pending timers to the new run_id atomically
            conn.execute(
                "UPDATE workflow_signals SET run_id = ? WHERE workflow_id = ? AND consumed_at IS NULL",
                (new_rid, workflow_id),
            )
            conn.execute(
                "UPDATE workflow_timers SET run_id = ? WHERE workflow_id = ? AND status = 'PENDING'",
                (new_rid, workflow_id),
            )
            run = self._row_to_run(self._get_run_row(conn, workflow_id, new_rid))
            run["pending_signals"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM workflow_signals WHERE workflow_id = ? AND consumed_at IS NULL",
                    (workflow_id,),
                ).fetchone()[0]
            )
            return run

    # ---------------------------------------------------------------------------------- versioning / patching
    def patched(
        self,
        workflow_id: str,
        patch_id: str,
        *,
        replaying: bool = False,
        run_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Record or verify a deterministic PatchMarker for workflow code evolution."""
        pid = str(patch_id).strip()
        if not pid:
            raise ValueError("patch_id cannot be empty")
        ts = time.time() if now is None else float(now)
        if replaying:
            return self.has_patch(workflow_id, pid, run_id=run_id)
        with self._conn() as conn:
            row = self._get_run_row(conn, workflow_id, run_id)
            rid = row["run_id"]
            patches = list(_json_loads(row["version_patches"], []))
            if pid in patches:
                return True
            patches.append(pid)
            conn.execute(
                "UPDATE workflow_runs SET version_patches = ?, updated_at = ? WHERE run_id = ?",
                (_json_dumps(patches), ts, rid),
            )
            self._append_event_tx(conn, workflow_id, rid, "PatchMarker", {"patch_id": pid}, timestamp=ts)
            return True

    def has_patch(self, workflow_id: str, patch_id: str, *, run_id: Optional[str] = None) -> bool:
        with self._conn(readonly=True) as conn:
            row = self._get_run_row(conn, workflow_id, run_id)
            patches = _json_loads(row["version_patches"], [])
            if patch_id in patches:
                return True
            hit = conn.execute(
                "SELECT attributes_json FROM workflow_events WHERE run_id = ? AND event_type = 'PatchMarker'",
                (row["run_id"],),
            ).fetchall()
            return any(_json_loads(r["attributes_json"], {}).get("patch_id") == patch_id for r in hit)
