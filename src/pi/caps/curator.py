"""`skill-curator`: skill discovery/inspection (`skills_list`, `skill_view`), SQLite usage telemetry, and skill curation.

Maintains `<agent-dir>/skill_usage.sqlite` to track invocations, views, and outcomes, manages
`pin` / `unpin` / `archive` / `restore` lifecycle states (archiving moves `<agent-dir>/skills/<name>`
to `<agent-dir>/skills/.archive/<name>` or marks metadata in SQLite), and runs `run_curator(...)`
to detect duplicate/overlapping/stale skills and apply/propose updates.

Slash command:
    /curator [status | run [--apply|--dry-run] | pin <name> | unpin <name> | archive <name> | restore <name>]
"""
from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from ..resources import Skill, discover_skills, parse_frontmatter
from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

USAGE_DB_NAME = "skill_usage.sqlite"
STATE_ACTIVE, STATE_STALE, STATE_ARCHIVED = "active", "stale", "archived"
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in", "into",
    "is", "it", "of", "on", "or", "that", "the", "this", "to", "use", "when", "with", "you",
})


def _db_path(agent_dir: Path) -> Path:
    return Path(agent_dir) / USAGE_DB_NAME


def _state_path(agent_dir: Path) -> Path:
    return Path(agent_dir) / "curator_state.json"


def _archive_root(agent_dir: Path) -> Path:
    return Path(agent_dir) / "skills" / ".archive"


def _open_db(agent_dir: Path) -> sqlite3.Connection:
    path = _db_path(agent_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skill_stats (
            name TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'active',
            pinned INTEGER NOT NULL DEFAULT 0,
            source TEXT DEFAULT '',
            tags TEXT DEFAULT '[]',
            use_count INTEGER NOT NULL DEFAULT 0,
            view_count INTEGER NOT NULL DEFAULT 0,
            success_count INTEGER NOT NULL DEFAULT 0,
            failure_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL,
            last_used_at REAL,
            last_viewed_at REAL,
            archived_at REAL,
            archive_path TEXT DEFAULT '',
            notes TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skill_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            event_type TEXT NOT NULL,
            outcome TEXT DEFAULT '',
            session_id TEXT DEFAULT '',
            timestamp REAL NOT NULL,
            details TEXT DEFAULT ''
        )
    """)
    return conn


def _parse_tags(fm: Dict[str, Any]) -> List[str]:
    raw = fm.get("tags")
    if isinstance(raw, list):
        return [str(t).strip() for t in raw if str(t).strip()]
    if isinstance(raw, str) and raw.strip():
        s = raw.strip().strip("[]")
        return [t.strip().strip("\"'") for t in s.split(",") if t.strip()]
    return []


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["pinned"] = bool(d.get("pinned"))
    try:
        d["tags"] = json.loads(d.get("tags") or "[]")
    except ValueError:
        d["tags"] = []
    return d


def ensure_skill_row(
    agent_dir: Path,
    name: str,
    *,
    source: str = "",
    tags: Optional[List[str]] = None,
    created_at: Optional[float] = None,
) -> Dict[str, Any]:
    now = time.time() if created_at is None else float(created_at)
    with contextlib.closing(_open_db(agent_dir)) as conn:
        row = conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO skill_stats (name, state, pinned, source, tags, created_at) VALUES (?, 'active', 0, ?, ?, ?)",
                (name, source, json.dumps(tags or []), now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone()
        elif (source and not row["source"]) or tags:
            new_tags = json.dumps(tags) if tags else row["tags"]
            conn.execute("UPDATE skill_stats SET source = COALESCE(NULLIF(source, ''), ?), tags = ? WHERE name = ?",
                         (source, new_tags, name))
            conn.commit()
            row = conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone()
        return _row_to_dict(row)


def record_usage(
    agent_dir: Path,
    name: str,
    *,
    outcome: str = "success",
    event_type: str = "use",
    session_id: str = "",
    details: str = "",
    timestamp: Optional[float] = None,
    source: str = "",
    tags: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Record a skill invocation or view in `<agent-dir>/skill_usage.sqlite`."""
    ts = time.time() if timestamp is None else float(timestamp)
    ensure_skill_row(agent_dir, name, source=source, tags=tags, created_at=ts)
    with contextlib.closing(_open_db(agent_dir)) as conn:
        if event_type == "view":
            conn.execute(
                "UPDATE skill_stats SET view_count = view_count + 1, last_viewed_at = ? WHERE name = ?",
                (ts, name),
            )
        else:
            ok_inc = 1 if outcome == "success" else 0
            fail_inc = 1 if outcome in ("failure", "error") else 0
            conn.execute(
                """UPDATE skill_stats
                   SET use_count = use_count + 1,
                       success_count = success_count + ?,
                       failure_count = failure_count + ?,
                       last_used_at = ?,
                       state = CASE WHEN state = 'stale' THEN 'active' ELSE state END
                   WHERE name = ?""",
                (ok_inc, fail_inc, ts, name),
            )
        conn.execute(
            "INSERT INTO skill_events (name, event_type, outcome, session_id, timestamp, details) VALUES (?, ?, ?, ?, ?, ?)",
            (name, event_type, outcome, session_id, ts, details[:1000]),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone()
        return _row_to_dict(row)


def get_skill_stats(agent_dir: Path, name: str) -> Optional[Dict[str, Any]]:
    if not _db_path(agent_dir).exists():
        return None
    with contextlib.closing(_open_db(agent_dir)) as conn:
        row = conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone()
        return _row_to_dict(row) if row is not None else None


def all_skill_stats(agent_dir: Path) -> Dict[str, Dict[str, Any]]:
    if not _db_path(agent_dir).exists():
        return {}
    with contextlib.closing(_open_db(agent_dir)) as conn:
        return {r["name"]: _row_to_dict(r) for r in conn.execute("SELECT * FROM skill_stats").fetchall()}


def set_skill_state(agent_dir: Path, name: str, state: str, *, notes: Optional[str] = None) -> Dict[str, Any]:
    if state not in (STATE_ACTIVE, STATE_STALE, STATE_ARCHIVED):
        raise ValueError(f"invalid skill state '{state}'")
    ensure_skill_row(agent_dir, name)
    with contextlib.closing(_open_db(agent_dir)) as conn:
        if notes is not None:
            conn.execute("UPDATE skill_stats SET state = ?, notes = ? WHERE name = ?", (state, notes, name))
        else:
            conn.execute("UPDATE skill_stats SET state = ? WHERE name = ?", (state, name))
        conn.commit()
        return _row_to_dict(conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone())


def pin_skill(agent_dir: Path, name: str) -> Dict[str, Any]:
    ensure_skill_row(agent_dir, name)
    with contextlib.closing(_open_db(agent_dir)) as conn:
        conn.execute("UPDATE skill_stats SET pinned = 1 WHERE name = ?", (name,))
        conn.commit()
        return _row_to_dict(conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone())


def unpin_skill(agent_dir: Path, name: str) -> Dict[str, Any]:
    ensure_skill_row(agent_dir, name)
    with contextlib.closing(_open_db(agent_dir)) as conn:
        conn.execute("UPDATE skill_stats SET pinned = 0 WHERE name = ?", (name,))
        conn.commit()
        return _row_to_dict(conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone())


def archive_skill(agent_dir: Path, name: str, *, force: bool = False) -> Dict[str, Any]:
    """Archive a skill: moves `<agent-dir>/skills/<name>` into `<agent-dir>/skills/.archive/<name>` if local,
    and marks `state='archived'` in SQLite."""
    ensure_skill_row(agent_dir, name)
    cur = get_skill_stats(agent_dir, name) or {}
    if cur.get("pinned") and not force:
        raise ValueError(f"Skill '{name}' is pinned; unpin it before archiving")
    src = Path(agent_dir) / "skills" / name
    archive_dest = _archive_root(agent_dir) / name
    moved_path = ""
    if src.is_dir():
        archive_dest.parent.mkdir(parents=True, exist_ok=True)
        if archive_dest.exists():
            shutil.rmtree(archive_dest)
        shutil.move(str(src), str(archive_dest))
        moved_path = str(archive_dest)
    now = time.time()
    with contextlib.closing(_open_db(agent_dir)) as conn:
        conn.execute(
            "UPDATE skill_stats SET state = 'archived', archived_at = ?, archive_path = ? WHERE name = ?",
            (now, moved_path, name),
        )
        conn.commit()
        return _row_to_dict(conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone())


def restore_skill(agent_dir: Path, name: str) -> Dict[str, Any]:
    """Restore an archived skill from `.archive/<name>` (if moved) and mark `state='active'`."""
    cur = get_skill_stats(agent_dir, name) or {}
    arch = Path(cur.get("archive_path") or (_archive_root(agent_dir) / name))
    dest = Path(agent_dir) / "skills" / name
    if arch.is_dir() and not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(arch), str(dest))
    with contextlib.closing(_open_db(agent_dir)) as conn:
        conn.execute(
            "UPDATE skill_stats SET state = 'active', archived_at = NULL, archive_path = '' WHERE name = ?",
            (name,),
        )
        conn.commit()
        return _row_to_dict(conn.execute("SELECT * FROM skill_stats WHERE name = ?", (name,)).fetchone())


def _gather_skills(agent_dir: Path, session: Any = None, include_archived: bool = False) -> List[Skill]:
    if session is not None:
        diag: List[str] = []
        cap_roots = [str(p) for p in session.caps.skill_roots()] if hasattr(session, "caps") else []
        found = discover_skills(session.cwd, Path(agent_dir), bool(getattr(session, "trusted", False)), cap_roots, diag)
        seen = {s.name for s in found}
        for s in getattr(session, "skills", []) or []:
            if s.name not in seen:
                found.append(s)
                seen.add(s.name)
    else:
        diag = []
        found = discover_skills(str(agent_dir), Path(agent_dir), False, [], diag)
    if include_archived:
        arch = _archive_root(agent_dir)
        if arch.is_dir():
            seen = {s.name for s in found}
            for md in sorted(arch.glob("*/SKILL.md")):
                sname = md.parent.name
                if sname not in seen:
                    try:
                        fm, _ = parse_frontmatter(md.read_text(encoding="utf-8", errors="replace"))
                        found.append(Skill(name=str(fm.get("name") or sname), description=str(fm.get("description") or ""),
                                           file_path=str(md), base_dir=str(md.parent), source="archived", frontmatter=fm))
                    except OSError:
                        pass
    return found


def list_skills_with_telemetry(
    agent_dir: Path,
    *,
    session: Any = None,
    tag: Optional[str] = None,
    source: Optional[str] = None,
    pinned: Optional[bool] = None,
    state: Optional[str] = None,
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    stats_map = all_skill_stats(agent_dir)
    rows: List[Dict[str, Any]] = []
    for sk in _gather_skills(agent_dir, session=session, include_archived=include_archived):
        st = stats_map.get(sk.name) or {}
        sk_state = st.get("state") or ("archived" if sk.source == "archived" else STATE_ACTIVE)
        if not include_archived and sk_state == STATE_ARCHIVED:
            continue
        tags = sorted(set(_parse_tags(sk.frontmatter) + list(st.get("tags") or [])))
        is_pinned = bool(st.get("pinned", False))
        if tag and tag.lower() not in [t.lower() for t in tags]:
            continue
        if source and sk.source.lower() != source.lower():
            continue
        if pinned is not None and is_pinned != bool(pinned):
            continue
        if state and sk_state != state:
            continue
        rows.append({
            "name": sk.name,
            "description": sk.description,
            "source": sk.source,
            "tags": tags,
            "state": sk_state,
            "pinned": is_pinned,
            "file_path": sk.file_path,
            "use_count": int(st.get("use_count", 0) or 0),
            "view_count": int(st.get("view_count", 0) or 0),
            "success_count": int(st.get("success_count", 0) or 0),
            "failure_count": int(st.get("failure_count", 0) or 0),
            "last_used_at": st.get("last_used_at"),
            "last_viewed_at": st.get("last_viewed_at"),
        })
    return sorted(rows, key=lambda r: (not r["pinned"], r["name"]))


def view_skill(agent_dir: Path, name: str, *, session: Any = None, file: Optional[str] = None, record: bool = True) -> Dict[str, Any]:
    skills = _gather_skills(agent_dir, session=session, include_archived=True)
    sk = next((s for s in skills if s.name == name), None)
    if sk is None:
        raise FileNotFoundError(f"Unknown skill '{name}'")
    base = Path(sk.base_dir).resolve()
    target = (base / file).resolve() if file else Path(sk.file_path).resolve()
    if file and base not in target.parents and target != base:
        raise ValueError("support file path must stay inside the skill directory")
    if not target.is_file():
        raise FileNotFoundError(f"Skill file not found: {target}")
    content = target.read_text(encoding="utf-8", errors="replace")
    tags = _parse_tags(sk.frontmatter)
    if record:
        telemetry = record_usage(agent_dir, sk.name, event_type="view", outcome="success",
                                 source=sk.source, tags=tags)
    else:
        telemetry = get_skill_stats(agent_dir, sk.name) or ensure_skill_row(agent_dir, sk.name, source=sk.source, tags=tags)
    support_files = sorted(
        str(p.relative_to(base).as_posix())
        for p in base.rglob("*")
        if p.is_file() and p.name != "SKILL.md"
    )
    return {
        "name": sk.name,
        "description": sk.description,
        "source": sk.source,
        "tags": tags,
        "file_path": str(target),
        "content": content,
        "support_files": support_files,
        "telemetry": telemetry,
    }


def _tokens(text: str) -> Set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOPWORDS}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def run_curator(
    agent_dir: Path,
    skills: Optional[List[Skill]] = None,
    *,
    session: Any = None,
    stale_days: float = 14.0,
    archive_days: float = 30.0,
    similarity_threshold: float = 0.5,
    dry_run: bool = False,
    apply: bool = True,
    consolidate: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Run a curation pass: detect duplicate/overlapping skills and stale/unused skills.

    When `apply=True` and `dry_run=False`:
      - Marks unpinned inactive skills older than `stale_days` as `'stale'`.
      - Archives unpinned inactive skills older than `archive_days` via `archive_skill()`.
      - When `consolidate=True`, merges detected overlapping pairs into a unified skill (or updates
        the primary skill) and archives the secondary duplicate.
    """
    adir = Path(agent_dir)
    ts_now = time.time() if now is None else float(now)
    stale_cutoff = ts_now - float(stale_days) * 86400.0
    archive_cutoff = ts_now - float(archive_days) * 86400.0

    catalog = list(skills) if skills is not None else _gather_skills(adir, session=session, include_archived=False)
    stats_map = all_skill_stats(adir)

    token_map: Dict[str, Set[str]] = {}
    body_map: Dict[str, str] = {}
    for sk in catalog:
        try:
            raw = Path(sk.file_path).read_text(encoding="utf-8", errors="replace")
            _, body = parse_frontmatter(raw)
        except OSError:
            body = ""
        body_map[sk.name] = body.strip()
        token_map[sk.name] = _tokens(f"{sk.name.replace('-', ' ')} {sk.description} {body}")
        if sk.name not in stats_map:
            stats_map[sk.name] = ensure_skill_row(adir, sk.name, source=sk.source, tags=_parse_tags(sk.frontmatter), created_at=ts_now)

    # 1. Detect duplicate / overlapping pairs
    overlaps: List[Dict[str, Any]] = []
    names = [s.name for s in catalog]
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            sim = _jaccard(token_map[a], token_map[b])
            if sim >= similarity_threshold:
                sa, sb = stats_map[a], stats_map[b]
                # Prefer keeping pinned or more-used skill as primary
                a_rank = (1 if sa.get("pinned") else 0, int(sa.get("use_count", 0)) + int(sa.get("view_count", 0)))
                b_rank = (1 if sb.get("pinned") else 0, int(sb.get("use_count", 0)) + int(sb.get("view_count", 0)))
                primary, secondary = (a, b) if a_rank >= b_rank else (b, a)
                overlaps.append({
                    "skills": [a, b],
                    "primary": primary,
                    "secondary": secondary,
                    "similarity": round(sim, 3),
                    "action": "consolidate",
                })

    # 2. Detect stale / archive / failing candidates
    stale_candidates: List[str] = []
    archive_candidates: List[str] = []
    failing_candidates: List[str] = []
    pinned_protected: List[str] = []
    actions_taken: List[str] = []

    for sk in catalog:
        st = stats_map[sk.name]
        if st.get("pinned"):
            pinned_protected.append(sk.name)
            continue
        if st.get("state") == STATE_ARCHIVED:
            continue
        uses = int(st.get("use_count", 0) or 0)
        fails = int(st.get("failure_count", 0) or 0)
        succ = int(st.get("success_count", 0) or 0)
        if uses >= 2 and fails > succ:
            failing_candidates.append(sk.name)
        anchor = st.get("last_used_at") or st.get("last_viewed_at") or st.get("created_at") or ts_now
        if anchor <= archive_cutoff:
            archive_candidates.append(sk.name)
            if apply and not dry_run:
                archive_skill(adir, sk.name)
                actions_taken.append(f"archived:{sk.name}")
        elif anchor <= stale_cutoff:
            stale_candidates.append(sk.name)
            if apply and not dry_run and st.get("state") != STATE_STALE:
                set_skill_state(adir, sk.name, STATE_STALE)
                actions_taken.append(f"marked_stale:{sk.name}")

    consolidated: List[Dict[str, Any]] = []
    if consolidate and apply and not dry_run:
        archived_set = set(archive_candidates)
        for ov in overlaps:
            pri, sec = ov["primary"], ov["secondary"]
            if sec in archived_set or stats_map[sec].get("pinned"):
                continue
            pri_dir = adir / "skills" / pri
            pri_md = pri_dir / "SKILL.md"
            sec_body = body_map.get(sec, "")
            if pri_md.is_file() and sec_body:
                old = pri_md.read_text(encoding="utf-8", errors="replace")
                if sec_body not in old:
                    pri_md.write_text(old.rstrip() + f"\n\n<!-- Consolidated from {sec} -->\n{sec_body}\n", encoding="utf-8")
            archive_skill(adir, sec)
            archived_set.add(sec)
            consolidated.append({"primary": pri, "archived_duplicate": sec})
            actions_taken.append(f"consolidated:{pri}<-{sec}")

    if apply and not dry_run and session is not None and hasattr(session, "load_resources") and actions_taken:
        try:
            session.load_resources()
        except Exception:
            pass

    report = {
        "timestamp": ts_now,
        "dry_run": bool(dry_run or not apply),
        "checked": len(catalog),
        "overlaps": overlaps,
        "stale": stale_candidates,
        "archived_candidates": archive_candidates,
        "failing": failing_candidates,
        "pinned_protected": pinned_protected,
        "consolidated": consolidated,
        "actions_taken": actions_taken,
    }
    try:
        state = {"last_run_at": ts_now, "last_report": report}
        _state_path(adir).write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return report


def _tools(session: Any) -> Dict[str, ToolDef]:
    def exec_list(_id, p, signal=None, on_update=None, ctx=None):
        rows = list_skills_with_telemetry(
            session.agent_dir,
            session=session,
            tag=p.get("tag"),
            source=p.get("source"),
            pinned=p.get("pinned"),
            state=p.get("state"),
            include_archived=bool(p.get("include_archived", False)),
        )
        return text_result(json.dumps({"skills": rows, "count": len(rows)}, indent=2, ensure_ascii=False), {"count": len(rows)})

    def exec_view(_id, p, signal=None, on_update=None, ctx=None):
        name = str(p.get("name") or "").strip()
        if not name:
            raise ToolError("name is required")
        try:
            data = view_skill(session.agent_dir, name, session=session, file=p.get("file"))
        except (FileNotFoundError, ValueError) as e:
            raise ToolError(str(e)) from None
        return text_result(json.dumps(data, indent=2, ensure_ascii=False), {"name": name, "telemetry": data["telemetry"]})

    return {
        "skills_list": ToolDef(
            name="skills_list", label="List skills",
            description="List available skills with usage telemetry, filterable by tag, source, pinned or state.",
            parameters={"type": "object", "properties": {
                "tag": {"type": "string"}, "source": {"type": "string"},
                "pinned": {"type": "boolean"}, "state": {"type": "string"},
                "include_archived": {"type": "boolean"},
            }},
            execute=exec_list, prompt_snippet="List skills and usage telemetry", read_only=True,
        ),
        "skill_view": ToolDef(
            name="skill_view", label="View skill",
            description="Read a skill's full SKILL.md (or a support file inside it) along with its usage telemetry.",
            parameters={"type": "object", "properties": {
                "name": {"type": "string"}, "file": {"type": "string"},
            }, "required": ["name"]},
            execute=exec_view, prompt_snippet="Read full instructions and telemetry for a skill", read_only=True,
        ),
    }


def _skill_filter(session: Any, sk: Skill) -> Optional[str]:
    st = get_skill_stats(session.agent_dir, sk.name)
    if st and st.get("state") == STATE_ARCHIVED:
        return "archived by skill-curator"
    return None


def _after_tool(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    outcome = "error" if result.get("isError") else "success"
    if tool_name == "skill_manage":
        name = str(args.get("name") or "").strip()
        action = str(args.get("action") or "").strip()
        if name and action in ("create", "edit", "patch", "write_file"):
            record_usage(session.agent_dir, name, outcome=outcome, event_type=f"manage:{action}",
                         session_id=session.sessions.session_id)
    elif tool_name == "read" and not result.get("isError"):
        path_str = str(args.get("path") or "")
        if path_str.endswith("SKILL.md"):
            p = Path(path_str)
            if not p.is_absolute():
                p = Path(session.cwd) / p
            for sk in getattr(session, "skills", []) or []:
                try:
                    if Path(sk.file_path).resolve() == p.resolve():
                        record_usage(session.agent_dir, sk.name, outcome="success", event_type="use",
                                     session_id=session.sessions.session_id)
                        break
                except OSError:
                    continue
    return None


def _on_prompt(session: Any, text: str) -> Any:
    if text.startswith("/skill:"):
        sp = text.find(" ")
        name = text[7:] if sp == -1 else text[7:sp]
        if any(sk.name == name for sk in getattr(session, "skills", []) or []):
            record_usage(session.agent_dir, name, outcome="success", event_type="use",
                         session_id=session.sessions.session_id)
    return None


def command(session: Any, args: str) -> str:
    """`/curator [status|run|pin <name>|unpin <name>|archive <name>|restore <name>]`."""
    parts = args.strip().split()
    sub = parts[0].lower() if parts else "status"
    adir = Path(session.agent_dir)

    if sub == "status":
        rows = list_skills_with_telemetry(adir, session=session, include_archived=True)
        counts = {STATE_ACTIVE: 0, STATE_STALE: 0, STATE_ARCHIVED: 0}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        pinned = sum(1 for r in rows if r["pinned"])
        lines = [
            f"Skill Curator: {len(rows)} skill(s) — active={counts[STATE_ACTIVE]}, stale={counts[STATE_STALE]}, "
            f"archived={counts[STATE_ARCHIVED]}, pinned={pinned}",
        ]
        for r in rows[:20]:
            pin_tag = " [pinned]" if r["pinned"] else ""
            lines.append(f"  {r['name']:<24} {r['state']:<8} uses={r['use_count']} views={r['view_count']}{pin_tag}")
        return "\n".join(lines)

    if sub == "run":
        flags = set(parts[1:])
        dry = "--dry-run" in flags
        cons = "--consolidate" in flags
        rep = run_curator(adir, session=session, dry_run=dry, apply=not dry, consolidate=cons)
        return (
            f"Curator pass ({'dry-run' if rep['dry_run'] else 'applied'}): checked={rep['checked']}, "
            f"overlaps={len(rep['overlaps'])}, stale={len(rep['stale'])}, "
            f"archived={len(rep['archived_candidates'])}, actions={len(rep['actions_taken'])}"
        )

    if sub == "pin" and len(parts) >= 2:
        row = pin_skill(adir, parts[1])
        return f"Pinned skill '{row['name']}'."

    if sub == "unpin" and len(parts) >= 2:
        row = unpin_skill(adir, parts[1])
        return f"Unpinned skill '{row['name']}'."

    if sub == "archive" and len(parts) >= 2:
        try:
            row = archive_skill(adir, parts[1])
        except ValueError as e:
            return str(e)
        if hasattr(session, "load_resources"):
            session.load_resources()
        return f"Archived skill '{row['name']}'."

    if sub == "restore" and len(parts) >= 2:
        row = restore_skill(adir, parts[1])
        if hasattr(session, "load_resources"):
            session.load_resources()
        return f"Restored skill '{row['name']}'."

    return "Usage: /curator [status | run [--dry-run] [--consolidate] | pin <name> | unpin <name> | archive <name> | restore <name>]"


CAPABILITIES = [
    Capability(
        "skill-curator",
        "Skill curator",
        "Skill discovery (skills_list, skill_view), SQLite usage telemetry, pin/archive lifecycle, and /curator consolidation.",
        "Hermes curator + skills_list/skill_view",
        tools=_tools,
        skill_filter=_skill_filter,
        after_tool=_after_tool,
        on_prompt=_on_prompt,
        commands=lambda s: {"curator": ("Inspect usage telemetry, pin/archive skills, and run curation passes",
                                        lambda args: command(s, args))},
    ),
]
