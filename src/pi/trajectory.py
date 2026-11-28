"""Diagnostic trajectory bundle exporter (`omni trajectory ...`).

Joins a Pi session JSONL tree with its matching local trace JSONL (`<agent-dir>/traces/<session-id>.jsonl`),
applies `caps.output.redact` to scrub credentials, records a retention index in `<agent-dir>/trajectories.sqlite`
(SQLite WAL mode), and writes a reproducible JSON or ZIP diagnostic bundle with `manifest.json` and `warnings.json`.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from .caps.output import known_secrets, redact as redact_text
from .session import SessionManager

INDEX_DB = "trajectories.sqlite"
DEFAULT_RETENTION = 50


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _index_path(agent_dir: Any) -> Path:
    return Path(agent_dir) / INDEX_DB


@contextlib.contextmanager
def _index_db(agent_dir: Any):
    db = _index_path(agent_dir)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS trajectory_bundles (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                bundle_path TEXT NOT NULL,
                format TEXT NOT NULL,
                created_at REAL NOT NULL,
                size_bytes INTEGER NOT NULL,
                redacted INTEGER NOT NULL,
                redaction_count INTEGER NOT NULL,
                warnings_count INTEGER NOT NULL,
                manifest_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_traj_created ON trajectory_bundles(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_traj_session ON trajectory_bundles(session_id);
        """)
        with conn:
            yield conn
    finally:
        conn.close()


def _redact_value(value: Any, secret_pairs: List[Tuple[str, str]]) -> Tuple[Any, int]:
    if isinstance(value, str):
        return redact_text(value, secret_pairs)
    if isinstance(value, list):
        total = 0
        out = []
        for item in value:
            clean, n = _redact_value(item, secret_pairs)
            total += n
            out.append(clean)
        return out, total
    if isinstance(value, dict):
        total = 0
        out_d: Dict[Any, Any] = {}
        for k, v in value.items():
            clean, n = _redact_value(v, secret_pairs)
            total += n
            out_d[k] = clean
        return out_d, total
    return value, 0


def _resolve_session_file(agent_dir: Path, session_path: Optional[str]) -> Path:
    if session_path:
        p = Path(session_path)
        if p.is_file():
            return p
        all_sessions = SessionManager.list_all_sessions(agent_dir)
        match = [s for s in all_sessions if str(s.get("id") or "").startswith(str(session_path))]
        if match:
            return Path(match[0]["path"])
        raise FileNotFoundError(f"session not found: {session_path}")
    all_sessions = SessionManager.list_all_sessions(agent_dir)
    if not all_sessions:
        raise FileNotFoundError(f"no sessions found under {agent_dir / 'sessions'}")
    return Path(all_sessions[0]["path"])


def _read_jsonl(path: Path, warnings: List[str], label: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        warnings.append(f"could not read {label} ({path.name}): {e}")
        return rows
    for idx, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                warnings.append(f"{label} line {idx}: expected JSON object")
        except ValueError as e:
            warnings.append(f"{label} line {idx}: invalid JSON ({e})")
    return rows


def _find_traces(agent_dir: Path, session_id: str, warnings: List[str]) -> Tuple[Optional[Path], List[Dict[str, Any]], List[Dict[str, Any]]]:
    traces_dir = agent_dir / "traces"
    if not traces_dir.is_dir():
        warnings.append("no traces directory found; bundle contains session data only")
        return None, [], []
    candidate = traces_dir / f"{session_id}.jsonl"
    trace_file: Optional[Path] = candidate if candidate.is_file() else None
    traces: List[Dict[str, Any]] = []
    scores: List[Dict[str, Any]] = []
    trace_ids = set()

    if trace_file is not None:
        for obj in _read_jsonl(trace_file, warnings, f"trace:{trace_file.name}"):
            if obj.get("type") == "score":
                scores.append(obj)
            else:
                traces.append(obj)
                if obj.get("id"):
                    trace_ids.add(obj["id"])
    else:
        # Fallback scan for matching sessionId across trace files
        for p in sorted(traces_dir.glob("*.jsonl")):
            for obj in _read_jsonl(p, warnings, f"trace:{p.name}"):
                if obj.get("type") == "score":
                    if obj.get("sessionId") == session_id or (obj.get("traceId") and obj["traceId"] in trace_ids):
                        scores.append(obj)
                elif obj.get("sessionId") == session_id:
                    traces.append(obj)
                    if obj.get("id"):
                        trace_ids.add(obj["id"])
                    if trace_file is None:
                        trace_file = p
        if not traces:
            warnings.append(f"no trace JSONL found for session {session_id}")
    return trace_file, traces, scores


def _build_timeline(entries: List[Dict[str, Any]], traces: List[Dict[str, Any]], scores: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    timeline: List[Dict[str, Any]] = []
    for e in entries:
        etype = e.get("type")
        ts = e.get("timestamp")
        item: Dict[str, Any] = {"source": "session", "type": etype, "id": e.get("id"), "timestamp": ts}
        if etype == "message":
            m = e.get("message") or {}
            item["role"] = m.get("role")
            if m.get("toolName"):
                item["toolName"] = m.get("toolName")
            if m.get("usage"):
                item["usage"] = m.get("usage")
        timeline.append(item)
    for tr in traces:
        timeline.append({
            "source": "trace",
            "type": "trace_run",
            "id": tr.get("id"),
            "timestamp": tr.get("start"),
            "outcome": tr.get("outcome"),
            "totals": tr.get("totals"),
        })
        for obs in tr.get("observations") or []:
            timeline.append({
                "source": "trace",
                "type": obs.get("obsType") or obs.get("type"),
                "id": obs.get("id"),
                "traceId": tr.get("id"),
                "parentObservationId": obs.get("parentObservationId"),
                "name": obs.get("name"),
                "timestamp": obs.get("start"),
                "end": obs.get("end"),
                "error": obs.get("error"),
            })
    for sc in scores:
        timeline.append({
            "source": "score",
            "type": "score",
            "id": sc.get("id"),
            "name": sc.get("name"),
            "value": sc.get("value"),
            "dataType": sc.get("dataType"),
            "traceId": sc.get("traceId"),
            "timestamp": sc.get("at"),
        })
    return timeline


def export_trajectory_bundle(
    agent_dir: Any,
    session_path: Optional[str] = None,
    out_path: Optional[str] = None,
    redact: bool = True,
) -> Dict[str, Any]:
    """Join a Pi session JSONL + matching trace JSONL, redact secrets, index in trajectories.sqlite, and export JSON/ZIP."""
    adir = Path(agent_dir)
    sfile = _resolve_session_file(adir, session_path)
    warnings: List[str] = []

    raw_rows = _read_jsonl(sfile, warnings, f"session:{sfile.name}")
    if not raw_rows or raw_rows[0].get("type") != "session":
        raise ValueError(f"not a valid Pi session file: {sfile}")
    header = raw_rows[0]
    entries = raw_rows[1:]
    session_id = str(header.get("id") or sfile.stem)

    trace_file, traces, scores = _find_traces(adir, session_id, warnings)
    timeline = _build_timeline(entries, traces, scores)

    redaction_count = 0
    if redact:
        secret_pairs = known_secrets(SimpleNamespace(agent_dir=adir))
        header, n0 = _redact_value(header, secret_pairs)
        entries, n1 = _redact_value(entries, secret_pairs)
        traces, n2 = _redact_value(traces, secret_pairs)
        scores, n3 = _redact_value(scores, secret_pairs)
        timeline, n4 = _redact_value(timeline, secret_pairs)
        redaction_count = n0 + n1 + n2 + n3 + n4

    stats = {
        "entries": len(entries),
        "messages": sum(1 for e in entries if e.get("type") == "message"),
        "traces": len(traces),
        "observations": sum(len(t.get("observations") or []) for t in traces),
        "scores": len(scores),
        "timeline": len(timeline),
        "total_cost": round(sum(float((t.get("totals") or {}).get("cost") or 0.0) for t in traces), 6),
    }

    bundle_id = uuid.uuid4().hex[:12]
    created_epoch = time.time()
    fmt = "json" if out_path and str(out_path).lower().endswith(".json") else "zip"
    if out_path is None:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(created_epoch))
        dest = adir / "trajectories" / f"{session_id[:16]}-{stamp}-{bundle_id[:6]}.zip"
    else:
        dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    manifest: Dict[str, Any] = {
        "format": "omni-trajectory-bundle",
        "version": 1,
        "id": bundle_id,
        "created_at": _iso_now(),
        "session_id": session_id,
        "session_file": sfile.name,
        "trace_file": trace_file.name if trace_file is not None else None,
        "bundle_format": fmt,
        "redacted": bool(redact),
        "redaction_count": redaction_count,
        "counts": stats,
        "warnings": list(warnings),
    }

    bundle_obj: Dict[str, Any] = {
        "manifest": manifest,
        "warnings": warnings,
        "header": header,
        "entries": entries,
        "traces": traces,
        "scores": scores,
        "timeline": timeline,
        "stats": stats,
    }

    tmp = dest.with_name(dest.name + ".tmp")
    if fmt == "json":
        tmp.write_text(json.dumps(bundle_obj, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    else:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False, default=str))
            zf.writestr("warnings.json", json.dumps({"warnings": warnings}, indent=2, ensure_ascii=False))
            zf.writestr("trajectory.json", json.dumps(bundle_obj, indent=2, ensure_ascii=False, default=str))
            session_jsonl = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in [header] + entries) + "\n"
            zf.writestr("session.jsonl", session_jsonl)
            if traces or scores:
                trace_jsonl = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in traces + scores) + "\n"
                zf.writestr("traces.jsonl", trace_jsonl)
    os.replace(tmp, dest)

    size_bytes = dest.stat().st_size
    with _index_db(adir) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO trajectory_bundles"
            "(id, session_id, bundle_path, format, created_at, size_bytes, redacted, redaction_count, warnings_count, manifest_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                bundle_id,
                session_id,
                str(dest),
                fmt,
                created_epoch,
                int(size_bytes),
                1 if redact else 0,
                int(redaction_count),
                len(warnings),
                json.dumps(manifest, ensure_ascii=False, default=str),
            ),
        )

    return {
        "id": bundle_id,
        "session_id": session_id,
        "path": str(dest),
        "format": fmt,
        "size_bytes": size_bytes,
        "redacted": bool(redact),
        "redaction_count": redaction_count,
        "warnings": warnings,
        "manifest": manifest,
        "counts": stats,
    }


def list_bundles(agent_dir: Any, limit: int = 100) -> List[Dict[str, Any]]:
    if not _index_path(agent_dir).is_file():
        return []
    with _index_db(agent_dir) as conn:
        rows = conn.execute(
            "SELECT * FROM trajectory_bundles ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["redacted"] = bool(d["redacted"])
            d["manifest"] = json.loads(d.pop("manifest_json"))
            out.append(d)
        return out


def prune_bundles(agent_dir: Any, keep_last: int = DEFAULT_RETENTION, max_age_days: Optional[float] = None) -> int:
    if not _index_path(agent_dir).is_file():
        return 0
    adir = Path(agent_dir).resolve()
    traj_root = (adir / "trajectories").resolve()
    now = time.time()
    cutoff = (now - float(max_age_days) * 86400.0) if max_age_days is not None else None
    removed = 0
    with _index_db(adir) as conn:
        rows = conn.execute("SELECT id, bundle_path, created_at FROM trajectory_bundles ORDER BY created_at DESC").fetchall()
        for idx, r in enumerate(rows):
            drop = idx >= max(0, int(keep_last))
            if cutoff is not None and float(r["created_at"]) < cutoff:
                drop = True
            if not drop:
                continue
            conn.execute("DELETE FROM trajectory_bundles WHERE id = ?", (r["id"],))
            bp = Path(r["bundle_path"])
            try:
                resolved = bp.resolve()
                if traj_root in resolved.parents and resolved.is_file():
                    resolved.unlink()
            except OSError:
                pass
            removed += 1
    return removed


def inspect_bundle(bundle_path: Any) -> Dict[str, Any]:
    p = Path(bundle_path)
    if not p.is_file():
        raise FileNotFoundError(f"bundle not found: {p}")
    if p.suffix.lower() == ".json":
        return json.loads(p.read_text(encoding="utf-8"))
    with zipfile.ZipFile(p, "r") as zf:
        data = json.loads(zf.read("trajectory.json").decode("utf-8"))
        data["_members"] = sorted(zf.namelist())
        return data


USAGE = """usage: omni trajectory export [--session ID_OR_PATH] [--out PATH] [--no-redact] [--json]
       omni trajectory list
       omni trajectory prune [--keep N] [--days D]
       omni trajectory inspect BUNDLE"""


def cli(argv: List[str], agent_dir: Any = None) -> int:
    args = list(argv or [])
    if args[:1] == ["trajectory"]:
        args = args[1:]
    sub = args[0] if args else "export"
    if sub in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if agent_dir is None:
        from . import resources as res
        agent_dir = res.agent_dir()
    adir = Path(agent_dir)

    if sub == "export":
        session_arg: Optional[str] = None
        out_arg: Optional[str] = None
        redact = True
        as_json = False
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--session" and i + 1 < len(args):
                session_arg = args[i + 1]; i += 2
            elif a == "--out" and i + 1 < len(args):
                out_arg = args[i + 1]; i += 2
            elif a == "--no-redact":
                redact = False; i += 1
            elif a == "--json":
                as_json = True; i += 1
            else:
                print(f"unknown option: {a}\n{USAGE}")
                return 2
        if as_json and out_arg is None:
            out_arg = str(adir / "trajectories" / f"bundle-{int(time.time())}.json")
        try:
            res = export_trajectory_bundle(adir, session_path=session_arg, out_path=out_arg, redact=redact)
        except (FileNotFoundError, ValueError, OSError) as e:
            print(f"trajectory export failed: {e}")
            return 1
        print(f"Exported {res['format'].upper()} bundle -> {res['path']} "
              f"(entries={res['counts']['entries']}, traces={res['counts']['traces']}, "
              f"redacted={res['redaction_count']}, warnings={len(res['warnings'])})")
        return 0

    if sub == "list":
        rows = list_bundles(adir)
        if not rows:
            print("No exported trajectory bundles.")
            return 0
        for r in rows:
            print(f"{r['id']}  {r['session_id'][:12]}  {r['format']:<4}  {r['size_bytes']} B  {r['bundle_path']}")
        return 0

    if sub == "prune":
        keep = DEFAULT_RETENTION
        days: Optional[float] = None
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--keep" and i + 1 < len(args):
                keep = int(args[i + 1]); i += 2
            elif a == "--days" and i + 1 < len(args):
                days = float(args[i + 1]); i += 2
            else:
                print(f"unknown option: {a}\n{USAGE}")
                return 2
        n = prune_bundles(adir, keep_last=keep, max_age_days=days)
        print(f"Pruned {n} trajectory bundle(s).")
        return 0

    if sub == "inspect" and len(args) > 1:
        try:
            info = inspect_bundle(args[1])
        except (FileNotFoundError, ValueError, zipfile.BadZipFile) as e:
            print(f"inspect failed: {e}")
            return 1
        m = info.get("manifest") or {}
        print(json.dumps({"manifest": m, "warnings": info.get("warnings", []), "stats": info.get("stats", {})}, indent=2))
        return 0

    print(USAGE)
    return 2
