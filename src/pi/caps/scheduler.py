"""`scheduler`: prompts that run on a schedule (Hermes `cronjob`, OpenClaw cron / heartbeats, Temporal Schedules).

A job is a prompt, a schedule and a working directory. When it is due, a fresh headless session runs the prompt
(same model and profile as when the job was created, minus this capability, so jobs cannot schedule jobs) and the
answer is saved to `<agent-dir>/cron/output/<job-id>/<time>.md`.

Schedules:   `every 30m` · `every 2h` · `every 1d`      interval
             `0 9 * * 1-5`                              cron (minute hour day month weekday; lists, ranges, steps)
             `in 20m` · `2026-11-14T09:00`              once

Temporal Schedule semantics supported per job:
- `overlap_policy`: `SKIP` (default), `BUFFER_ONE`, `BUFFER_ALL`, `CANCEL_OTHER`, `TERMINATE_OTHER`, `ALLOW_ALL`
- `timezone`: IANA timezone (`zoneinfo.ZoneInfo`, with stdlib DST fallback when `tzdata` is absent)
- `jitter_seconds`, `catchup_window_seconds`, `remaining_actions`, `start_at`, `end_at`, `pause_on_failure`
- `backfill(agent_dir, job_id, start_ts, end_ts)` for historical tick execution/queuing
- `recent_actions` audit trail per job and true cross-process OS file locking (`msvcrt`/`fcntl`)

Two special kinds:

    heartbeat    (OpenClaw heartbeats) a recurring check that stays silent unless something needs you. The run reads
                 `HEARTBEAT.md` in the job's folder if there is one, and when the model answers `HEARTBEAT_OK` nothing
                 is saved or delivered. Create with `heartbeat: true`.
    `on <name>`  (Temporal signals) a job that waits, for days if need be, until the signal arrives, then runs with
                 the signal's text added to its prompt. Send one with `omni signal <name> [text]`, the `cronjob`
                 tool (`action: signal`), or `POST /signal` on the gateway's HTTP channel. `on <name> repeat` runs
                 on every signal instead of once. Signals can also target an active `workflow_id`.
"""
from __future__ import annotations

import json
import os
import random
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

TICK_SECONDS = 30
STALE_RUN_SECONDS = 3600
MAX_BACKFILL_TICKS = 1000
MAX_RECENT_ACTIONS = 50
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

OVERLAP_POLICIES = (
    "SKIP",
    "BUFFER_ONE",
    "BUFFER_ALL",
    "CANCEL_OTHER",
    "TERMINATE_OTHER",
    "ALLOW_ALL",
)


# ------------------------------------------------------------------------------------------- cross-process file lock
class _AgentFileLockContext:
    """Per-path context manager combining an in-process RLock and a cross-process OS file lock."""

    def __init__(self, lock_path: Path, tlock: threading.RLock, local: threading.local, timeout: float = 30.0):
        self.lock_path = lock_path
        self._tlock = tlock
        self._local = local
        self._timeout = timeout

    def _acquire_os_lock(self) -> Any:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        deadline = time.monotonic() + self._timeout
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fh
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for scheduler file lock: {self.lock_path}")
                    time.sleep(0.01)
        except Exception:
            fh.close()
            raise

    @staticmethod
    def _release_os_lock(fh: Any) -> None:
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> "_AgentFileLockContext":
        self._tlock.acquire()
        depths = getattr(self._local, "depths", None)
        handles = getattr(self._local, "handles", None)
        if depths is None:
            depths = self._local.depths = {}
            handles = self._local.handles = {}
        key = str(self.lock_path)
        depth = depths.get(key, 0)
        if depth == 0:
            try:
                handles[key] = self._acquire_os_lock()
            except Exception:
                self._tlock.release()
                raise
        depths[key] = depth + 1
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        key = str(self.lock_path)
        depths = getattr(self._local, "depths", {})
        handles = getattr(self._local, "handles", {})
        depth = depths.get(key, 1) - 1
        if depth <= 0:
            depths.pop(key, None)
            fh = handles.pop(key, None)
            self._release_os_lock(fh)
        else:
            depths[key] = depth
        self._tlock.release()
        return False


class _CrossProcessFileLock:
    """Hybrid thread + OS file lock.

    Supports both `with _file_lock:` (backwards compatible with callers like `agentfile.py`)
    and `with _file_lock(agent_dir):` for isolated per-agent-dir cross-process synchronization.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._tlocks: Dict[str, threading.RLock] = {}
        self._local = threading.local()

    def _tlock_for(self, key: str) -> threading.RLock:
        with self._guard:
            return self._tlocks.setdefault(key, threading.RLock())

    def for_agent(self, agent_dir: Union[str, Path], timeout: float = 30.0) -> _AgentFileLockContext:
        p = (Path(agent_dir) / "cron" / "cron.lock").resolve()
        return _AgentFileLockContext(p, self._tlock_for(str(p)), self._local, timeout=timeout)

    def _default_ctx(self) -> _AgentFileLockContext:
        base = os.environ.get("OMNI_PI_AGENT_DIR")
        p = (Path(base) / "cron" / "cron.lock") if base else (Path(tempfile.gettempdir()) / "omni-cron-global.lock")
        p = p.resolve()
        return _AgentFileLockContext(p, self._tlock_for(str(p)), self._local)

    def __call__(self, agent_dir: Optional[Union[str, Path]] = None, timeout: float = 30.0) -> _AgentFileLockContext:
        if agent_dir is None:
            return self._default_ctx()
        return self.for_agent(agent_dir, timeout=timeout)

    def __enter__(self) -> _AgentFileLockContext:
        ctx = self._default_ctx()
        ctx.__enter__()
        stack = getattr(self._local, "default_stack", None)
        if stack is None:
            stack = self._local.default_stack = []
        stack.append(ctx)
        return ctx

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        stack = getattr(self._local, "default_stack", None)
        if stack:
            ctx = stack.pop()
            return ctx.__exit__(exc_type, exc, tb)
        return False


_file_lock = _CrossProcessFileLock()

# In-process registry of running job sessions for CANCEL_OTHER / TERMINATE_OTHER
_ACTIVE_GUARD = threading.Lock()
_ACTIVE_SESSIONS: Dict[str, Dict[str, Any]] = {}


# ------------------------------------------------------------------------------------------- timezones
def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> datetime:
    """Return midnight datetime for nth (1-based) or last (-1) weekday (0=Mon..6=Sun)."""
    if nth > 0:
        first = datetime(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        day = 1 + offset + (nth - 1) * 7
        return datetime(year, month, day)
    nxt_month = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
    last_day = nxt_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


class _RuleTZ(tzinfo):
    """Pure-stdlib tzinfo fallback when Windows lacks the optional `tzdata` package."""

    def __init__(self, name: str, std_minutes: int, rule: Optional[str] = None, std_abbr: str = "STD", dst_abbr: str = "DST"):
        self.name = name
        self._std = timedelta(minutes=std_minutes)
        self._rule = rule
        self._std_abbr = std_abbr
        self._dst_abbr = dst_abbr

    def _dst_bounds_std(self, year: int) -> Optional[Tuple[datetime, datetime]]:
        if self._rule == "us":
            # 2nd Sunday March 02:00 std -> 1st Sunday Nov 01:00 std (02:00 wall)
            start = _nth_weekday(year, 3, 6, 2) + timedelta(hours=2)
            end = _nth_weekday(year, 11, 6, 1) + timedelta(hours=1)
            return start, end
        if self._rule == "eu":
            # Last Sunday March 01:00 UTC -> Last Sunday Oct 01:00 UTC
            start = _nth_weekday(year, 3, 6, -1) + timedelta(hours=1) + self._std
            end = _nth_weekday(year, 10, 6, -1) + timedelta(hours=1) + self._std
            return start, end
        if self._rule == "au":
            # 1st Sunday Oct 02:00 std -> 1st Sunday Apr 02:00 std
            start = _nth_weekday(year, 10, 6, 1) + timedelta(hours=2)
            end = _nth_weekday(year, 4, 6, 1) + timedelta(hours=2)
            return start, end
        return None

    def _is_dst(self, dt: Optional[datetime]) -> bool:
        if dt is None or self._rule is None:
            return False
        bounds = self._dst_bounds_std(dt.year)
        if bounds is None:
            return False
        naive = dt.replace(tzinfo=None)
        start, end = bounds
        if start < end:
            return start <= naive < end
        return naive >= start or naive < end

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=1) if self._is_dst(dt) else timedelta(0)

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return self._std + self.dst(dt)

    def tzname(self, dt: Optional[datetime]) -> str:
        return self._dst_abbr if self._is_dst(dt) else self._std_abbr


_FALLBACK_ZONES: Dict[str, Tuple[int, Optional[str], str, str]] = {
    "utc": (0, None, "UTC", "UTC"),
    "etc/utc": (0, None, "UTC", "UTC"),
    "gmt": (0, None, "GMT", "GMT"),
    "etc/gmt": (0, None, "GMT", "GMT"),
    "america/new_york": (-300, "us", "EST", "EDT"),
    "us/eastern": (-300, "us", "EST", "EDT"),
    "america/chicago": (-360, "us", "CST", "CDT"),
    "us/central": (-360, "us", "CST", "CDT"),
    "america/denver": (-420, "us", "MST", "MDT"),
    "us/mountain": (-420, "us", "MST", "MDT"),
    "america/los_angeles": (-480, "us", "PST", "PDT"),
    "us/pacific": (-480, "us", "PST", "PDT"),
    "america/phoenix": (-420, None, "MST", "MST"),
    "america/toronto": (-300, "us", "EST", "EDT"),
    "america/vancouver": (-480, "us", "PST", "PDT"),
    "america/sao_paulo": (-180, None, "BRT", "BRT"),
    "europe/london": (0, "eu", "GMT", "BST"),
    "europe/paris": (60, "eu", "CET", "CEST"),
    "europe/berlin": (60, "eu", "CET", "CEST"),
    "europe/amsterdam": (60, "eu", "CET", "CEST"),
    "europe/zurich": (60, "eu", "CET", "CEST"),
    "asia/dubai": (240, None, "GST", "GST"),
    "asia/kolkata": (330, None, "IST", "IST"),
    "asia/calcutta": (330, None, "IST", "IST"),
    "asia/shanghai": (480, None, "CST", "CST"),
    "asia/singapore": (480, None, "SGT", "SGT"),
    "asia/tokyo": (540, None, "JST", "JST"),
    "asia/seoul": (540, None, "KST", "KST"),
    "australia/sydney": (600, "au", "AEST", "AEDT"),
    "pacific/auckland": (720, None, "NZST", "NZST"),
}


def resolve_timezone(tz_name: Optional[str]) -> Optional[tzinfo]:
    """Resolve an IANA timezone name via `zoneinfo.ZoneInfo` (with stdlib fallback when `tzdata` is missing)."""
    if tz_name is None or not str(tz_name).strip():
        return None
    name = str(tz_name).strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        pass
    low = name.lower()
    if low in _FALLBACK_ZONES:
        mins, rule, std_abbr, dst_abbr = _FALLBACK_ZONES[low]
        if mins == 0 and rule is None:
            return dt_timezone.utc
        return _RuleTZ(name, mins, rule, std_abbr, dst_abbr)
    m = re.match(r"^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", low)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        hrs, mins = int(m.group(2)), int(m.group(3) or 0)
        if hrs <= 23 and mins <= 59:
            return dt_timezone(timedelta(minutes=sign * (hrs * 60 + mins)), name=name)
    raise ValueError(f"unknown timezone '{tz_name}'")


def _parse_ts(val: Union[None, float, int, datetime, str], tz_name: Optional[str] = None) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, datetime):
        if val.tzinfo is None and tz_name:
            val = val.replace(tzinfo=resolve_timezone(tz_name))
        return val.timestamp()
    if isinstance(val, str):
        dt = datetime.fromisoformat(val.strip())
        if dt.tzinfo is None and tz_name:
            dt = dt.replace(tzinfo=resolve_timezone(tz_name))
        return dt.timestamp()
    raise ValueError(f"invalid timestamp: {val!r}")


def _validate_overlap_policy(policy: Optional[str]) -> str:
    pol = str(policy or "SKIP").strip().upper()
    if pol not in OVERLAP_POLICIES:
        raise ValueError(f"overlap_policy must be one of {OVERLAP_POLICIES}, got '{policy}'")
    return pol


# ------------------------------------------------------------------------------------------- schedules
def _field(spec: str, lo: int, hi: int) -> set:
    out: set = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, st = part.split("/", 1)
            step = int(st)
        if part in ("*", ""):
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        if a < lo or b > hi or a > b or step < 1:
            raise ValueError(f"'{spec}' is outside {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return out


def parse_schedule(text: str, timezone: Optional[str] = None) -> Dict[str, Any]:
    """-> {"kind": "interval", "seconds"} | {"kind": "cron", "fields"} | {"kind": "once", "at"} | {"kind": "signal"}; raises ValueError."""
    tz = resolve_timezone(timezone) if timezone else None
    s = (text or "").strip().lower()
    m = re.match(r"^on\s+([a-z0-9][a-z0-9_.-]{0,63})(\s+repeat)?$", s)
    if m:
        return {"kind": "signal", "name": m.group(1), "repeat": bool(m.group(2))}
    m = re.match(r"^(every|in)\s+(\d+)\s*([smhdw])[a-z]*$", s)
    if m:
        seconds = int(m.group(2)) * _UNITS[m.group(3)]
        if seconds < 60:
            raise ValueError("the shortest schedule is one minute")
        return {"kind": "interval", "seconds": seconds} if m.group(1) == "every" else {"kind": "once", "at": time.time() + seconds}
    parts = s.split()
    if len(parts) == 5:
        try:
            dow = _field(parts[4].replace("7", "0"), 0, 6)
            fields = [_field(parts[0], 0, 59), _field(parts[1], 0, 23), _field(parts[2], 1, 31), _field(parts[3], 1, 12), dow]
        except ValueError as e:
            raise ValueError(f"bad cron expression: {e}") from None
        return {"kind": "cron", "fields": [sorted(f) for f in fields], "expr": " ".join(parts)}
    try:
        dt = datetime.fromisoformat(text.strip())
        if dt.tzinfo is None and tz is not None:
            dt = dt.replace(tzinfo=tz)
        return {"kind": "once", "at": dt.timestamp()}
    except ValueError:
        raise ValueError("schedule must be `every 30m`, `in 2h`, a 5-field cron expression, or an ISO time like 2026-11-14T09:00") from None


def next_run(
    schedule: Dict[str, Any],
    after: float,
    *,
    timezone: Optional[str] = None,
    jitter_seconds: float = 0.0,
    start_at: Optional[float] = None,
    end_at: Optional[float] = None,
    rng: Optional[random.Random] = None,
) -> Optional[float]:
    kind = schedule["kind"]
    tz = resolve_timezone(timezone) if timezone else None
    if kind == "signal":
        return None  # runs when the signal arrives, not at a time

    effective_after = after
    if start_at is not None and start_at > effective_after:
        if kind == "interval":
            base: Optional[float] = float(start_at)
        elif kind == "once":
            base = schedule["at"] if schedule["at"] >= start_at and schedule["at"] > after else None
        else:
            effective_after = float(start_at) - 1.0
            base = _next_cron_ts(schedule, effective_after, tz)
    elif kind == "interval":
        base = after + schedule["seconds"]
    elif kind == "once":
        base = schedule["at"] if schedule["at"] > after else None
    else:
        base = _next_cron_ts(schedule, effective_after, tz)

    if base is None:
        return None
    if start_at is not None and base < start_at:
        return None
    if end_at is not None and base > end_at:
        return None
    if jitter_seconds and jitter_seconds > 0.0:
        r = rng or random
        jittered = base + r.uniform(0.0, float(jitter_seconds))
        if end_at is not None:
            jittered = min(jittered, float(end_at))
        return jittered
    return base


def _next_cron_ts(schedule: Dict[str, Any], after: float, tz: Optional[tzinfo]) -> Optional[float]:
    minute, hour, dom, month, dow = (set(f) for f in schedule["fields"])
    base_dt = datetime.fromtimestamp(after, tz=tz) if tz is not None else datetime.fromtimestamp(after)
    t = base_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        if t.month in month and t.day in dom and (t.isoweekday() % 7) in dow and t.hour in hour and t.minute in minute:
            return t.timestamp()
        if t.month not in month or t.day not in dom or (t.isoweekday() % 7) not in dow:
            t = (t + timedelta(days=1)).replace(hour=0, minute=0)
        elif t.hour not in hour:
            t = (t + timedelta(hours=1)).replace(minute=0)
        else:
            t += timedelta(minutes=1)
    return None


# ------------------------------------------------------------------------------------------- signals
HEARTBEAT_OK = "HEARTBEAT_OK"


def send_signal(agent_dir: Path, name: str, payload: Any = "", workflow_id: Optional[str] = None) -> int:
    """Queue a signal to cron `on <name>` jobs OR directly to an active `workflow_id`.

    Returns the number of waiting jobs (or 1 when delivered to a workflow_id).
    """
    if workflow_id is not None and str(workflow_id).strip():
        sig_name = str(name).strip()
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$", sig_name):
            raise ValueError("signal names use letters, numbers, '.', '_', ':' and '-'")
        from ..temporal_backend import get_durable_backend

        backend = get_durable_backend(agent_dir)
        backend.send_signal(str(workflow_id).strip(), sig_name, payload)
        return 1

    name = str(name).strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9_.-]{0,63}$", name):
        raise ValueError("signal names use letters, numbers, '.', '_' and '-'")
    d = cron_dir(agent_dir) / "signals"
    d.mkdir(parents=True, exist_ok=True)
    with _file_lock(agent_dir):
        f = d / f"{name}.json"
        try:
            queue = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            queue = []
        queue.append({"at": time.time(), "payload": str(payload)[:4000]})
        f.write_text(json.dumps(queue), encoding="utf-8")
    return sum(1 for j in load_jobs(agent_dir) if j.get("enabled") and _signal_name(j) == name)


def _signal_name(job: Dict[str, Any]) -> Optional[str]:
    try:
        sched = parse_schedule(job.get("schedule", ""))
    except ValueError:
        return None
    return sched["name"] if sched["kind"] == "signal" else None


def _take_signal(agent_dir: Path, name: str) -> Optional[Dict[str, Any]]:
    f = cron_dir(agent_dir) / "signals" / f"{name}.json"
    try:
        queue = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not queue:
        return None
    first = queue.pop(0)
    f.write_text(json.dumps(queue), encoding="utf-8") if queue else f.unlink()
    return first


# ------------------------------------------------------------------------------------------- storage
def cron_dir(agent_dir: Path) -> Path:
    return Path(agent_dir) / "cron"


def load_jobs(agent_dir: Path) -> List[Dict[str, Any]]:
    try:
        data = json.loads((cron_dir(agent_dir) / "jobs.json").read_text(encoding="utf-8"))
        return [j for j in data if isinstance(j, dict)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def list_jobs(agent_dir: Path) -> List[Dict[str, Any]]:
    """Return all configured scheduled jobs."""
    return load_jobs(agent_dir)


def save_jobs(agent_dir: Path, jobs: List[Dict[str, Any]]) -> None:
    d = cron_dir(agent_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"jobs.json.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(jobs, indent=2), encoding="utf-8")
    os.replace(tmp, d / "jobs.json")


def create_job(
    agent_dir: Path,
    name: str,
    prompt: str,
    schedule_text: str,
    cwd: str,
    profile: str = "",
    model: str = "",
    now: Optional[float] = None,
    deliver: str = "",
    heartbeat: bool = False,
    *,
    overlap_policy: str = "SKIP",
    timezone: Optional[str] = None,
    jitter_seconds: float = 0.0,
    catchup_window_seconds: Optional[float] = None,
    remaining_actions: Optional[int] = None,
    start_at: Optional[Union[float, str, datetime]] = None,
    end_at: Optional[Union[float, str, datetime]] = None,
    pause_on_failure: bool = False,
) -> Dict[str, Any]:
    pol = _validate_overlap_policy(overlap_policy)
    tz_clean = str(timezone).strip() if timezone and str(timezone).strip() else None
    if tz_clean is not None:
        resolve_timezone(tz_clean)
    jitter = float(jitter_seconds or 0.0)
    if jitter < 0.0:
        raise ValueError("jitter_seconds must be >= 0")
    catchup = float(catchup_window_seconds) if catchup_window_seconds is not None else None
    if catchup is not None and catchup < 0.0:
        raise ValueError("catchup_window_seconds must be >= 0")
    rem = int(remaining_actions) if remaining_actions is not None else None
    if rem is not None and rem < 0:
        raise ValueError("remaining_actions must be >= 0")

    start_ts = _parse_ts(start_at, tz_clean)
    end_ts = _parse_ts(end_at, tz_clean)
    if start_ts is not None and end_ts is not None and start_ts > end_ts:
        raise ValueError("start_at must be <= end_at")

    sched = parse_schedule(schedule_text, timezone=tz_clean)
    now = time.time() if now is None else float(now)
    nxt = next_run(sched, now, timezone=tz_clean, jitter_seconds=jitter, start_at=start_ts, end_at=end_ts)
    enabled = True if rem is None or rem > 0 else False
    if rem == 0:
        nxt = None

    job: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:8],
        "name": name.strip() or prompt.strip()[:40],
        "prompt": prompt,
        "schedule": schedule_text.strip(),
        "cwd": cwd,
        "profile": profile,
        "model": model,
        "enabled": enabled,
        "created": now,
        "next_run": nxt,
        "last_run": None,
        "last_status": None,
        "runs": 0,
        "deliver": deliver,
        "heartbeat": bool(heartbeat),
        "overlap_policy": pol,
        "timezone": tz_clean,
        "jitter_seconds": jitter,
        "catchup_window_seconds": catchup,
        "remaining_actions": rem,
        "start_at": start_ts,
        "end_at": end_ts,
        "pause_on_failure": bool(pause_on_failure),
        "recent_actions": [],
    }
    with _file_lock(agent_dir):
        jobs = load_jobs(agent_dir)
        jobs.append(job)
        save_jobs(agent_dir, jobs)
    return job


def remove_job(agent_dir: Path, job_id: str) -> bool:
    """Remove a job by `id` (or exact `name`). Returns True if a job was removed."""
    if not (cron_dir(agent_dir) / "jobs.json").exists():
        return False
    target = str(job_id).strip()
    with _file_lock(agent_dir):
        jobs = load_jobs(agent_dir)
        kept = [j for j in jobs if j.get("id") != target and j.get("name") != target]
        if len(kept) == len(jobs):
            return False
        save_jobs(agent_dir, kept)
        return True


def _when(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"


def format_jobs(jobs: List[Dict[str, Any]]) -> str:
    if not jobs:
        return "No scheduled jobs."
    rows = []
    for j in jobs:
        state = "on " if j.get("enabled") else "off"
        rows.append(
            f"{j['id']}  {state}  {j['schedule']:<16} next {_when(j.get('next_run'))}  last {_when(j.get('last_run'))} "
            f"{j.get('last_status') or ''}  {j['name']}"
        )
    return "\n".join(rows)


# ------------------------------------------------------------------------------------------- helpers
def _is_running(job: Dict[str, Any], now: float) -> bool:
    active = [a for a in (job.get("active_runs") or []) if now - float(a.get("started_at") or 0) < STALE_RUN_SECONDS]
    job["active_runs"] = active
    if active:
        return True
    running = job.get("running_since")
    return bool(running and now - float(running) < STALE_RUN_SECONDS)


def _record_action(job: Dict[str, Any], action: Dict[str, Any]) -> None:
    actions = list(job.get("recent_actions") or [])
    actions.append(action)
    if len(actions) > MAX_RECENT_ACTIONS:
        actions = actions[-MAX_RECENT_ACTIONS:]
    job["recent_actions"] = actions


def _advance_next_run(job: Dict[str, Any], after: float) -> None:
    try:
        sched = parse_schedule(job["schedule"], timezone=job.get("timezone"))
        job["next_run"] = next_run(
            sched,
            after,
            timezone=job.get("timezone"),
            jitter_seconds=float(job.get("jitter_seconds") or 0.0),
            start_at=job.get("start_at"),
            end_at=job.get("end_at"),
        )
    except ValueError:
        job["next_run"] = None


def _abort_inprocess_runs(job: Dict[str, Any]) -> None:
    for entry in job.get("active_runs") or []:
        rid = entry.get("run_id")
        if not rid:
            continue
        with _ACTIVE_GUARD:
            rec = _ACTIVE_SESSIONS.get(rid)
        if rec is not None:
            rec["superseded"] = True
            sess = rec.get("session")
            if sess is not None and hasattr(sess, "abort"):
                try:
                    sess.abort()
                except Exception:
                    pass


def _register_active_session(run_token: str, session: Any) -> None:
    with _ACTIVE_GUARD:
        _ACTIVE_SESSIONS[run_token] = {"session": session, "superseded": False}


def _unregister_active_session(run_token: Optional[str]) -> bool:
    if not run_token:
        return False
    with _ACTIVE_GUARD:
        rec = _ACTIVE_SESSIONS.pop(run_token, None)
    return bool(rec and rec.get("superseded"))


# ------------------------------------------------------------------------------------------- running
def run_job(agent_dir: Path, job: Dict[str, Any]) -> Tuple[str, str]:
    """Run one job in a fresh headless session. Returns (status, text)."""
    from ..agent import AgentSession, SessionOptions
    from ..modes import HeadlessUI
    from ..profiles import load_profile

    cwd = job.get("cwd") or os.getcwd()
    if not os.path.isdir(cwd):
        return "error", f"working directory no longer exists: {cwd}"
    from . import effective_profile

    prof = effective_profile(load_profile(job.get("profile") or None), Path(agent_dir))  # the profile plus your toggles
    caps = [c for c in prof.get("capabilities") or [] if c != "scheduler"]
    opts = SessionOptions(
        cwd=cwd,
        model=job.get("model") or None,
        mode="print",
        profile=prof["name"],
        capabilities=caps,
        agent_dir=str(agent_dir),
        session_name=f"cron: {job['name']}",
        approve=True,
        append_system_prompt="This is a scheduled, unattended run: nobody can answer questions. "
        "Do the task and end with a short report of what you did or found.",
    )
    s = AgentSession(opts, ui=HeadlessUI())
    run_token = job.get("_run_token")
    if run_token:
        _register_active_session(run_token, s)
    try:
        s.start()
        prompt = job["prompt"]
        if job.get("signal_payload") is not None:
            prompt += "\n\nThe event you were waiting for has arrived" + (f": {job['signal_payload']}" if job["signal_payload"] else ".")
        if job.get("heartbeat"):
            notes = ""
            try:
                notes = (Path(cwd) / "HEARTBEAT.md").read_text(encoding="utf-8")[:6000]
            except OSError:
                pass
            prompt = (
                "Heartbeat check."
                + (f"\n\nStanding instructions (HEARTBEAT.md):\n{notes}" if notes.strip() else "")
                + f"\n\n{prompt}\n\nIf nothing needs the user's attention right now, reply with exactly {HEARTBEAT_OK} and nothing else."
            )
        s.prompt(prompt, source="cron")
        msgs = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message" and e["message"].get("role") == "assistant"]
        last = msgs[-1] if msgs else None
        if last is None:
            return "error", "the model gave no answer"
        text = "".join(b.get("text", "") for b in last.get("content") or [] if b.get("type") == "text").strip()
        if last.get("stopReason") in ("error", "aborted"):
            return "error", last.get("errorMessage") or text or str(last.get("stopReason"))
        return "ok", text
    except Exception as e:
        return "error", f"{type(e).__name__}: {e}"
    finally:
        _unregister_active_session(run_token)
        try:
            s.shutdown()
        except Exception:
            pass


def _execute_dispatched_job(agent_dir: Path, job: Dict[str, Any], now: float, *, explicit_now: bool = False) -> Dict[str, Any]:
    started = time.time()
    run_token = job.get("_run_token")
    scheduled_at = job.get("_scheduled_at")
    action_kind = job.get("_action_kind") or "scheduled"
    is_only = bool(job.get("_only"))
    is_backfill = action_kind == "backfill"

    status, text = run_job(agent_dir, job)
    ended = time.time()
    quiet = bool(job.get("heartbeat")) and status == "ok" and HEARTBEAT_OK in text and len(text.strip()) < 200
    if quiet:
        status = "idle"  # a heartbeat with nothing to report leaves no file and sends nothing

    out_dir = cron_dir(agent_dir) / "output" / job["id"]
    out_file = out_dir / (time.strftime("%Y%m%d-%H%M%S", time.localtime(started)) + ".md")
    if not quiet:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file.write_text(
            f"# {job['name']}\n\n- schedule: {job['schedule']}\n- ran: {_when(started)}\n- status: {status}\n\n{text}\n",
            encoding="utf-8",
        )

    with _file_lock(agent_dir):
        jobs = load_jobs(agent_dir)
        for j in jobs:
            if j["id"] != job["id"]:
                continue
            existing_active = list(j.get("active_runs") or [])
            was_active = any(a.get("run_id") == run_token for a in existing_active)
            active = [a for a in existing_active if a.get("run_id") != run_token]
            j["active_runs"] = active
            if not active:
                j.pop("running_since", None)
                j.pop("running_token", None)

            if not was_active:
                _record_action(
                    j,
                    {
                        "kind": f"{action_kind}_superseded",
                        "status": status,
                        "scheduled_at": scheduled_at,
                        "started_at": started,
                        "ended_at": ended,
                        "run_id": run_token,
                    },
                )
                continue

            j.update(last_run=started, last_status=status, runs=int(j.get("runs") or 0) + 1)
            _record_action(
                j,
                {
                    "kind": action_kind,
                    "status": status,
                    "scheduled_at": scheduled_at,
                    "started_at": started,
                    "ended_at": ended,
                    "run_id": run_token,
                },
            )
            if not is_backfill:
                if not is_only or j.get("enabled"):
                    base_after = now if explicit_now else max(now, started)
                    prev_next = j.get("next_run")
                    _advance_next_run(j, base_after)
                    if prev_next is not None and j.get("next_run") is not None and prev_next > base_after and prev_next > j["next_run"]:
                        j["next_run"] = prev_next
                kind = parse_schedule(j["schedule"], timezone=j.get("timezone"))
                if kind["kind"] == "once" or (kind["kind"] == "signal" and not kind.get("repeat") and "signal_payload" in job):
                    j["enabled"], j["next_run"] = False, None

            if j.get("remaining_actions") is not None:
                rem = max(0, int(j["remaining_actions"]) - 1)
                j["remaining_actions"] = rem
                if rem <= 0:
                    j["enabled"], j["next_run"] = False, None

            if j.get("end_at") is not None and j.get("next_run") is not None and j["next_run"] > float(j["end_at"]):
                j["enabled"], j["next_run"] = False, None

            if status == "error" and j.get("pause_on_failure"):
                j["enabled"] = False
                j["next_run"] = None
                j["paused_reason"] = "failure"
        save_jobs(agent_dir, jobs)

    undelivered = None
    if job.get("deliver") and not quiet:  # send the result to the chat the job belongs to (gateway channels)
        from ..gateway import deliver as send_to_chat

        undelivered = send_to_chat(agent_dir, job["deliver"], f"⏰ {job['name']} ({status})\n\n{text[:3500]}")

    return {
        "id": job["id"],
        "name": job["name"],
        "status": status,
        "text": text,
        "file": "" if quiet else str(out_file),
        "delivered": bool(job.get("deliver")) and undelivered is None,
        "delivery_error": undelivered,
        "scheduled_at": scheduled_at,
        "run_id": run_token,
    }


def _queue_dispatch(j: Dict[str, Any], due: List[Dict[str, Any]], now: float, *, scheduled_at: Optional[float], kind: str,
                    signal_payload: Any = None, only: bool = False) -> None:
    run_token = uuid.uuid4().hex
    policy = str(j.get("overlap_policy") or "SKIP").upper()
    j["running_since"] = now
    j["running_token"] = run_token
    j.setdefault("active_runs", []).append({"run_id": run_token, "started_at": now, "policy": policy})
    item = dict(j)
    item["_run_token"] = run_token
    item["_scheduled_at"] = scheduled_at
    item["_action_kind"] = kind
    item["_only"] = only
    if signal_payload is not None:
        item["signal_payload"] = signal_payload
    due.append(item)


def run_due(agent_dir: Path, now: Optional[float] = None, only: Optional[str] = None) -> List[Dict[str, Any]]:
    """Run every due job (or the job `only`, due or not). Safe to call from several processes."""
    explicit_now = now is not None
    now = time.time() if now is None else float(now)
    due: List[Dict[str, Any]] = []
    with _file_lock(agent_dir):
        jobs = load_jobs(agent_dir)
        taken: Dict[str, Any] = {}
        dirty = False

        for j in jobs:
            is_only = bool(only and j["id"] == only)
            if not is_only and j.get("remaining_actions") is not None and int(j["remaining_actions"]) <= 0:
                if j.get("enabled"):
                    j["enabled"], j["next_run"] = False, None
                    dirty = True
                continue

            if not is_only and j.get("end_at") is not None and j.get("next_run") is not None and j["next_run"] > float(j["end_at"]):
                j["enabled"], j["next_run"] = False, None
                dirty = True
                continue

            if not is_only and j.get("start_at") is not None and now < float(j["start_at"]):
                continue

            time_due = bool(not only and j.get("enabled") and j.get("next_run") is not None and j["next_run"] <= now)
            sig_triggered = False
            sig_payload: Any = None
            if not only and j.get("enabled") and _signal_name(j):
                sname = _signal_name(j)
                if sname not in taken:
                    taken[sname] = _take_signal(agent_dir, sname)
                sig = taken[sname]
                if sig is not None:
                    sig_triggered = True
                    sig_payload = sig.get("payload", "")

            if time_due and j.get("catchup_window_seconds") is not None:
                if now - float(j["next_run"]) > float(j["catchup_window_seconds"]):
                    _record_action(
                        j,
                        {
                            "kind": "skipped_catchup",
                            "status": "skipped",
                            "scheduled_at": j["next_run"],
                            "at": now,
                        },
                    )
                    _advance_next_run(j, now)
                    dirty = True
                    time_due = False

            running = _is_running(j, now)
            buffered_list = list(j.get("buffered_ticks") or [])
            buffered_due = bool(not only and j.get("enabled") and buffered_list and not running)

            if not (is_only or time_due or sig_triggered or buffered_due):
                continue

            policy = str(j.get("overlap_policy") or "SKIP").upper()
            if running:
                if policy == "SKIP":
                    if time_due:
                        _record_action(
                            j,
                            {
                                "kind": "skipped",
                                "status": "skipped",
                                "overlap_policy": "SKIP",
                                "scheduled_at": j.get("next_run"),
                                "at": now,
                            },
                        )
                        _advance_next_run(j, now)
                        dirty = True
                    continue
                if policy == "BUFFER_ONE":
                    sched_ts = j.get("next_run") if time_due else now
                    if not buffered_list:
                        j["buffered_ticks"] = [{"scheduled_at": sched_ts, "queued_at": now, "signal_payload": sig_payload}]
                        _record_action(
                            j,
                            {
                                "kind": "buffered",
                                "status": "buffered",
                                "overlap_policy": "BUFFER_ONE",
                                "scheduled_at": sched_ts,
                                "at": now,
                            },
                        )
                    else:
                        _record_action(
                            j,
                            {
                                "kind": "skipped",
                                "status": "dropped_buffer_full",
                                "overlap_policy": "BUFFER_ONE",
                                "scheduled_at": sched_ts,
                                "at": now,
                            },
                        )
                    if time_due:
                        _advance_next_run(j, now)
                    dirty = True
                    continue
                if policy == "BUFFER_ALL":
                    sched_ts = j.get("next_run") if time_due else now
                    j.setdefault("buffered_ticks", []).append(
                        {"scheduled_at": sched_ts, "queued_at": now, "signal_payload": sig_payload}
                    )
                    _record_action(
                        j,
                        {
                            "kind": "buffered",
                            "status": "buffered",
                            "overlap_policy": "BUFFER_ALL",
                            "scheduled_at": sched_ts,
                            "at": now,
                        },
                    )
                    if time_due:
                        _advance_next_run(j, now)
                    dirty = True
                    continue
                if policy in ("CANCEL_OTHER", "TERMINATE_OTHER"):
                    _abort_inprocess_runs(j)
                    sup_kind = "canceled" if policy == "CANCEL_OTHER" else "terminated"
                    old_acts = list(j.get("active_runs") or [])
                    if not old_acts and j.get("running_since"):
                        old_acts = [{"run_id": j.get("running_token")}]
                    for old_act in old_acts:
                        _record_action(
                            j,
                            {
                                "kind": sup_kind,
                                "status": sup_kind,
                                "overlap_policy": policy,
                                "run_id": old_act.get("run_id"),
                                "at": now,
                            },
                        )
                    j["active_runs"] = []
                    j.pop("running_since", None)
                    j.pop("running_token", None)
                    dirty = True
                # ALLOW_ALL falls through directly to dispatch alongside active runs

            # Not running (or ALLOW_ALL / superseded)
            if buffered_due:
                rem = j.get("remaining_actions")
                if policy == "BUFFER_ALL":
                    to_drain = buffered_list[: int(rem)] if rem is not None else buffered_list
                    j["buffered_ticks"] = buffered_list[len(to_drain):]
                    for tick in to_drain:
                        _queue_dispatch(
                            j,
                            due,
                            now,
                            scheduled_at=tick.get("scheduled_at"),
                            kind="buffered",
                            signal_payload=tick.get("signal_payload"),
                        )
                    dirty = True
                    if time_due and rem is not None and len(to_drain) >= int(rem):
                        continue
                else:
                    tick = buffered_list.pop(0)
                    j["buffered_ticks"] = buffered_list
                    _queue_dispatch(
                        j,
                        due,
                        now,
                        scheduled_at=tick.get("scheduled_at"),
                        kind="buffered",
                        signal_payload=tick.get("signal_payload"),
                    )
                    dirty = True
                    if time_due:
                        if policy == "BUFFER_ONE":
                            j["buffered_ticks"].append({"scheduled_at": j.get("next_run"), "queued_at": now, "signal_payload": None})
                            _advance_next_run(j, now)
                        continue
                    continue

            if is_only:
                _queue_dispatch(j, due, now, scheduled_at=now, kind="manual", only=True)
                dirty = True
            elif time_due:
                sched_at = j.get("next_run")
                if policy == "ALLOW_ALL":
                    _advance_next_run(j, now)
                _queue_dispatch(j, due, now, scheduled_at=sched_at, kind="scheduled")
                dirty = True
            elif sig_triggered:
                _queue_dispatch(j, due, now, scheduled_at=now, kind="signal", signal_payload=sig_payload)
                dirty = True

        if due or dirty:
            save_jobs(agent_dir, jobs)

    results: List[Dict[str, Any]] = []
    for job in due:
        # Respect remaining_actions across multi-item BUFFER_ALL batches
        if job.get("remaining_actions") is not None:
            with _file_lock(agent_dir):
                cur = next((x for x in load_jobs(agent_dir) if x["id"] == job["id"]), None)
                if cur is not None and cur.get("remaining_actions") is not None and int(cur["remaining_actions"]) <= 0:
                    continue
        results.append(_execute_dispatched_job(agent_dir, job, now, explicit_now=explicit_now))
    return results


# ------------------------------------------------------------------------------------------- backfill
def backfill(
    agent_dir: Path,
    job_id: str,
    start_ts: Union[float, int, datetime, str],
    end_ts: Union[float, int, datetime, str],
    *,
    execute: bool = True,
    overlap_policy: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Generate and execute (or queue) scheduled ticks for `job_id` across `[start_ts, end_ts]`."""
    with _file_lock(agent_dir):
        jobs = load_jobs(agent_dir)
        job = next((j for j in jobs if j["id"] == job_id or j["name"] == job_id), None)
        if job is None:
            raise ValueError(f"no job '{job_id}'")
        tz_name = job.get("timezone")
        s_ts = _parse_ts(start_ts, tz_name)
        e_ts = _parse_ts(end_ts, tz_name)
        if s_ts is None or e_ts is None or s_ts > e_ts:
            raise ValueError("backfill requires start_ts <= end_ts")

        sched = parse_schedule(job["schedule"], timezone=tz_name)
        ticks: List[float] = []
        if sched["kind"] == "once":
            if s_ts <= sched["at"] <= e_ts:
                ticks.append(sched["at"])
        elif sched["kind"] != "signal":
            cursor = s_ts - 0.001
            for _ in range(MAX_BACKFILL_TICKS):
                nxt = next_run(sched, cursor, timezone=tz_name, jitter_seconds=0.0)
                if nxt is None or nxt > e_ts:
                    break
                if job.get("start_at") is not None and nxt < float(job["start_at"]):
                    cursor = nxt
                    continue
                if job.get("end_at") is not None and nxt > float(job["end_at"]):
                    break
                ticks.append(nxt)
                cursor = nxt

        if not ticks:
            return []

        if job.get("remaining_actions") is not None:
            ticks = ticks[: max(0, int(job["remaining_actions"]))]
            if not ticks:
                return []

        now = time.time()
        policy = _validate_overlap_policy(overlap_policy or job.get("overlap_policy") or "SKIP")
        running = _is_running(job, now)

        if not execute:
            queued = [{"scheduled_at": t, "queued_at": now, "signal_payload": None} for t in ticks]
            job.setdefault("buffered_ticks", []).extend(queued)
            for t in ticks:
                _record_action(job, {"kind": "backfill_queued", "status": "buffered", "scheduled_at": t, "at": now})
            save_jobs(agent_dir, jobs)
            return [{"id": job["id"], "name": job["name"], "status": "queued", "scheduled_at": t} for t in ticks]

        if running:
            if policy == "SKIP":
                for t in ticks:
                    _record_action(job, {"kind": "backfill_skipped", "status": "skipped", "overlap_policy": "SKIP", "scheduled_at": t, "at": now})
                save_jobs(agent_dir, jobs)
                return []
            if policy == "BUFFER_ONE":
                if not job.get("buffered_ticks"):
                    job["buffered_ticks"] = [{"scheduled_at": ticks[0], "queued_at": now, "signal_payload": None}]
                    _record_action(job, {"kind": "backfill_buffered", "status": "buffered", "overlap_policy": "BUFFER_ONE", "scheduled_at": ticks[0], "at": now})
                save_jobs(agent_dir, jobs)
                return []
            if policy == "BUFFER_ALL":
                for t in ticks:
                    job.setdefault("buffered_ticks", []).append({"scheduled_at": t, "queued_at": now, "signal_payload": None})
                    _record_action(job, {"kind": "backfill_buffered", "status": "buffered", "overlap_policy": "BUFFER_ALL", "scheduled_at": t, "at": now})
                save_jobs(agent_dir, jobs)
                return []
            if policy in ("CANCEL_OTHER", "TERMINATE_OTHER"):
                _abort_inprocess_runs(job)
                job["active_runs"] = []
                job.pop("running_since", None)
                job.pop("running_token", None)

        due: List[Dict[str, Any]] = []
        for t in ticks:
            _queue_dispatch(job, due, now, scheduled_at=t, kind="backfill")
        save_jobs(agent_dir, jobs)

    results: List[Dict[str, Any]] = []
    for item in due:
        if item.get("remaining_actions") is not None:
            with _file_lock(agent_dir):
                cur = next((x for x in load_jobs(agent_dir) if x["id"] == item["id"]), None)
                if cur is not None and cur.get("remaining_actions") is not None and int(cur["remaining_actions"]) <= 0:
                    continue
        results.append(_execute_dispatched_job(agent_dir, item, time.time()))
    return results


# ------------------------------------------------------------------------------------------- capability
def _tools(session: Any) -> Dict[str, ToolDef]:
    agent = Path(session.agent_dir)

    def find(job_id: str) -> Dict[str, Any]:
        j = next((j for j in load_jobs(agent) if j["id"] == job_id or j["name"] == job_id), None)
        if j is None:
            raise ToolError(f"no job '{job_id}'. Jobs:\n{format_jobs(load_jobs(agent))}")
        return j

    def execute(_id, p, signal=None, on_update=None, ctx=None):
        action = str(p.get("action") or "list").lower()
        if action == "list":
            return text_result(format_jobs(load_jobs(agent)), {"jobs": len(load_jobs(agent))})
        if action == "create":
            prompt, schedule = str(p.get("prompt") or "").strip(), str(p.get("schedule") or "").strip()
            if not prompt or not schedule:
                raise ToolError("create needs prompt (a self-contained task) and schedule (`every 2h`, `0 9 * * 1-5`, `in 20m`)")
            from ..ai.models import model_key

            try:
                job = create_job(
                    agent,
                    str(p.get("name") or ""),
                    prompt,
                    schedule,
                    session.cwd,
                    str(session.base_profile.get("name") or ""),
                    model_key(session.model) if session.model else "",
                    deliver=str(p.get("deliver") or getattr(session, "gateway_target", "") or ""),
                    heartbeat=bool(p.get("heartbeat")),
                    overlap_policy=str(p.get("overlap_policy") or "SKIP"),
                    timezone=p.get("timezone"),
                    jitter_seconds=float(p.get("jitter_seconds") or 0.0),
                    catchup_window_seconds=p.get("catchup_window_seconds"),
                    remaining_actions=p.get("remaining_actions"),
                    start_at=p.get("start_at"),
                    end_at=p.get("end_at"),
                    pause_on_failure=bool(p.get("pause_on_failure", False)),
                )
            except ValueError as e:
                raise ToolError(str(e)) from None
            return text_result(
                f"Scheduled job {job['id']} \"{job['name']}\" ({job['schedule']}); next run {_when(job['next_run'])}.",
                {"id": job["id"], "next_run": job["next_run"]},
            )
        if action == "signal":
            try:
                waiting = send_signal(
                    agent,
                    str(p.get("name") or p.get("id") or ""),
                    p.get("payload") if p.get("workflow_id") else str(p.get("payload") or ""),
                    workflow_id=p.get("workflow_id"),
                )
            except (ValueError, KeyError) as e:
                raise ToolError(str(e)) from None
            if p.get("workflow_id"):
                return text_result(f"Signal sent to workflow {p['workflow_id']}.", {"waiting": waiting, "workflow_id": p["workflow_id"]})
            return text_result(f"Signal sent; {waiting} job(s) are waiting for it.", {"waiting": waiting})

        job = find(str(p.get("id") or p.get("name") or ""))
        if action == "backfill":
            if p.get("start_ts") is None or p.get("end_ts") is None:
                raise ToolError("backfill requires start_ts and end_ts")
            try:
                res = backfill(
                    agent,
                    job["id"],
                    p["start_ts"],
                    p["end_ts"],
                    execute=bool(p.get("execute", True)),
                    overlap_policy=p.get("overlap_policy"),
                )
            except ValueError as e:
                raise ToolError(str(e)) from None
            return text_result(f"Backfill for {job['name']}: {len(res)} tick(s) processed.", {"count": len(res), "results": res})

        if action == "run":
            r = run_due(agent, only=job["id"])
            if not r:
                raise ToolError("the job is already running")
            return text_result(f"Ran {job['name']}: {r[0]['status']}\n\n{r[0]['text'][:4000]}", {"file": r[0]["file"]}, r[0]["status"] != "ok")
        with _file_lock(agent):
            jobs = load_jobs(agent)
            if action == "remove":
                jobs = [j for j in jobs if j["id"] != job["id"]]
                msg = f"Removed job {job['id']} \"{job['name']}\"."
            elif action in ("pause", "resume"):
                for j in jobs:
                    if j["id"] == job["id"]:
                        j["enabled"] = action == "resume"
                        j.pop("paused_reason", None)
                        if j["enabled"]:
                            _advance_next_run(j, time.time())
                msg = f"Job {job['id']} is now {'on' if action == 'resume' else 'off'}."
            else:
                raise ToolError("action must be create, list, run, pause, resume, remove, signal, or backfill")
            save_jobs(agent, jobs)
        return text_result(msg, {"id": job["id"]})

    return {
        "cronjob": ToolDef(
            name="cronjob",
            label="Schedule",
            description="Schedule a prompt to run later or repeatedly in a fresh unattended session. Actions: create "
            "(prompt, schedule, name?), list, run (id), pause (id), resume (id), remove (id), signal, backfill. Schedules: "
            "`every 30m`, `every 1d`, cron `0 9 * * 1-5`, `in 20m`, an ISO time, or `on <signal>` to wait for an "
            "event (send it with action=signal, name, payload, or workflow_id). The prompt must be "
            "self-contained: the scheduled run does not see this conversation.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "list", "run", "pause", "resume", "remove", "signal", "backfill"]},
                    "prompt": {"type": "string"},
                    "schedule": {"type": "string"},
                    "name": {"type": "string"},
                    "id": {"type": "string"},
                    "deliver": {"type": "string", "description": "send results to a chat, e.g. telegram:123456 (optional)"},
                    "heartbeat": {"type": "boolean", "description": "a recurring check that reports only when something needs attention"},
                    "payload": {"description": "text/JSON payload for action=signal"},
                    "workflow_id": {"type": "string", "description": "target active workflow_id when action=signal"},
                    "overlap_policy": {"type": "string", "enum": list(OVERLAP_POLICIES)},
                    "timezone": {"type": "string"},
                    "jitter_seconds": {"type": "number"},
                    "catchup_window_seconds": {"type": "number"},
                    "remaining_actions": {"type": "integer"},
                    "start_at": {"type": "string"},
                    "end_at": {"type": "string"},
                    "pause_on_failure": {"type": "boolean"},
                    "start_ts": {"description": "backfill interval start (epoch or ISO)"},
                    "end_ts": {"description": "backfill interval end (epoch or ISO)"},
                    "execute": {"type": "boolean"},
                },
                "required": ["action"],
            },
            execute=execute,
            prompt_snippet="Schedule prompts to run later or repeatedly",
        )
    }


def _start_ticker(session: Any) -> str:
    _unload(session)
    stop = threading.Event()
    session._cron_stop = stop
    agent = Path(session.agent_dir)

    def loop() -> None:
        while not stop.wait(TICK_SECONDS):
            try:
                for r in run_due(agent):
                    session._notify(
                        {
                            "type": "notice",
                            "level": "info" if r["status"] == "ok" else "warning",
                            "message": f"Scheduled job \"{r['name']}\" finished ({r['status']}). Output: {r['file']}",
                        }
                    )
            except Exception:
                pass

    if getattr(session.ui, "has_ui", False):  # only a session that stays open is a useful clock
        threading.Thread(target=loop, daemon=True, name="omni-cron").start()
    return ""


def _unload(session: Any) -> None:
    stop = getattr(session, "_cron_stop", None)
    if stop is not None:
        stop.set()
    session._cron_stop = None


CAPABILITIES = [
    Capability(
        "scheduler",
        "Scheduled jobs",
        "Run prompts on a schedule (intervals, cron, one-shot) in fresh unattended sessions.",
        "Hermes cronjob, OpenClaw cron",
        tools=_tools,
        prompt=_start_ticker,
        commands=lambda s: {"cron": ("List scheduled jobs", lambda _a: format_jobs(load_jobs(Path(s.agent_dir))))},
        unload=_unload,
    )
]


def cli(argv: List[str], agent_dir: Path) -> int:
    """`omni cron list | run [id] | remove <id> | signal <name> [payload]` without opening a session."""
    sub = argv[0] if argv else "list"
    if sub == "list":
        print(format_jobs(load_jobs(agent_dir)))
        return 0
    if sub == "run":
        results = run_due(agent_dir, only=argv[1] if len(argv) > 1 else None)
        for r in results:
            print(f"{r['name']}: {r['status']} -> {r['file']}")
        if not results:
            print("Nothing is due.")
        return 0 if all(r["status"] == "ok" for r in results) else 1
    if sub == "signal" and len(argv) > 1:
        wf_id = None
        rest = list(argv[2:])
        if "--workflow" in rest:
            idx = rest.index("--workflow")
            if idx + 1 < len(rest):
                wf_id = rest[idx + 1]
                del rest[idx : idx + 2]
        try:
            n = send_signal(agent_dir, argv[1], " ".join(rest), workflow_id=wf_id)
        except (ValueError, KeyError) as e:
            print(e)
            return 2
        if wf_id:
            print(f"Signal '{argv[1]}' sent to workflow '{wf_id}'.")
        else:
            print(f"Signal '{argv[1]}' sent; {n} job(s) are waiting for it." + ("" if n else " (none yet: it stays queued)"))
        return 0
    if sub == "remove" and len(argv) > 1:
        with _file_lock(agent_dir):
            jobs = load_jobs(agent_dir)
            kept = [j for j in jobs if j["id"] != argv[1]]
            save_jobs(agent_dir, kept)
        print("Removed." if len(kept) < len(jobs) else f"No job {argv[1]}.")
        return 0
    if sub == "backfill" and len(argv) >= 4:
        try:
            res = backfill(agent_dir, argv[1], argv[2], argv[3])
        except ValueError as e:
            print(e)
            return 2
        print(f"Backfilled {len(res)} run(s).")
        return 0 if all(r["status"] == "ok" for r in res) else 1
    print("usage: omni cron list | run [id] | remove <id> | signal <name> [payload] | backfill <id> <start> <end>")
    return 2
