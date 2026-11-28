"""`tracing`: Langfuse v4 observability for every run (OTLP/HTTP + legacy ingestion fallback, async queue, nested spans).

Each user message opens a **trace** with first-class `userId`, `sessionId`, `environment`, `release`, `tags`,
and `metadata`. Model calls become `GENERATION` observations (capturing input messages, `completionStartTime` TTFT,
`modelParameters`, `promptName`/`promptVersion`, `cacheWrite`, and itemized `cost_details` via `src.pi.pricing`),
tool calls become `TOOL` spans, and `child_span(...)` attaches nested `AGENT`/`SPAN`/`EVALUATOR`/`GUARDRAIL`/`EVENT`
observations (including subagent runs).

Traces are always persisted locally:
    <agent-dir>/traces/<session-id>.jsonl
    <agent-dir>/traces/media/<sha256>.<ext>   (content-addressed multimodal blocks)

When `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set, traces and scores are queued to a bounded
background batch exporter supporting:
- `protocol`: `"auto"` (default), `"otlp"`, or `"ingestion"` (`profile["tracing"]["protocol"]` or `LANGFUSE_PROTOCOL`).
- Direct OTLP/HTTP JSON (`POST {host}/api/public/otel/v1/traces`, optional gzip) + `POST {host}/api/public/scores`.
- Automatic upgrade from `/api/public/ingestion` to OTLP when a Langfuse v4 server returns 403/404/410 or
  `"legacy_ingestion": false`.
- 4.5 MB payload splitting, exponential backoff + `Retry-After` on 429/5xx, and `flush(timeout=5.0)` on shutdown/atexit.
"""
from __future__ import annotations

import atexit
import base64
import collections
import contextlib
import gzip
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple, Union

from . import Capability

MAX_FIELD = 2000
MAX_PAYLOAD_BYTES = 4_500_000
DEFAULT_HOST = "https://cloud.langfuse.com"

_ACTIVE_TRACERS: "weakref.WeakSet[Tracer]" = weakref.WeakSet()
_TRACER_REG_LOCK = threading.Lock()
_SPAN_STACKS: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
_SPAN_STACK_LOCK = threading.Lock()

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "application/pdf": ".pdf",
}

_SCORE_DATA_TYPES = {"NUMERIC", "CATEGORICAL", "BOOLEAN", "CORRECTION", "TEXT"}


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


def _ns(ts: float) -> str:
    return str(int(float(ts) * 1_000_000_000))


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _otel_trace_id(tid: str) -> str:
    h = "".join(c for c in str(tid or "").lower() if c in "0123456789abcdef")
    if len(h) == 32 and h != "0" * 32:
        return h
    return hashlib.sha256(str(tid).encode("utf-8")).hexdigest()[:32]


def _otel_span_id(sid: Optional[str]) -> str:
    h = "".join(c for c in str(sid or "").lower() if c in "0123456789abcdef")
    if len(h) == 16 and h != "0" * 16:
        return h
    return hashlib.sha256(str(sid).encode("utf-8")).hexdigest()[:16]


def _detect_git_sha(cwd: Optional[str]) -> Optional[str]:
    if not cwd:
        return None
    cur = Path(cwd).resolve()
    for parent in [cur] + list(cur.parents):
        git_dir = parent / ".git"
        if git_dir.is_file():
            try:
                txt = git_dir.read_text(encoding="utf-8", errors="ignore").strip()
                if txt.startswith("gitdir:"):
                    git_dir = (parent / txt.split(":", 1)[1].strip()).resolve()
            except OSError:
                return None
        if git_dir.is_dir():
            head = git_dir / "HEAD"
            try:
                val = head.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return None
            if val.startswith("ref:"):
                ref = git_dir / val.split(":", 1)[1].strip()
                try:
                    return ref.read_text(encoding="utf-8", errors="ignore").strip()[:12] or None
                except OSError:
                    return None
            return val[:12] or None
    return None


def _store_media_bytes(agent_dir: Path, raw_bytes: bytes, mime_type: str) -> str:
    sha = hashlib.sha256(raw_bytes).hexdigest()
    ext = _MIME_EXT.get(mime_type.lower(), ".bin")
    media_dir = Path(agent_dir) / "traces" / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    target = media_dir / f"{sha}{ext}"
    if not target.exists():
        tmp = media_dir / f".{sha}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, target)
    return f"@@@langfuseMedia:type={mime_type}|id={sha}|source=local@@@"


def _decode_data_uri_or_b64(data: str, default_mime: str) -> Tuple[bytes, str]:
    s = str(data or "")
    mime = default_mime
    if s.startswith("data:") and ";base64," in s:
        header, b64 = s.split(";base64,", 1)
        mime = header[5:].split(";")[0] or default_mime
        s = b64
    try:
        return base64.b64decode(s, validate=False), mime
    except Exception:
        return s.encode("utf-8", errors="replace"), mime


def sanitize_media(value: Any, agent_dir: Path, keep_content: bool = True) -> Any:
    """Replace inline base64 image/audio blocks with `@@@langfuseMedia:...@@@` references (or redact if disabled)."""
    if isinstance(value, list):
        return [sanitize_media(item, agent_dir, keep_content=keep_content) for item in value]
    if not isinstance(value, dict):
        return value
    btype = value.get("type")
    if btype in ("image", "audio"):
        raw = str(value.get("data") or "")
        mime = str(value.get("mimeType") or ("image/png" if btype == "image" else "audio/wav"))
        if not keep_content:
            return {"type": btype, "mimeType": mime, "chars": len(raw)}
        if raw.startswith("@@@langfuseMedia:"):
            return dict(value)
        raw_bytes, resolved_mime = _decode_data_uri_or_b64(raw, mime)
        try:
            ref = _store_media_bytes(agent_dir, raw_bytes, resolved_mime)
        except OSError:
            ref = f"@@@langfuseMedia:type={resolved_mime}|id={hashlib.sha256(raw_bytes).hexdigest()}|source=local@@@"
        out = dict(value)
        out["mimeType"] = resolved_mime
        out["data"] = ref
        return out
    if btype == "image_url" and isinstance(value.get("image_url"), dict):
        url = str(value["image_url"].get("url") or "")
        if url.startswith("data:") and ";base64," in url:
            if not keep_content:
                return {"type": "image_url", "chars": len(url)}
            raw_bytes, resolved_mime = _decode_data_uri_or_b64(url, "image/png")
            ref = _store_media_bytes(agent_dir, raw_bytes, resolved_mime)
            return {"type": "image_url", "image_url": {**value["image_url"], "url": ref}}
    if btype == "input_audio" and isinstance(value.get("input_audio"), dict):
        ia = value["input_audio"]
        raw = str(ia.get("data") or "")
        fmt = str(ia.get("format") or "wav")
        mime = f"audio/{fmt}" if "/" not in fmt else fmt
        if not keep_content:
            return {"type": "input_audio", "chars": len(raw)}
        raw_bytes, resolved_mime = _decode_data_uri_or_b64(raw, mime)
        ref = _store_media_bytes(agent_dir, raw_bytes, resolved_mime)
        return {"type": "input_audio", "input_audio": {**ia, "data": ref}}
    return {k: sanitize_media(v, agent_dir, keep_content=keep_content) for k, v in value.items()}


def _otel_attr(key: str, val: Any) -> Optional[Dict[str, Any]]:
    if val is None:
        return None
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    if isinstance(val, float):
        return {"key": key, "value": {"doubleValue": val}}
    if isinstance(val, (dict, list)):
        return {"key": key, "value": {"stringValue": json.dumps(val, ensure_ascii=False, default=str)}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _attrs(pairs: List[Tuple[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for k, v in pairs:
        a = _otel_attr(k, v)
        if a is not None:
            out.append(a)
    return out


# ---------------------------------------------------------------------------
# Score Configs & Validation
# ---------------------------------------------------------------------------

def _score_configs_path(agent_dir: Union[str, Path]) -> Path:
    return Path(agent_dir) / "traces" / "score_configs.json"


def get_score_configs(agent_dir: Union[str, Path]) -> Dict[str, Dict[str, Any]]:
    p = _score_configs_path(agent_dir)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def create_score_config(
    agent_dir: Union[str, Path],
    name: str,
    data_type: str = "NUMERIC",
    *,
    config_id: Optional[str] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    categories: Optional[List[Dict[str, Any]]] = None,
    description: str = "",
) -> Dict[str, Any]:
    """Create and persist a local Langfuse-compatible score config under `<agent-dir>/traces/score_configs.json`."""
    dt = str(data_type or "NUMERIC").strip().upper()
    if dt not in ("NUMERIC", "CATEGORICAL", "BOOLEAN", "TEXT"):
        raise ValueError(f"unsupported score config dataType '{data_type}'")
    cid = config_id or uuid.uuid4().hex
    cfg: Dict[str, Any] = {
        "id": cid,
        "name": str(name).strip(),
        "dataType": dt,
        "description": str(description or ""),
        "minValue": min_value,
        "maxValue": max_value,
        "categories": list(categories) if categories is not None else None,
        "createdAt": _iso(time.time()),
    }
    p = _score_configs_path(agent_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    all_cfgs = get_score_configs(agent_dir)
    all_cfgs[cid] = cfg
    p.write_text(json.dumps(all_cfgs, indent=2, ensure_ascii=False), encoding="utf-8")
    return cfg


def validate_score_against_config(
    name: str,
    value: Any,
    data_type: str,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, Optional[str], str]:
    """Validate and normalize `(value, stringValue, dataType)` against an optional Score Config."""
    dt = str((config or {}).get("dataType") or data_type or "NUMERIC").strip().upper()
    if dt not in _SCORE_DATA_TYPES:
        raise ValueError(f"unsupported score dataType '{dt}'")
    if config and config.get("name") and str(config["name"]) != str(name):
        raise ValueError(f"score name '{name}' does not match config name '{config['name']}'")

    if dt == "NUMERIC":
        num = float(value)
        if config:
            mn = config.get("minValue")
            mx = config.get("maxValue")
            if mn is not None and num < float(mn):
                raise ValueError(f"score {num} below minValue {mn}")
            if mx is not None and num > float(mx):
                raise ValueError(f"score {num} above maxValue {mx}")
        return num, None, dt

    if dt == "BOOLEAN":
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes"):
                b = 1.0
            elif low in ("false", "0", "no"):
                b = 0.0
            else:
                raise ValueError(f"invalid boolean score value {value!r}")
        else:
            num = float(value)
            if num not in (0.0, 1.0):
                raise ValueError(f"boolean score value must be 0 or 1, got {value!r}")
            b = num
        return int(b), ("True" if b == 1.0 else "False"), dt

    if dt == "CATEGORICAL":
        sval = str(value)
        num_val: Any = 0.0
        cats = (config or {}).get("categories") or []
        if cats:
            cat_map = {str(c["label"]): c["value"] for c in cats if isinstance(c, dict) and "label" in c}
            if sval not in cat_map:
                raise ValueError(f"categorical value {sval!r} not in allowed categories {sorted(cat_map)}")
            num_val = cat_map[sval]
        return num_val, sval, dt

    if dt == "CORRECTION":
        sval = str(value)
        return 0.0, sval, dt

    # TEXT
    sval = str(value)
    if not (1 <= len(sval) <= 500):
        raise ValueError("TEXT score must be 1..500 characters")
    return None, sval, dt


def build_score_payload(score: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a local score record into a Langfuse `/api/public/scores` request item."""
    dt = str(score.get("dataType") or "NUMERIC").upper()
    if dt in ("CATEGORICAL", "TEXT", "CORRECTION"):
        api_val = score.get("stringValue") if score.get("stringValue") is not None else score.get("value")
    elif dt == "BOOLEAN":
        api_val = 1 if float(score.get("value") or 0) >= 0.5 else 0
    else:
        api_val = float(score.get("value") or 0.0)
    body: Dict[str, Any] = {
        "id": score["id"],
        "name": score["name"],
        "value": api_val,
        "dataType": dt,
        "timestamp": _iso(score.get("at") or time.time()),
    }
    for key in ("traceId", "observationId", "sessionId", "datasetRunId", "configId", "environment", "metadata"):
        if score.get(key) is not None:
            body[key] = score[key]
    if score.get("comment"):
        body["comment"] = score["comment"]
    if score.get("source"):
        body["source"] = score["source"]
    return body


# ---------------------------------------------------------------------------
# Span hierarchy helpers (`child_span`, `get_active_span_id`)
# ---------------------------------------------------------------------------

def _session_key(session: Any) -> int:
    return id(session)


def get_active_span_id(session: Any) -> Optional[str]:
    """Return the active `child_span` observation ID on the current thread for `session`, or None."""
    key = (_session_key(session), threading.get_ident())
    with _SPAN_STACK_LOCK:
        stack = _SPAN_STACKS.get(key)
        return stack[-1]["id"] if stack else None


@contextlib.contextmanager
def child_span(
    parent_session: Any,
    name: str,
    obs_type: str = "AGENT",
    metadata: Optional[Dict[str, Any]] = None,
    input_data: Any = None,
    parent_span_id: Optional[str] = None,
) -> Iterator[Dict[str, Any]]:
    """Attach a nested observation (`AGENT`, `TOOL`, `SPAN`, `EVENT`, `EVALUATOR`, `GUARDRAIL`) to the active trace."""
    tr_obj = tracer_of(parent_session) if parent_session is not None else None
    tid = threading.get_ident()
    skey = (_session_key(parent_session), tid) if parent_session is not None else (0, tid)
    with _SPAN_STACK_LOCK:
        stack = _SPAN_STACKS.setdefault(skey, [])
        inherited_parent = parent_span_id or (stack[-1]["id"] if stack else None)

    otype = str(obs_type or "SPAN").strip().upper()
    norm_type = "generation" if otype == "GENERATION" else "event" if otype == "EVENT" else "span"
    now = time.time()
    obs: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:16],
        "type": norm_type,
        "obsType": otype,
        "name": str(name),
        "start": now,
        "end": now,
        "parentObservationId": inherited_parent,
        "input": tr_obj.clip(input_data) if (tr_obj and input_data is not None) else input_data,
        "output": None,
        "metadata": dict(metadata or {}),
        "error": False,
    }
    if tr_obj is not None and tr_obj.current is not None:
        with tr_obj._lock:
            tr_obj.current["observations"].append(obs)
    with _SPAN_STACK_LOCK:
        _SPAN_STACKS.setdefault(skey, []).append(obs)
    try:
        yield obs
    except Exception as exc:
        obs["error"] = True
        obs["statusMessage"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        obs["end"] = time.time()
        with _SPAN_STACK_LOCK:
            stack = _SPAN_STACKS.get(skey)
            if stack and stack[-1] is obs:
                stack.pop()
            elif stack and obs in stack:
                stack.remove(obs)
            if stack is not None and not stack:
                _SPAN_STACKS.pop(skey, None)


def attach_child_session(
    parent_session: Any,
    child_session: Any,
    parent_span_id: Optional[str] = None,
) -> Callable[[], None]:
    """Forward `child_session` generation & tool events into `parent_session`'s active trace under `parent_span_id`."""
    parent_tracer = tracer_of(parent_session)
    if parent_tracer is None or parent_tracer.current is None:
        return lambda: None
    pid = parent_span_id or get_active_span_id(parent_session)
    state: Dict[str, Any] = {"gen_start": time.time(), "first_token": None, "tools": {}}

    def on_child_event(ev: Dict[str, Any]) -> None:
        if parent_tracer.current is None:
            return
        t, now = ev.get("type"), time.time()
        try:
            if t == "message_start" and (ev.get("message") or {}).get("role") in (None, "assistant"):
                state["gen_start"] = now
                state["first_token"] = None
            elif t == "message_update" and state["first_token"] is None:
                state["first_token"] = now
            elif t == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
                m = ev["message"]
                u = m.get("usage") or {}
                from .. import pricing as pricing_mod
                priced = pricing_mod.match_model_price(m.get("model"), u, provider=m.get("provider"), agent_dir=parent_session.agent_dir)
                usage_det = priced["usage_details"]
                raw_cost = u.get("cost") if isinstance(u.get("cost"), dict) else {}
                total_cost = float(priced["cost_details"]["total"]) if priced["matched_model"] else float(raw_cost.get("total") or 0.0)
                obs = {
                    "id": uuid.uuid4().hex[:16],
                    "type": "generation",
                    "obsType": "GENERATION",
                    "name": f"{m.get('provider')}/{m.get('model')}",
                    "model": m.get("model"),
                    "provider": m.get("provider"),
                    "start": state["gen_start"] or now,
                    "end": now,
                    "completionStartTime": state["first_token"],
                    "parentObservationId": pid,
                    "input": parent_tracer.clip([e["message"] for e in child_session.sessions.get_branch() if e.get("type") == "message"][-6:]),
                    "modelParameters": {"thinkingLevel": getattr(child_session, "thinking_level", "off")},
                    "usage": {
                        "input": usage_det["input"],
                        "output": usage_det["output"],
                        "cacheRead": usage_det["cache_read"],
                        "cacheWrite": usage_det["cache_write"],
                        "reasoning": usage_det["reasoning"],
                        "total": u.get("totalTokens", usage_det["input"] + usage_det["output"]),
                    },
                    "costDetails": priced["cost_details"] if priced["matched_model"] else {"total": total_cost},
                    "cost": total_cost,
                    "stopReason": m.get("stopReason"),
                    "output": parent_tracer.clip(_text(m.get("content"))),
                    "toolCalls": [b.get("name") for b in m.get("content") or [] if b.get("type") == "toolCall"],
                    "error": m.get("errorMessage"),
                }
                with parent_tracer._lock:
                    if parent_tracer.current is not None:
                        parent_tracer.current["observations"].append(obs)
                state["gen_start"] = now
                state["first_token"] = None
            elif t == "tool_execution_start":
                state["tools"][str(ev.get("toolCallId"))] = {"id": uuid.uuid4().hex[:16], "start": now, "name": ev.get("toolName"), "args": ev.get("args")}
            elif t == "tool_execution_end":
                st = state["tools"].pop(str(ev.get("toolCallId")), {"id": uuid.uuid4().hex[:16], "start": now, "name": ev.get("toolName"), "args": ev.get("args")})
                result = ev.get("result") or {}
                obs = {
                    "id": st["id"],
                    "type": "span",
                    "obsType": "TOOL",
                    "name": f"tool:{st['name']}",
                    "start": st["start"],
                    "end": now,
                    "parentObservationId": pid,
                    "input": parent_tracer.clip(st.get("args") or {}),
                    "output": parent_tracer.clip(_text(result.get("content"))),
                    "error": bool(ev.get("isError")),
                }
                with parent_tracer._lock:
                    if parent_tracer.current is not None:
                        parent_tracer.current["observations"].append(obs)
                state["gen_start"] = now
        except Exception:
            pass

    return child_session.subscribe(on_child_event)


# ---------------------------------------------------------------------------
# Bounded Async Batch Exporter
# ---------------------------------------------------------------------------

class _BatchExportQueue:
    """Bounded async batch queue with 4.5MB payload splitting, 429/5xx backoff + Retry-After, and flush()."""

    def __init__(self, tracer: "Tracer", max_size: int = 1000, batch_size: int = 20, flush_interval: float = 0.05):
        self._tracer = tracer
        self._queue: Deque[Tuple[str, Any]] = collections.deque(maxlen=max(1, int(max_size)))
        self._batch_size = max(1, int(batch_size))
        self._flush_interval = max(0.01, float(flush_interval))
        self._cond = threading.Condition()
        self._worker: Optional[threading.Thread] = None
        self._in_flight = False
        self._stop = False
        self._dropped = 0
        self._flush_requested = False

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, daemon=True, name="omni-langfuse")
            self._worker.start()

    def enqueue(self, kind: str, item: Any) -> None:
        with self._cond:
            if len(self._queue) == self._queue.maxlen:
                self._dropped += 1
            self._queue.append((kind, item))
            self._ensure_worker()
            self._cond.notify_all()

    def pending_count(self) -> int:
        with self._cond:
            return len(self._queue) + (1 if self._in_flight else 0)

    def flush(self, timeout: float = 5.0) -> bool:
        with self._cond:
            if not self._queue and not self._in_flight:
                return True
            self._flush_requested = True
            self._ensure_worker()
            self._cond.notify_all()
            deadline = time.monotonic() + max(0.0, timeout)
            while self._queue or self._in_flight:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self._flush_requested = False
                    return False
                self._cond.wait(timeout=rem)
            self._flush_requested = False
            return True

    def close(self, timeout: float = 5.0) -> bool:
        ok = self.flush(timeout=timeout)
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        return ok

    def _run(self) -> None:
        while True:
            batch: List[Tuple[str, Any]] = []
            with self._cond:
                if not self._queue and not self._stop:
                    self._cond.wait(timeout=self._flush_interval)
                if self._stop and not self._queue:
                    return
                if not self._queue:
                    continue
                if not self._flush_requested and len(self._queue) < self._batch_size:
                    # Short coalesce wait when queue has < batch_size and not flushing.
                    self._cond.wait(timeout=self._flush_interval)
                while self._queue and len(batch) < self._batch_size:
                    batch.append(self._queue.popleft())
                self._in_flight = True
            try:
                self._dispatch_batch(batch)
            except Exception:
                pass
            finally:
                with self._cond:
                    self._in_flight = False
                    self._cond.notify_all()

    def _dispatch_batch(self, items: List[Tuple[str, Any]]) -> None:
        if not items:
            return
        traces = [payload for kind, payload in items if kind == "trace"]
        scores = [payload for kind, payload in items if kind == "score"]
        legacy_batches = [payload for kind, payload in items if kind == "batch"]

        if traces:
            self._tracer._export_traces_batch(traces)
        if legacy_batches:
            flat = [ev for b in legacy_batches for ev in b]
            if flat:
                self._tracer.post(flat)
        if scores:
            self._tracer._export_scores_batch(scores)


# ---------------------------------------------------------------------------
# Tracer
# ---------------------------------------------------------------------------

class Tracer:
    def __init__(self, session: Any):
        self.session = session
        opt = session.profile.get("tracing") if isinstance(session.profile.get("tracing"), dict) else {}
        self._opt = dict(opt)
        self.keep_content = opt.get("content", True) is not False
        self.current: Optional[Dict[str, Any]] = None
        self.last: Optional[Dict[str, Any]] = None
        self._gen_start = 0.0
        self._gen_first_token: Optional[float] = None
        self._gen_input: Any = None
        self._gen_model_params: Dict[str, Any] = {}
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._export_error_reported = False
        self._upgraded_to_otlp = False
        self._lock = threading.RLock()
        self._max_payload_bytes = int(opt.get("max_payload_bytes") or MAX_PAYLOAD_BYTES)
        self._max_retries = int(opt.get("max_retries", 3))
        self._retry_base_delay = float(opt.get("retry_base_delay", 0.1))
        self._queue = _BatchExportQueue(
            self,
            max_size=int(opt.get("max_queue_size", 1000)),
            batch_size=int(opt.get("batch_size", 20)),
            flush_interval=float(opt.get("flush_interval", 0.05)),
        )
        self.unsubscribe = session.subscribe(self.on_event)
        with _TRACER_REG_LOCK:
            _ACTIVE_TRACERS.add(self)

    # --- configuration helpers
    def _effective_protocol(self) -> str:
        raw = str(self._opt.get("protocol") or os.environ.get("LANGFUSE_PROTOCOL") or "auto").strip().lower()
        if raw in ("otlp", "ingestion"):
            return raw
        if self._upgraded_to_otlp:
            return "otlp"
        if self._opt.get("otlp_endpoint") or os.environ.get("LANGFUSE_OTLP_ENDPOINT"):
            return "otlp"
        return "ingestion"

    def _host_and_auth(self) -> Tuple[str, str]:
        host = (
            self._opt.get("host")
            or os.environ.get("LANGFUSE_HOST")
            or os.environ.get("LANGFUSE_BASE_URL")
            or DEFAULT_HOST
        ).rstrip("/")
        pk = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        sk = os.environ.get("LANGFUSE_SECRET_KEY", "")
        auth = base64.b64encode(f"{pk}:{sk}".encode()).decode()
        return host, auth

    def _otlp_url(self) -> str:
        ep = str(self._opt.get("otlp_endpoint") or os.environ.get("LANGFUSE_OTLP_ENDPOINT") or "").strip()
        if ep:
            parsed = urllib.parse.urlparse(ep)
            if not parsed.path or parsed.path == "/":
                return ep.rstrip("/") + "/api/public/otel/v1/traces"
            return ep
        host, _ = self._host_and_auth()
        return host + "/api/public/otel/v1/traces"

    def _scores_url(self) -> str:
        host_env = self._opt.get("host") or os.environ.get("LANGFUSE_HOST") or os.environ.get("LANGFUSE_BASE_URL")
        if host_env:
            return host_env.rstrip("/") + "/api/public/scores"
        ep = str(self._opt.get("otlp_endpoint") or os.environ.get("LANGFUSE_OTLP_ENDPOINT") or "").strip()
        if ep:
            p = urllib.parse.urlparse(ep)
            if p.scheme and p.netloc:
                return f"{p.scheme}://{p.netloc}/api/public/scores"
        return DEFAULT_HOST + "/api/public/scores"

    def _use_gzip(self) -> bool:
        if "gzip" in self._opt:
            return bool(self._opt["gzip"])
        return os.environ.get("LANGFUSE_OTLP_GZIP", "").strip().lower() in ("1", "true", "yes")

    def _clip_raw(self, value: Any) -> Any:
        if not self.keep_content:
            s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            return {"chars": len(s)}
        cleaned = sanitize_media(value, Path(self.session.agent_dir), keep_content=True)
        if isinstance(cleaned, str):
            return cleaned if len(cleaned) <= MAX_FIELD else cleaned[:MAX_FIELD] + f"… [{len(cleaned) - MAX_FIELD} more chars]"
        s = json.dumps(cleaned, ensure_ascii=False, default=str)
        if len(s) <= MAX_FIELD:
            return cleaned
        return s[:MAX_FIELD] + f"… [{len(s) - MAX_FIELD} more chars]"

    def clip(self, value: Any) -> Any:
        if not self.keep_content:
            return {"chars": len(value if isinstance(value, str) else json.dumps(value, default=str))}
        cleaned = sanitize_media(value, Path(self.session.agent_dir), keep_content=True)
        s = cleaned if isinstance(cleaned, str) else json.dumps(cleaned, ensure_ascii=False, default=str)
        return s if len(s) <= MAX_FIELD else s[:MAX_FIELD] + f"… [{len(s) - MAX_FIELD} more chars]"

    def _trace_context_fields(self) -> Dict[str, Any]:
        opt = self._opt
        s = self.session
        user_id = opt.get("userId") or opt.get("user_id") or os.environ.get("LANGFUSE_USER_ID") or os.environ.get("OMNI_USER_ID")
        env = (
            opt.get("environment")
            or os.environ.get("LANGFUSE_ENVIRONMENT")
            or os.environ.get("LANGFUSE_TRACING_ENVIRONMENT")
        )
        release = opt.get("release") or os.environ.get("LANGFUSE_RELEASE") or _detect_git_sha(getattr(s, "cwd", None))
        tags = ["omni", f"profile:{s.profile.get('name')}"]
        extra_tags = list(opt.get("tags") or [])
        env_tags = os.environ.get("LANGFUSE_TAGS", "")
        if env_tags:
            extra_tags.extend(t.strip() for t in env_tags.split(",") if t.strip())
        for t in extra_tags:
            if t and t not in tags:
                tags.append(str(t))
        extra_meta = dict(opt.get("metadata") or {})
        session_meta = getattr(s, "trace_metadata", None)
        if isinstance(session_meta, dict):
            extra_meta.update(session_meta)
        out: Dict[str, Any] = {"tags": tags, "extraMetadata": extra_meta}
        if user_id:
            out["userId"] = str(user_id)
        if env:
            out["environment"] = str(env)
        if release:
            out["release"] = str(release)
        return out

    def _capture_generation_input(self) -> Any:
        s = self.session
        branch_msgs = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message"]
        if not self.keep_content:
            return {"chars": len(json.dumps(branch_msgs, ensure_ascii=False, default=str)), "messages": len(branch_msgs)}
        agent_dir = Path(s.agent_dir)
        captured: List[Dict[str, Any]] = []
        sys_prompt = getattr(s, "last_system_prompt", "") or ""
        if sys_prompt:
            captured.append({"role": "system", "content": self.clip(sys_prompt)})
        for msg in branch_msgs[-12:]:
            role = msg.get("role")
            raw_c = msg.get("content")
            if isinstance(raw_c, list):
                c = sanitize_media(raw_c, agent_dir, keep_content=True)
                # Clip individual text blocks so trace stays compact
                clipped_blocks = []
                for b in c:
                    if isinstance(b, dict) and b.get("type") == "text":
                        clipped_blocks.append({**b, "text": self.clip(b.get("text", ""))})
                    else:
                        clipped_blocks.append(b)
                captured.append({"role": role, "content": clipped_blocks})
            else:
                captured.append({"role": role, "content": self.clip(raw_c)})
        return captured

    def _capture_model_parameters(self, msg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        s = self.session
        params: Dict[str, Any] = {}
        tl = (msg or {}).get("thinkingLevel") or getattr(s, "thinking_level", None)
        if tl:
            params["thinkingLevel"] = tl
        m = getattr(s, "model", None) or {}
        if m.get("maxTokens"):
            params["maxTokens"] = m["maxTokens"]
        for k in ("service_tier", "speed", "temperature"):
            v = self._opt.get(k) or m.get(k)
            if v is not None:
                params[k] = v
        return params

    # --- event handling
    def on_event(self, ev: Dict[str, Any]) -> None:
        t, now = ev.get("type"), time.time()
        try:
            if t == "agent_start" and self.current is None:
                s = self.session
                users = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message" and e["message"].get("role") == "user"]
                last_user = users[-1]["content"] if users else ""
                ctx_fields = self._trace_context_fields()
                if not self.keep_content:
                    trace_input = self.clip(_text(last_user))
                else:
                    # Keep string for plain text (backwards compat), or structured list with media refs if non-text blocks exist.
                    has_media = isinstance(last_user, list) and any(
                        isinstance(b, dict) and b.get("type") in ("image", "audio", "image_url", "input_audio") for b in last_user
                    )
                    trace_input = sanitize_media(last_user, Path(s.agent_dir), keep_content=True) if has_media else self.clip(_text(last_user))
                self.current = {
                    "id": uuid.uuid4().hex,
                    "rootObservationId": uuid.uuid4().hex[:16],
                    "sessionId": s.sessions.session_id,
                    "start": now,
                    "end": now,
                    "name": self._opt.get("traceName") or "run",
                    "input": trace_input,
                    "output": "",
                    "profile": s.profile.get("name"),
                    "cwd": s.cwd,
                    "tags": ctx_fields["tags"],
                    "extraMetadata": ctx_fields["extraMetadata"],
                    "observations": [],
                }
                for fk in ("userId", "environment", "release"):
                    if fk in ctx_fields:
                        self.current[fk] = ctx_fields[fk]
                self._gen_start = now
                self._gen_first_token = None
                self._gen_input = None
                self._gen_model_params = {}
            elif self.current is None:
                return
            elif t == "message_start":
                m = ev.get("message") or {}
                if m.get("role") in (None, "assistant"):
                    self._gen_start = now
                    self._gen_first_token = None
                    self._gen_input = self._capture_generation_input()
                    self._gen_model_params = self._capture_model_parameters(m)
            elif t == "message_update":
                if self._gen_first_token is None:
                    self._gen_first_token = now
            elif t == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
                m = ev["message"]
                u = m.get("usage") or {}
                calls = [b.get("name") for b in m.get("content") or [] if b.get("type") == "toolCall"]
                model_params = self._capture_model_parameters(m)
                if self._gen_model_params:
                    model_params = {**self._gen_model_params, **model_params}
                prompt_meta = getattr(self.session, "_active_prompt", None) or {}
                prompt_name = m.get("promptName") or prompt_meta.get("name") or self._opt.get("promptName")
                prompt_version = m.get("promptVersion") or prompt_meta.get("version") or self._opt.get("promptVersion")

                from .. import pricing as pricing_mod
                priced = pricing_mod.match_model_price(
                    m.get("model"),
                    u,
                    provider=m.get("provider"),
                    agent_dir=self.session.agent_dir,
                    model_parameters=model_params,
                )
                usage_det = priced["usage_details"]
                raw_cost = u.get("cost") if isinstance(u.get("cost"), dict) else {}
                provider_name = str(m.get("provider") or "")
                zero_cost_plan = provider_name in ("openai-codex", "github-copilot", "google-antigravity")
                if priced["matched_model"] and not zero_cost_plan:
                    cost_details = priced["cost_details"]
                    total_cost = float(cost_details["total"])
                else:
                    total_cost = float(raw_cost.get("total") or 0.0)
                    cost_details = {
                        "input": float(raw_cost.get("input") or 0.0),
                        "output": float(raw_cost.get("output") or 0.0),
                        "cache_read": float(raw_cost.get("cacheRead") or raw_cost.get("cache_read") or 0.0),
                        "cache_write": float(raw_cost.get("cacheWrite") or raw_cost.get("cache_write") or 0.0),
                        "reasoning": float(raw_cost.get("reasoning") or 0.0),
                        "total": total_cost,
                    }

                gen_input = self._gen_input if self._gen_input is not None else self._capture_generation_input()
                gen_out = self.clip(_text(m.get("content")))
                parent_id = get_active_span_id(self.session)
                obs: Dict[str, Any] = {
                    "id": uuid.uuid4().hex[:16],
                    "type": "generation",
                    "obsType": "GENERATION",
                    "name": f"{m.get('provider')}/{m.get('model')}",
                    "model": m.get("model"),
                    "provider": m.get("provider"),
                    "start": self._gen_start or now,
                    "end": now,
                    "completionStartTime": self._gen_first_token,
                    "parentObservationId": parent_id,
                    "input": gen_input,
                    "modelParameters": model_params,
                    "usage": {
                        "input": usage_det["input"],
                        "output": usage_det["output"],
                        "cacheRead": usage_det["cache_read"],
                        "cacheWrite": usage_det["cache_write"],
                        "reasoning": usage_det["reasoning"],
                        "total": u.get("totalTokens", usage_det["input"] + usage_det["output"] + usage_det["cache_read"] + usage_det["cache_write"] + usage_det["reasoning"]),
                    },
                    "costDetails": cost_details,
                    "cost": total_cost,
                    "stopReason": m.get("stopReason"),
                    "output": gen_out,
                    "toolCalls": calls,
                    "error": m.get("errorMessage"),
                }
                if prompt_name:
                    obs["promptName"] = str(prompt_name)
                if prompt_version is not None:
                    obs["promptVersion"] = int(prompt_version)
                if priced.get("matched_tier"):
                    obs["usagePricingTierName"] = priced["matched_tier"]
                with self._lock:
                    if self.current is not None:
                        self.current["observations"].append(obs)
                        if gen_out or not self.current["output"]:
                            self.current["output"] = gen_out or self.current["output"]
                self._gen_start = now
                self._gen_first_token = None
                self._gen_input = None
            elif t == "tool_execution_start":
                self._tools[str(ev.get("toolCallId"))] = {
                    "id": uuid.uuid4().hex[:16],
                    "start": now,
                    "name": ev.get("toolName"),
                    "args": ev.get("args"),
                    "parentObservationId": get_active_span_id(self.session),
                }
            elif t == "tool_execution_end":
                st = self._tools.pop(
                    str(ev.get("toolCallId")),
                    {"id": uuid.uuid4().hex[:16], "start": now, "name": ev.get("toolName"), "args": ev.get("args"), "parentObservationId": get_active_span_id(self.session)},
                )
                result = ev.get("result") or {}
                raw_res = result.get("content")
                has_media = isinstance(raw_res, list) and any(
                    isinstance(b, dict) and b.get("type") in ("image", "audio", "image_url", "input_audio") for b in raw_res
                )
                tool_out = (
                    sanitize_media(raw_res, Path(self.session.agent_dir), keep_content=self.keep_content)
                    if (has_media and self.keep_content)
                    else self.clip(_text(raw_res))
                )
                obs = {
                    "id": st["id"],
                    "type": "span",
                    "obsType": "TOOL",
                    "name": f"tool:{st['name']}",
                    "start": st["start"],
                    "end": now,
                    "parentObservationId": st.get("parentObservationId"),
                    "input": self.clip(st.get("args") or {}),
                    "output": tool_out,
                    "error": bool(ev.get("isError")),
                }
                with self._lock:
                    if self.current is not None:
                        self.current["observations"].append(obs)
                self._gen_start = now
            elif t == "agent_end":
                self.finish(ev.get("outcome") or "completed")
        except Exception:
            pass  # tracing must never disturb a run

    def finish(self, outcome: str) -> None:
        with self._lock:
            tr, self.current = self.current, None
        if tr is None:
            return
        tr["end"], tr["outcome"] = time.time(), outcome
        gens = [o for o in tr["observations"] if o["type"] == "generation"]
        tr["totals"] = {
            "generations": len(gens),
            "tools": len(tr["observations"]) - len(gens),
            "input": sum(g["usage"]["input"] + g["usage"]["cacheRead"] for g in gens),
            "output": sum(g["usage"]["output"] for g in gens),
            "cacheRead": sum(g["usage"].get("cacheRead", 0) for g in gens),
            "cacheWrite": sum(g["usage"].get("cacheWrite", 0) for g in gens),
            "cost": round(sum(g["cost"] for g in gens), 6),
            "seconds": round(tr["end"] - tr["start"], 3),
        }
        self.last = tr
        try:
            d = Path(self.session.agent_dir) / "traces"
            d.mkdir(parents=True, exist_ok=True)
            with open(d / f"{tr['sessionId']}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(tr, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
        if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
            self._queue.enqueue("trace", tr)

    def flush(self, timeout: float = 5.0) -> bool:
        """Drain queued traces and scores synchronously up to `timeout` seconds."""
        return self._queue.flush(timeout=timeout)

    # --- Rich Scores
    def score(self, value: float, comment: str = "") -> Optional[Dict[str, Any]]:
        """Attach a numeric user rating to the last run (backwards-compatible `/rate` path)."""
        return self.score_rich(name="user-feedback", value=value, data_type="NUMERIC", comment=comment)

    def score_rich(
        self,
        *,
        name: str = "user-feedback",
        value: Any,
        data_type: str = "NUMERIC",
        comment: str = "",
        trace_id: Optional[str] = None,
        observation_id: Optional[str] = None,
        session_id: Optional[str] = None,
        dataset_run_id: Optional[str] = None,
        config_id: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        environment: Optional[str] = None,
        source: Optional[str] = None,
        async_export: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Record and optionally export a Langfuse score (`NUMERIC`, `CATEGORICAL`, `BOOLEAN`, `CORRECTION`, `TEXT`)."""
        tr = self.last
        if trace_id is None and observation_id is None and session_id is None and dataset_run_id is None:
            if tr is None:
                return None
            trace_id = tr["id"]
        if config is None and config_id:
            config = get_score_configs(self.session.agent_dir).get(config_id)
        num_val, str_val, norm_dt = validate_score_against_config(name, value, data_type, config=config)

        score_obj: Dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "type": "score",
            "name": name,
            "dataType": norm_dt,
            "value": num_val if norm_dt in ("NUMERIC", "BOOLEAN", "CATEGORICAL", "CORRECTION") else str_val,
            "comment": comment,
            "at": time.time(),
        }
        if str_val is not None:
            score_obj["stringValue"] = str_val
        if trace_id is not None:
            score_obj["traceId"] = trace_id
        if observation_id is not None:
            score_obj["observationId"] = observation_id
        if session_id is not None:
            score_obj["sessionId"] = session_id
        if dataset_run_id is not None:
            score_obj["datasetRunId"] = dataset_run_id
        if config_id is not None:
            score_obj["configId"] = config_id
        elif config and config.get("id"):
            score_obj["configId"] = config["id"]
        if metadata is not None:
            score_obj["metadata"] = metadata
        if environment is not None:
            score_obj["environment"] = environment
        if source is not None:
            score_obj["source"] = source

        if tr is not None and (trace_id == tr["id"] or (trace_id is None and session_id == tr.get("sessionId"))):
            tr.setdefault("scores", []).append(score_obj)
        sess_file_id = (tr["sessionId"] if tr is not None else None) or session_id or getattr(self.session.sessions, "session_id", "scores")
        try:
            d = Path(self.session.agent_dir) / "traces"
            d.mkdir(parents=True, exist_ok=True)
            with open(d / f"{sess_file_id}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(score_obj, ensure_ascii=False) + "\n")
        except OSError:
            pass

        if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
            if async_export:
                self._queue.enqueue("score", score_obj)
            else:
                self._export_scores_batch([score_obj])
        return score_obj

    # --- Langfuse Payloads (Ingestion + OTLP)
    def langfuse_batch(self, tr: Dict[str, Any]) -> List[Dict[str, Any]]:
        def ev(kind: str, ts: float, body: Dict[str, Any]) -> Dict[str, Any]:
            return {"id": uuid.uuid4().hex, "type": kind, "timestamp": _iso(ts), "body": body}

        trace_body: Dict[str, Any] = {
            "id": tr["id"],
            "name": tr["name"],
            "sessionId": tr["sessionId"],
            "timestamp": _iso(tr["start"]),
            "input": tr["input"],
            "output": tr["output"],
            "tags": tr.get("tags") or ["omni", f"profile:{tr.get('profile')}"],
            "metadata": {"cwd": tr.get("cwd"), "outcome": tr.get("outcome"), **(tr.get("extraMetadata") or {}), **tr.get("totals", {})},
        }
        for fk in ("userId", "environment", "release"):
            if tr.get(fk):
                trace_body[fk] = tr[fk]
        batch = [ev("trace-create", tr["start"], trace_body)]

        for o in tr["observations"]:
            body: Dict[str, Any] = {
                "id": o["id"],
                "traceId": tr["id"],
                "name": o["name"],
                "startTime": _iso(o["start"]),
                "endTime": _iso(o["end"]),
                "output": o.get("output"),
                "level": "ERROR" if o.get("error") else "DEFAULT",
            }
            if o.get("parentObservationId"):
                body["parentObservationId"] = o["parentObservationId"]
            if tr.get("environment"):
                body["environment"] = tr["environment"]
            if o["type"] == "generation":
                u = o["usage"]
                body.update({
                    "model": o.get("model"),
                    "input": o.get("input"),
                    "modelParameters": o.get("modelParameters") or None,
                    "usage": {
                        "input": u["input"] + u["cacheRead"],
                        "output": u["output"],
                        "total": u["total"],
                        "unit": "TOKENS",
                        "totalCost": o["cost"],
                    },
                    "usageDetails": {
                        "input": u["input"],
                        "output": u["output"],
                        "cache_read_input_tokens": u["cacheRead"],
                        "cache_creation_input_tokens": u.get("cacheWrite", 0),
                        "reasoning": u.get("reasoning", 0),
                    },
                    "costDetails": o.get("costDetails") or {"total": o["cost"]},
                    "metadata": {
                        "provider": o.get("provider"),
                        "stopReason": o.get("stopReason"),
                        "toolCalls": o.get("toolCalls"),
                        "cacheRead": u["cacheRead"],
                        "cacheWrite": u.get("cacheWrite", 0),
                    },
                    "statusMessage": o.get("error") or None,
                })
                if o.get("completionStartTime"):
                    body["completionStartTime"] = _iso(o["completionStartTime"])
                if o.get("promptName"):
                    body["promptName"] = o["promptName"]
                if o.get("promptVersion") is not None:
                    body["promptVersion"] = o["promptVersion"]
                batch.append(ev("generation-create", o["start"], body))
            else:
                body["input"] = o.get("input")
                if o.get("metadata"):
                    body["metadata"] = o["metadata"]
                if o.get("statusMessage"):
                    body["statusMessage"] = o["statusMessage"]
                batch.append(ev("event-create" if o.get("type") == "event" else "span-create", o["start"], body))
        return batch

    def otlp_spans(self, tr: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Build OTLP span dicts for a trace (root AGENT span + nested observation spans)."""
        trace_id = _otel_trace_id(tr["id"])
        root_span_id = _otel_span_id(tr.get("rootObservationId") or tr["id"])
        spans: List[Dict[str, Any]] = []

        root_meta = {"cwd": tr.get("cwd"), "outcome": tr.get("outcome"), **(tr.get("extraMetadata") or {}), **tr.get("totals", {})}
        root_attrs = _attrs([
            ("langfuse.internal.is_app_root", "true"),
            ("langfuse.observation.type", "agent"),
            ("langfuse.trace.name", tr.get("name") or "run"),
            ("session.id", tr.get("sessionId")),
            ("user.id", tr.get("userId")),
            ("langfuse.environment", tr.get("environment")),
            ("langfuse.release", tr.get("release")),
            ("langfuse.trace.tags", tr.get("tags") or ["omni", f"profile:{tr.get('profile')}"]),
            ("langfuse.trace.input", tr.get("input")),
            ("langfuse.trace.output", tr.get("output")),
            ("langfuse.trace.metadata", root_meta),
            ("langfuse.observation.input", tr.get("input")),
            ("langfuse.observation.output", tr.get("output")),
            ("langfuse.observation.level", "ERROR" if tr.get("outcome") not in (None, "completed") else "DEFAULT"),
        ])
        spans.append({
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": tr.get("name") or "run",
            "kind": 1,
            "startTimeUnixNano": _ns(tr["start"]),
            "endTimeUnixNano": _ns(tr.get("end") or tr["start"]),
            "attributes": root_attrs,
            "status": {"code": 2, "message": str(tr.get("outcome"))} if tr.get("outcome") not in (None, "completed") else {"code": 1},
        })

        for o in tr.get("observations") or []:
            span_id = _otel_span_id(o["id"])
            parent_id = _otel_span_id(o["parentObservationId"]) if o.get("parentObservationId") else root_span_id
            obs_type = str(o.get("obsType") or ("GENERATION" if o["type"] == "generation" else "TOOL" if str(o.get("name", "")).startswith("tool:") else "SPAN")).lower()
            is_err = bool(o.get("error"))
            pairs: List[Tuple[str, Any]] = [
                ("langfuse.observation.type", obs_type),
                ("langfuse.observation.level", "ERROR" if is_err else "DEFAULT"),
                ("langfuse.observation.status_message", o.get("statusMessage") or (o.get("error") if isinstance(o.get("error"), str) else None)),
                ("langfuse.observation.input", o.get("input")),
                ("langfuse.observation.output", o.get("output")),
                ("session.id", tr.get("sessionId")),
                ("user.id", tr.get("userId")),
                ("langfuse.environment", tr.get("environment")),
                ("langfuse.release", tr.get("release")),
            ]
            if o["type"] == "generation":
                u = o.get("usage") or {}
                usage_details = {
                    "input": u.get("input", 0),
                    "output": u.get("output", 0),
                    "cache_read_input_tokens": u.get("cacheRead", 0),
                    "cache_creation_input_tokens": u.get("cacheWrite", 0),
                }
                if u.get("reasoning"):
                    usage_details["output_reasoning_tokens"] = u["reasoning"]
                pairs.extend([
                    ("langfuse.observation.model.name", o.get("model")),
                    ("langfuse.observation.model.parameters", o.get("modelParameters") or None),
                    ("langfuse.observation.usage_details", usage_details),
                    ("langfuse.observation.cost_details", o.get("costDetails") or {"total": o.get("cost", 0.0)}),
                    ("langfuse.observation.completion_start_time", _iso(o["completionStartTime"]) if o.get("completionStartTime") else None),
                    ("langfuse.observation.prompt.name", o.get("promptName")),
                    ("langfuse.observation.prompt.version", o.get("promptVersion")),
                    ("langfuse.observation.metadata", {
                        "provider": o.get("provider"),
                        "stopReason": o.get("stopReason"),
                        "toolCalls": o.get("toolCalls"),
                        "usagePricingTierName": o.get("usagePricingTierName"),
                    }),
                ])
            elif o.get("metadata"):
                pairs.append(("langfuse.observation.metadata", o["metadata"]))

            spans.append({
                "traceId": trace_id,
                "spanId": span_id,
                "parentSpanId": parent_id,
                "name": o.get("name") or obs_type,
                "kind": 1,
                "startTimeUnixNano": _ns(o["start"]),
                "endTimeUnixNano": _ns(o.get("end") or o["start"]),
                "attributes": _attrs(pairs),
                "status": {"code": 2, "message": str(o.get("statusMessage") or o.get("error") or "error")} if is_err else {"code": 1},
            })
        return spans

    def otlp_payload(self, traces: List[Dict[str, Any]]) -> Dict[str, Any]:
        spans = [sp for tr in traces for sp in self.otlp_spans(tr)]
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": _attrs([
                            ("service.name", "omni-pi"),
                            ("service.version", "0.78"),
                        ])
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "omni-tracing", "version": "4.0"},
                            "spans": spans,
                        }
                    ],
                }
            ]
        }

    # --- HTTP Transport + Payload Splitting + Backoff + Upgrade
    def _report_export_error(self, exc: Exception) -> None:
        if not self._export_error_reported:  # say it once, then stay quiet
            self._export_error_reported = True
            self.session.diagnostics.append(
                f"tracing: Langfuse export failed ({type(exc).__name__}: {exc}); local traces are still written"
            )

    def _send_http(
        self,
        url: str,
        payload_obj: Any,
        *,
        use_gzip: bool = False,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        _, auth = self._host_and_auth()
        raw = json.dumps(payload_obj, ensure_ascii=False, default=str).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Basic {auth}",
            **(extra_headers or {}),
        }
        if use_gzip:
            raw = gzip.compress(raw)
            headers["Content-Encoding"] = "gzip"

        attempt = 0
        while True:
            req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    body_bytes = r.read()
                    status = getattr(r, "status", 200)
                    parsed: Dict[str, Any] = {}
                    if body_bytes:
                        try:
                            dec = json.loads(body_bytes.decode("utf-8", errors="replace"))
                            if isinstance(dec, dict):
                                parsed = dec
                        except ValueError:
                            pass
                    return status, parsed
            except urllib.error.HTTPError as e:
                body_bytes = b""
                try:
                    body_bytes = e.read()
                except Exception:
                    pass
                retryable = e.code in (429, 500, 502, 503, 504, 529)
                if retryable and attempt < self._max_retries:
                    ra_raw = e.headers.get("Retry-After") if e.headers else None
                    delay = self._retry_base_delay * (2 ** attempt)
                    if ra_raw:
                        try:
                            delay = max(delay, float(ra_raw.strip()))
                        except ValueError:
                            pass
                    attempt += 1
                    time.sleep(min(delay, 30.0))
                    continue
                # Preserve parsed body on HTTPError if caller checks legacy_ingestion flag
                e._parsed_body = {}
                if body_bytes:
                    try:
                        dec = json.loads(body_bytes.decode("utf-8", errors="replace"))
                        if isinstance(dec, dict):
                            e._parsed_body = dec
                    except ValueError:
                        pass
                raise

    def _split_items(self, items: List[Any], wrap_fn: Any) -> List[Any]:
        """Recursively split `items` until each wrapped JSON payload fits under `self._max_payload_bytes`."""
        if not items:
            return []
        wrapped = wrap_fn(items)
        encoded_len = len(json.dumps(wrapped, ensure_ascii=False, default=str).encode("utf-8"))
        if encoded_len <= self._max_payload_bytes or len(items) == 1:
            return [wrapped]
        mid = len(items) // 2
        return self._split_items(items[:mid], wrap_fn) + self._split_items(items[mid:], wrap_fn)

    def _export_traces_otlp(self, traces: List[Dict[str, Any]]) -> bool:
        spans = [sp for tr in traces for sp in self.otlp_spans(tr)]
        if not spans:
            return True
        url = self._otlp_url()
        use_gz = self._use_gzip()
        hdrs = {"x-langfuse-ingestion-version": "4"}

        def wrap(chunk: List[Dict[str, Any]]) -> Dict[str, Any]:
            return {
                "resourceSpans": [{
                    "resource": {"attributes": _attrs([("service.name", "omni-pi"), ("service.version", "0.78")])},
                    "scopeSpans": [{"scope": {"name": "omni-tracing", "version": "4.0"}, "spans": chunk}],
                }]
            }

        ok = True
        for payload in self._split_items(spans, wrap):
            try:
                self._send_http(url, payload, use_gzip=use_gz, extra_headers=hdrs)
            except Exception as exc:
                self._report_export_error(exc)
                ok = False
        return ok

    def _export_scores_batch(self, scores: List[Dict[str, Any]]) -> bool:
        if not scores:
            return True
        if self._effective_protocol() == "ingestion":
            batch = [
                {
                    "id": uuid.uuid4().hex,
                    "type": "score-create",
                    "timestamp": _iso(sc.get("at") or time.time()),
                    "body": build_score_payload(sc),
                }
                for sc in scores
            ]
            return self.post(batch, _score_fallback=scores)
        url = self._scores_url()
        items = [build_score_payload(sc) for sc in scores]
        ok = True
        for chunk in self._split_items(items, lambda c: c):
            try:
                self._send_http(url, chunk)
            except Exception as exc:
                self._report_export_error(exc)
                ok = False
        return ok

    def _export_traces_batch(self, traces: List[Dict[str, Any]]) -> bool:
        if not traces:
            return True
        if self._effective_protocol() == "otlp":
            return self._export_traces_otlp(traces)
        events = [ev for tr in traces for ev in self.langfuse_batch(tr)]
        return self.post(events, _trace_fallback=traces)

    def export(self, tr: Dict[str, Any]) -> bool:
        """Export one trace synchronously using configured protocol (`auto`, `otlp`, or `ingestion`)."""
        if self._effective_protocol() == "otlp":
            return self._export_traces_otlp([tr])
        return self.post(self.langfuse_batch(tr), _trace_fallback=[tr])

    def post(
        self,
        batch: List[Dict[str, Any]],
        *,
        _trace_fallback: Optional[List[Dict[str, Any]]] = None,
        _score_fallback: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """POST a legacy ingestion batch, splitting >4.5MB payloads and auto-upgrading to OTLP on sunset."""
        host, _ = self._host_and_auth()
        url = host + "/api/public/ingestion"
        auto_mode = str(self._opt.get("protocol") or os.environ.get("LANGFUSE_PROTOCOL") or "auto").strip().lower() == "auto"

        for payload in self._split_items(batch, lambda c: {"batch": c}):
            try:
                _status, parsed = self._send_http(url, payload)
                if auto_mode and parsed.get("legacy_ingestion") is False:
                    return self._upgrade_and_resend(batch, _trace_fallback, _score_fallback)
            except urllib.error.HTTPError as exc:
                parsed = getattr(exc, "_parsed_body", {}) or {}
                if auto_mode and (exc.code in (403, 404, 410) or parsed.get("legacy_ingestion") is False):
                    return self._upgrade_and_resend(batch, _trace_fallback, _score_fallback)
                self._report_export_error(exc)
                return False
            except Exception as exc:
                self._report_export_error(exc)
                return False
        return True

    def _upgrade_and_resend(
        self,
        batch: List[Dict[str, Any]],
        traces: Optional[List[Dict[str, Any]]],
        scores: Optional[List[Dict[str, Any]]],
    ) -> bool:
        self._upgraded_to_otlp = True
        ok = True
        if traces:
            ok = self._export_traces_otlp(traces) and ok
        if scores:
            ok = self._export_scores_batch(scores) and ok
        if not traces and not scores:
            # Reconstruct scores from legacy batch if called directly via post(batch).
            score_bodies = [e["body"] for e in batch if e.get("type") == "score-create" and isinstance(e.get("body"), dict)]
            if score_bodies:
                try:
                    self._send_http(self._scores_url(), score_bodies)
                except Exception as exc:
                    self._report_export_error(exc)
                    ok = False
        return ok


def tracer_of(session: Any) -> Optional[Tracer]:
    return getattr(session, "_tracer", None)


def score_trace(
    session_or_agent_dir: Any,
    name: str = "user-feedback",
    value: Any = 1.0,
    *,
    data_type: str = "NUMERIC",
    comment: str = "",
    trace_id: Optional[str] = None,
    observation_id: Optional[str] = None,
    session_id: Optional[str] = None,
    dataset_run_id: Optional[str] = None,
    config_id: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    environment: Optional[str] = None,
    source: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Convenience helper to attach a rich score to a trace/observation/session/dataset-run."""
    tr = tracer_of(session_or_agent_dir) if not isinstance(session_or_agent_dir, (str, Path)) else None
    if tr is not None:
        return tr.score_rich(
            name=name,
            value=value,
            data_type=data_type,
            comment=comment,
            trace_id=trace_id,
            observation_id=observation_id,
            session_id=session_id,
            dataset_run_id=dataset_run_id,
            config_id=config_id,
            config=config,
            metadata=metadata,
            environment=environment,
            source=source,
        )
    # Standalone score creation with just agent_dir
    agent_dir = Path(session_or_agent_dir)
    if config is None and config_id:
        config = get_score_configs(agent_dir).get(config_id)
    num_val, str_val, norm_dt = validate_score_against_config(name, value, data_type, config=config)
    score_obj: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "type": "score",
        "name": name,
        "dataType": norm_dt,
        "value": num_val if norm_dt in ("NUMERIC", "BOOLEAN", "CATEGORICAL", "CORRECTION") else str_val,
        "comment": comment,
        "at": time.time(),
    }
    if str_val is not None:
        score_obj["stringValue"] = str_val
    for k, v in (
        ("traceId", trace_id),
        ("observationId", observation_id),
        ("sessionId", session_id),
        ("datasetRunId", dataset_run_id),
        ("configId", config_id or (config.get("id") if config else None)),
        ("metadata", metadata),
        ("environment", environment),
        ("source", source),
    ):
        if v is not None:
            score_obj[k] = v
    d = agent_dir / "traces"
    d.mkdir(parents=True, exist_ok=True)
    fname = f"{session_id or 'scores'}.jsonl"
    with open(d / fname, "a", encoding="utf-8") as f:
        f.write(json.dumps(score_obj, ensure_ascii=False) + "\n")
    if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
        host = (os.environ.get("LANGFUSE_HOST") or os.environ.get("LANGFUSE_BASE_URL") or DEFAULT_HOST).rstrip("/")
        auth = base64.b64encode(f"{os.environ['LANGFUSE_PUBLIC_KEY']}:{os.environ['LANGFUSE_SECRET_KEY']}".encode()).decode()
        req = urllib.request.Request(
            host + "/api/public/scores",
            data=json.dumps([build_score_payload(score_obj)], ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
        except Exception:
            pass
    return score_obj


def _flush_all_tracers() -> None:
    with _TRACER_REG_LOCK:
        tracers = list(_ACTIVE_TRACERS)
    for tr in tracers:
        try:
            tr.flush(timeout=5.0)
        except Exception:
            pass


atexit.register(_flush_all_tracers)


def _setup(session: Any) -> str:
    _unload(session)
    session._tracer = Tracer(session)
    return ""


def _unload(session: Any) -> None:
    tr = tracer_of(session)
    if tr is not None:
        try:
            tr._queue.close(timeout=5.0)
        except Exception:
            pass
        tr.unsubscribe()
        session._tracer = None


def format_trace(tr: Optional[Dict[str, Any]]) -> str:
    if not tr:
        return "No run traced yet in this session."
    t = tr.get("totals", {})
    rows = [
        f"Last run: {t.get('seconds', 0)} s · {t.get('generations', 0)} model call(s) · {t.get('tools', 0)} tool call(s) · "
        f"{t.get('input', 0)} tokens in / {t.get('output', 0)} out · ${t.get('cost', 0):.4f} · {tr.get('outcome')}"
    ]
    for o in tr["observations"]:
        dur = o["end"] - o["start"]
        if o["type"] == "generation":
            u = o["usage"]
            rows.append(
                f"  {dur:6.2f}s  model {o['name']}  in {u['input'] + u['cacheRead']} (cached {u['cacheRead']}) · out {u['output']}"
                f" · ${o['cost']:.4f}" + (f" → {', '.join(o['toolCalls'])}" if o.get("toolCalls") else "")
                + (f"  ERROR {o['error']}" if o.get("error") else "")
            )
        else:
            rows.append(f"  {dur:6.2f}s  {o['name']}" + ("  (error)" if o.get("error") else ""))
    return "\n".join(rows)


def _commands(session: Any) -> Dict[str, Any]:
    def run(_args: str) -> str:
        tr = tracer_of(session)
        where = Path(session.agent_dir) / "traces" / f"{session.sessions.session_id}.jsonl"
        export = (
            f"Langfuse export on ({tr._effective_protocol() if tr else 'auto'})"
            if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY")
            else "Langfuse export off (set LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY)"
        )
        return format_trace(tr.last if tr else None) + f"\n{where} · {export}"

    def rate(args: str) -> str:
        tr = tracer_of(session)
        word, _, comment = args.strip().partition(" ")
        values = {"up": 1.0, "good": 1.0, "+": 1.0, "down": 0.0, "bad": 0.0, "-": 0.0}
        try:
            value = values[word.lower()] if word.lower() in values else float(word)
        except ValueError:
            return "Usage: /rate up|down|<number> [comment]"
        if tr is None or tr.score(value, comment.strip()) is None:
            return "No run to rate yet."
        return f"Rated the last run {value:g}" + (f" ({comment.strip()})" if comment.strip() else "") + "."

    def usage(args: str) -> str:
        from .. import usage as u
        try:
            days = float(args.strip()) if args.strip() else 7.0
        except ValueError:
            return "Usage: /usage [days]"
        return u.format_text(u.summarize(Path(session.agent_dir), days))

    return {
        "usage": ("Runs, tokens, cost and slow tools over the last days", usage),
        "trace": ("Show where the last run's time, tokens and cost went", run),
        "rate": ("Rate the last run (up / down / a number), with an optional comment", rate),
    }


CAPABILITIES = [
    Capability(
        "tracing",
        "Tracing",
        "Record every run as a trace (model calls, tool calls, tokens, cost, latency); local JSONL plus optional Langfuse v4 OTLP/ingestion export.",
        "Langfuse",
        prompt=_setup,
        commands=_commands,
        unload=_unload,
        group="host",
    )
]
