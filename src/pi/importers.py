"""Foreign harness importers: Cursor, Windsurf, Cline, OpenCode, Claude Code, Codex, Hermes, OpenClaw -> Pi/Omni."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import resources as res
from .session import SESSION_VERSION, now_iso, now_ms, session_dir_for

HARNESS_SOURCES = (
    "cursor",
    "windsurf",
    "cline",
    "opencode",
    "claude",
    "codex",
    "hermes",
    "openclaw",
)

_SOURCE_ALIASES = {
    "claude-code": "claude",
    "claude_code": "claude",
    "claudecode": "claude",
    "open-code": "opencode",
    "open_code": "opencode",
    "open-claw": "openclaw",
    "open_claw": "openclaw",
}

_AT_INCLUDE_RE = re.compile(r"(?m)(^|[ \t])@((?:\./|\.\./|~/|/)?[^\s`'\"]+\.[A-Za-z0-9_]+|(?:\./|\.\./|~/|/)[^\s`'\"]+)")


def normalize_source(source: str) -> str:
    s = str(source or "").strip().lower()
    return _SOURCE_ALIASES.get(s, s)


# ---------------------------------------------------------------------------------------- @-include & parsers
def expand_at_includes(
    text: str,
    base_dir: Path,
    max_depth: int = 5,
    _seen: Optional[Set[str]] = None,
) -> str:
    """Recursively expand `@path/to/file` directives outside fenced code blocks, guarding against cycles."""
    if max_depth <= 0 or not text:
        return text
    seen = set(_seen or ())
    base = Path(base_dir)
    lines = text.splitlines(keepends=True)
    out: List[str] = []
    in_fence = False

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue

        def _replace(m: re.Match[str]) -> str:
            prefix, raw_ref = m.group(1), m.group(2).rstrip(",;:")
            trail = m.group(2)[len(raw_ref):]
            if raw_ref.startswith("~/"):
                cand = Path(os.path.expanduser(raw_ref))
            else:
                cand = Path(raw_ref) if os.path.isabs(raw_ref) else (base / raw_ref)
            try:
                resolved = str(cand.resolve())
            except OSError:
                return m.group(0)
            if not cand.is_file() or resolved in seen:
                return m.group(0)
            try:
                sub = cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return m.group(0)
            expanded = expand_at_includes(sub, cand.parent, max_depth - 1, seen | {resolved})
            return f"{prefix}{expanded.rstrip()}{trail}"

        out.append(_AT_INCLUDE_RE.sub(_replace, line))
    return "".join(out)


def _parse_yaml_basic(text: str) -> Dict[str, Any]:
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    # Pure-Python indentation-based YAML subset (mappings + lists + scalars)
    lines = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, raw.strip()))

    def scalar(val: str) -> Any:
        v = val.strip()
        if not v:
            return ""
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            return v[1:-1]
        if v.lower() == "true":
            return True
        if v.lower() == "false":
            return False
        if v.lower() in ("null", "~"):
            return None
        if re.fullmatch(r"-?\d+", v):
            return int(v)
        if re.fullmatch(r"-?\d+\.\d+", v):
            return float(v)
        if v.startswith("[") and v.endswith("]"):
            return [scalar(x) for x in v[1:-1].split(",") if x.strip()]
        return v

    def parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        if lines[idx][1].startswith("- "):
            arr: List[Any] = []
            while idx < len(lines) and lines[idx][0] >= min_indent and lines[idx][1].startswith("- "):
                item_str = lines[idx][1][2:].strip()
                if ":" in item_str and not item_str.startswith(("http://", "https://")):
                    k, v = item_str.split(":", 1)
                    obj: Dict[str, Any] = {k.strip(): scalar(v)}
                    cur_i = lines[idx][0]
                    idx += 1
                    while idx < len(lines) and lines[idx][0] > cur_i and not lines[idx][1].startswith("- "):
                        ck, cv = lines[idx][1].split(":", 1)
                        obj[ck.strip()] = scalar(cv)
                        idx += 1
                    arr.append(obj)
                else:
                    arr.append(scalar(item_str))
                    idx += 1
            return arr, idx
        mapping: Dict[str, Any] = {}
        cur_indent = lines[idx][0]
        while idx < len(lines):
            ind, content = lines[idx]
            if ind < min_indent or ind < cur_indent or content.startswith("- "):
                break
            if ":" not in content:
                idx += 1
                continue
            k, v = content.split(":", 1)
            key = k.strip().strip('"').strip("'")
            v = v.strip()
            idx += 1
            if not v and idx < len(lines) and lines[idx][0] > ind:
                nested, idx = parse_block(idx, ind + 1)
                mapping[key] = nested
            else:
                mapping[key] = scalar(v)
        return mapping, idx

    res_obj, _ = parse_block(0, 0)
    return res_obj if isinstance(res_obj, dict) else {}


def _parse_toml_basic(text: str) -> Dict[str, Any]:
    try:
        import tomllib  # Python 3.11+
        return tomllib.loads(text)
    except Exception:
        pass
    out: Dict[str, Any] = {}
    cur = out
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = out
            for part in s[1:-1].split("."):
                cur = cur.setdefault(part.strip().strip('"').strip("'"), {})
        elif "=" in s:
            k, v = s.split("=", 1)
            val: Any = v.strip()
            if val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            elif val.startswith("[") and val.endswith("]"):
                val = [x.strip().strip('"').strip("'") for x in val[1:-1].split(",") if x.strip()]
            elif val == "true":
                val = True
            elif val == "false":
                val = False
            cur[k.strip()] = val
    return out


# ---------------------------------------------------------------------------------------- file helpers
def _read_json(path: Path) -> Dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _merge_json_file(target: Path, patch: Dict[str, Any], dry_run: bool, key: str = "") -> Dict[str, Any]:
    existing = _read_json(target)
    if key:
        sub = dict(existing.get(key) or {})
        added = [k for k in patch if k not in sub]
        for k, v in patch.items():
            sub.setdefault(k, v)
        existing[key] = sub
    else:
        added = [k for k in patch if k not in existing]
        for k, v in patch.items():
            existing.setdefault(k, v)
    if not dry_run and added:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"target": str(target), "added_keys": added}


def _copy_skill_dir(src_dir: Path, dest_dir: Path, dry_run: bool) -> bool:
    if not (src_dir / "SKILL.md").is_file() and not src_dir.is_file():
        return False
    if dry_run:
        return True
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    if src_dir.is_file():
        target = dest_dir / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_dir, target)
    else:
        if dest_dir.exists():
            return False
        shutil.copytree(src_dir, dest_dir)
    return True


def _write_rule(
    agent_dir: Path,
    name: str,
    body: str,
    *,
    always: bool = True,
    description: str = "",
    condition: Any = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-") or "imported-rule"
    dest = Path(agent_dir) / "rules" / f"{safe_name}.md"
    fm_lines = ["---", f"name: {safe_name}"]
    if description:
        fm_lines.append(f"description: {json.dumps(description, ensure_ascii=False)}")
    if condition:
        fm_lines.append(f"condition: {json.dumps(condition, ensure_ascii=False)}")
    elif always:
        fm_lines.append("alwaysApply: true")
    fm_lines.append("---")
    text = "\n".join(fm_lines) + "\n\n" + body.strip() + "\n"
    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return {"name": safe_name, "dest": str(dest), "chars": len(body.strip())}


# ---------------------------------------------------------------------------------------- session conversion
def _normalize_role_msg(role: str, content: Any, timestamp_ms: int) -> Optional[Dict[str, Any]]:
    r = str(role or "").lower()
    if r == "model":
        r = "assistant"
    if r not in ("user", "assistant", "toolresult", "tool_result"):
        return None
    if r in ("toolresult", "tool_result"):
        r = "toolResult"
    if isinstance(content, str):
        norm_c: Any = content if r == "user" else [{"type": "text", "text": content}]
    elif isinstance(content, list):
        blocks = []
        for b in content:
            if isinstance(b, str):
                blocks.append({"type": "text", "text": b})
            elif isinstance(b, dict):
                bt = b.get("type")
                if bt == "text":
                    blocks.append({"type": "text", "text": str(b.get("text") or "")})
                elif bt == "thinking":
                    blocks.append({"type": "thinking", "thinking": str(b.get("thinking") or b.get("text") or "")})
                elif bt in ("tool_use", "toolCall"):
                    blocks.append({
                        "type": "toolCall",
                        "id": b.get("id") or f"call_{secrets.token_hex(4)}",
                        "name": b.get("name") or "tool",
                        "arguments": b.get("input") if "input" in b else (b.get("arguments") or {}),
                    })
                else:
                    blocks.append(b)
        norm_c = blocks
    else:
        norm_c = str(content or "")
    return {"role": r, "content": norm_c, "timestamp": timestamp_ms}


def _convert_session_records(source: str, src_path: Path, default_cwd: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Parse a foreign session file into `(session_id, cwd, [Pi message dicts])`."""
    sid = src_path.stem
    cwd = default_cwd
    msgs: List[Dict[str, Any]] = []
    raw_text = src_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_text:
        return sid, cwd, msgs

    # JSON array/object (e.g. Hermes JSON session)
    if raw_text.startswith("{") and "\n" not in raw_text or (raw_text.startswith("{") and '"messages"' in raw_text[:400]):
        try:
            obj = json.loads(raw_text)
            if isinstance(obj, dict) and isinstance(obj.get("messages"), list):
                sid = str(obj.get("session_id") or obj.get("id") or sid)
                cwd = str(obj.get("cwd") or default_cwd)
                for item in obj["messages"]:
                    if isinstance(item, dict):
                        m = _normalize_role_msg(item.get("role", ""), item.get("content", ""), now_ms())
                        if m:
                            msgs.append(m)
                return sid, cwd, msgs
        except ValueError:
            pass

    # JSONL
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("cwd"):
            cwd = str(rec["cwd"])
        if rec.get("sessionId"):
            sid = str(rec["sessionId"])
        rtype = rec.get("type")
        if rtype == "session":
            sid = str(rec.get("id") or sid)
            cwd = str(rec.get("cwd") or cwd)
            continue
        if rtype == "session_meta" and isinstance(rec.get("payload"), dict):
            sid = str(rec["payload"].get("id") or sid)
            cwd = str(rec["payload"].get("cwd") or cwd)
            continue
        if rtype == "response_item" and isinstance(rec.get("payload"), dict):
            pl = rec["payload"]
            if pl.get("type") == "message":
                m = _normalize_role_msg(pl.get("role", ""), pl.get("content", ""), now_ms())
                if m:
                    msgs.append(m)
            continue
        if isinstance(rec.get("msg"), dict):
            mg = rec["msg"]
            mt = mg.get("type")
            if mt in ("user_message", "agent_message"):
                m = _normalize_role_msg("user" if mt == "user_message" else "assistant", mg.get("message", ""), now_ms())
                if m:
                    msgs.append(m)
                continue
        if isinstance(rec.get("message"), dict) and rec["message"].get("role"):
            inner = rec["message"]
            m = _normalize_role_msg(inner.get("role", ""), inner.get("content", ""), int(inner.get("timestamp") or now_ms()))
            if m:
                msgs.append(m)
            continue
        if rec.get("role"):
            m = _normalize_role_msg(rec.get("role", ""), rec.get("content", ""), int(rec.get("timestamp") or now_ms()))
            if m:
                msgs.append(m)
    return sid, cwd, msgs


def _write_pi_v3_session(agent_dir: Path, sid: str, cwd: str, msgs: List[Dict[str, Any]], source: str) -> Path:
    sdir = session_dir_for(cwd, agent_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    ts = now_iso()
    stamp = ts.replace(":", "-").replace(".", "-")
    try:
        norm_sid = str(uuid.UUID(sid))
    except Exception:
        norm_sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source}:{sid}"))
    out_path = sdir / f"{stamp}_{norm_sid}.jsonl"
    header = {"type": "session", "version": SESSION_VERSION, "id": norm_sid, "timestamp": ts, "cwd": cwd, "importedFrom": source}
    lines = [json.dumps(header, ensure_ascii=False)]
    prev_id: Optional[str] = None
    for msg in msgs:
        eid = secrets.token_hex(4)
        entry = {"type": "message", "id": eid, "parentId": prev_id, "timestamp": ts, "message": msg}
        lines.append(json.dumps(entry, ensure_ascii=False))
        prev_id = eid
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def _session_candidates(source: str, home: Path, source_dir: Optional[Path] = None) -> List[Path]:
    if source_dir is not None:
        p = Path(source_dir)
        if p.is_file():
            return [p]
        if p.is_dir():
            return sorted(list(p.rglob("*.jsonl")) + list(p.rglob("*.json")))
        return []
    if source == "claude":
        d = home / ".claude" / "projects"
        return sorted(d.rglob("*.jsonl")) if d.is_dir() else []
    if source == "codex":
        d = home / ".codex" / "sessions"
        return sorted(d.rglob("*.jsonl")) if d.is_dir() else []
    if source == "hermes":
        d = home / ".hermes" / "sessions"
        return sorted(list(d.rglob("*.jsonl")) + list(d.rglob("*.json"))) if d.is_dir() else []
    if source == "openclaw":
        files: List[Path] = []
        for sub in (home / ".openclaw" / "sessions", home / ".openclaw" / "agents"):
            if sub.is_dir():
                files.extend(sorted(sub.rglob("*.jsonl")))
        return files
    return []


def import_foreign_sessions(
    source: str,
    agent_dir: Path,
    source_dir: Optional[Path] = None,
    dry_run: bool = True,
    *,
    cwd: Optional[str] = None,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Import foreign harness session logs (`claude`, `codex`, `hermes`, `openclaw`) into Pi JSONL v3."""
    norm = normalize_source(source)
    agent = Path(agent_dir)
    home_dir = Path(home) if home is not None else Path.home()
    default_cwd = os.path.abspath(cwd or os.getcwd())
    files = _session_candidates(norm, home_dir, source_dir)
    imported: List[Dict[str, Any]] = []
    warnings: List[str] = []

    for f in files:
        try:
            sid, scwd, msgs = _convert_session_records(norm, f, default_cwd)
        except Exception as e:
            warnings.append(f"{f}: {e}")
            continue
        if not msgs:
            continue
        dest = None if dry_run else str(_write_pi_v3_session(agent, sid, scwd, msgs, norm))
        imported.append({
            "source_file": str(f),
            "session_id": sid,
            "cwd": scwd,
            "messages": len(msgs),
            "dest": dest,
        })
    return {"source": norm, "dry_run": dry_run, "sessions": imported, "warnings": warnings}


# ---------------------------------------------------------------------------------------- harness importers
def _import_mcp_servers(agent_dir: Path, servers: Dict[str, Any], dry_run: bool, report: Dict[str, Any]) -> None:
    clean: Dict[str, Any] = {}
    for name, cfg in servers.items():
        if isinstance(cfg, dict) and (cfg.get("command") or cfg.get("url")):
            clean[str(name)] = dict(cfg)
    if clean:
        res_info = _merge_json_file(Path(agent_dir) / "mcp.json", clean, dry_run, key="mcpServers")
        if res_info["added_keys"]:
            report["configs"].append(res_info)
            if not dry_run:
                report["written"].append(res_info["target"])


def _import_skills_from_roots(roots: Iterable[Path], agent_dir: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                dest = Path(agent_dir) / "skills" / child.name
                if _copy_skill_dir(child, dest, dry_run):
                    report["skills"].append({"name": child.name, "src": str(child), "dest": str(dest)})
                    if not dry_run:
                        report["written"].append(str(dest))


def _import_cursor(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    rules_dir = cwd / ".cursor" / "rules"
    if rules_dir.is_dir():
        for f in sorted(list(rules_dir.glob("*.mdc")) + list(rules_dir.glob("*.md"))):
            fm, body = res.parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
            expanded = expand_at_includes(body, f.parent)
            info = _write_rule(
                agent_dir,
                f"cursor-{f.stem}",
                expanded,
                always=bool(fm.get("alwaysApply", True)),
                description=str(fm.get("description") or ""),
                dry_run=dry_run,
            )
            report["rules"].append(info)
            if not dry_run:
                report["written"].append(info["dest"])
    legacy = cwd / ".cursorrules"
    if legacy.is_file():
        body = expand_at_includes(legacy.read_text(encoding="utf-8", errors="replace"), cwd)
        info = _write_rule(agent_dir, "cursorrules", body, always=True, description="Imported from .cursorrules", dry_run=dry_run)
        report["rules"].append(info)
        if not dry_run:
            report["written"].append(info["dest"])
    for mcp_file in (cwd / ".cursor" / "mcp.json", home / ".cursor" / "mcp.json"):
        if mcp_file.is_file():
            _import_mcp_servers(agent_dir, _read_json(mcp_file).get("mcpServers") or {}, dry_run, report)
    _import_skills_from_roots([cwd / ".cursor" / "skills", home / ".cursor" / "skills"], agent_dir, dry_run, report)


def _import_windsurf(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    ws_file = cwd / ".windsurfrules"
    if ws_file.is_file():
        body = expand_at_includes(ws_file.read_text(encoding="utf-8", errors="replace"), cwd)
        info = _write_rule(agent_dir, "windsurfrules", body, always=True, description="Imported from .windsurfrules", dry_run=dry_run)
        report["rules"].append(info)
        if not dry_run:
            report["written"].append(info["dest"])
    ws_dir = cwd / ".windsurf" / "rules"
    if ws_dir.is_dir():
        for f in sorted(ws_dir.glob("*.md")):
            fm, body = res.parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
            info = _write_rule(
                agent_dir,
                f"windsurf-{f.stem}",
                expand_at_includes(body, f.parent),
                always=fm.get("trigger") in (None, "always_on", "always"),
                description=str(fm.get("description") or ""),
                dry_run=dry_run,
            )
            report["rules"].append(info)
            if not dry_run:
                report["written"].append(info["dest"])
    mcp_file = home / ".codeium" / "windsurf" / "mcp_config.json"
    if mcp_file.is_file():
        _import_mcp_servers(agent_dir, _read_json(mcp_file).get("mcpServers") or {}, dry_run, report)


def _import_cline(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    cline = cwd / ".clinerules"
    if cline.is_file():
        body = expand_at_includes(cline.read_text(encoding="utf-8", errors="replace"), cwd)
        info = _write_rule(agent_dir, "clinerules", body, always=True, description="Imported from .clinerules", dry_run=dry_run)
        report["rules"].append(info)
        if not dry_run:
            report["written"].append(info["dest"])
    elif cline.is_dir():
        for f in sorted(cline.glob("*.md")):
            body = expand_at_includes(f.read_text(encoding="utf-8", errors="replace"), f.parent)
            info = _write_rule(agent_dir, f"cline-{f.stem}", body, always=True, dry_run=dry_run)
            report["rules"].append(info)
            if not dry_run:
                report["written"].append(info["dest"])
    for mcp_file in (cwd / "cline_mcp_settings.json", home / ".cline" / "cline_mcp_settings.json"):
        if mcp_file.is_file():
            _import_mcp_servers(agent_dir, _read_json(mcp_file).get("mcpServers") or {}, dry_run, report)


def _import_opencode(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    for cfg_path in (cwd / "opencode.json", home / ".config" / "opencode" / "opencode.json"):
        if not cfg_path.is_file():
            continue
        data = _read_json(cfg_path)
        if data.get("model"):
            res_info = _merge_json_file(Path(agent_dir) / "settings.json", {"defaultModel": str(data["model"])}, dry_run)
            if res_info["added_keys"]:
                report["configs"].append(res_info)
                if not dry_run:
                    report["written"].append(res_info["target"])
        mcp_raw = data.get("mcp") or data.get("mcpServers") or {}
        if isinstance(mcp_raw, dict):
            converted: Dict[str, Any] = {}
            for name, mcfg in mcp_raw.items():
                if not isinstance(mcfg, dict):
                    continue
                if isinstance(mcfg.get("command"), list) and mcfg["command"]:
                    converted[name] = {
                        "command": mcfg["command"][0],
                        "args": mcfg["command"][1:],
                        **({"env": mcfg["environment"]} if isinstance(mcfg.get("environment"), dict) else {}),
                    }
                elif mcfg.get("url"):
                    converted[name] = {
                        "url": mcfg["url"],
                        **({"headers": mcfg["headers"]} if isinstance(mcfg.get("headers"), dict) else {}),
                    }
                elif mcfg.get("command"):
                    converted[name] = dict(mcfg)
            _import_mcp_servers(agent_dir, converted, dry_run, report)
        for instr in data.get("instructions") or []:
            ip = cfg_path.parent / str(instr)
            if ip.is_file():
                body = expand_at_includes(ip.read_text(encoding="utf-8", errors="replace"), ip.parent)
                info = _write_rule(agent_dir, f"opencode-{ip.stem}", body, always=True, dry_run=dry_run)
                report["rules"].append(info)
                if not dry_run:
                    report["written"].append(info["dest"])
    _import_skills_from_roots([cwd / ".opencode" / "skills", home / ".config" / "opencode" / "skills"], agent_dir, dry_run, report)


def _import_claude(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    for label, p in (
        ("claude-project", cwd / "CLAUDE.md"),
        ("claude-dot", cwd / ".claude" / "CLAUDE.md"),
        ("claude-global", home / ".claude" / "CLAUDE.md"),
    ):
        if p.is_file():
            body = expand_at_includes(p.read_text(encoding="utf-8", errors="replace"), p.parent)
            info = _write_rule(agent_dir, label, body, always=True, description=f"Imported from {p.name}", dry_run=dry_run)
            report["rules"].append(info)
            if not dry_run:
                report["written"].append(info["dest"])
    for rdir in (cwd / ".claude" / "rules", home / ".claude" / "rules"):
        if rdir.is_dir():
            for f in sorted(rdir.glob("*.md")):
                fm, body = res.parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
                info = _write_rule(agent_dir, f"claude-{f.stem}", expand_at_includes(body, f.parent),
                                   always=True, description=str(fm.get("description") or ""), dry_run=dry_run)
                report["rules"].append(info)
                if not dry_run:
                    report["written"].append(info["dest"])
    for spath in (cwd / ".claude" / "settings.json", home / ".claude" / "settings.json"):
        if spath.is_file():
            data = _read_json(spath)
            if isinstance(data.get("hooks"), dict):
                res_info = _merge_json_file(Path(agent_dir) / "hooks.json", data["hooks"], dry_run, key="hooks")
                if res_info["added_keys"]:
                    report["configs"].append(res_info)
                    if not dry_run:
                        report["written"].append(res_info["target"])
    for mpath in (cwd / ".mcp.json", home / ".claude.json"):
        if mpath.is_file():
            _import_mcp_servers(agent_dir, _read_json(mpath).get("mcpServers") or {}, dry_run, report)
    _import_skills_from_roots([cwd / ".claude" / "skills", home / ".claude" / "skills"], agent_dir, dry_run, report)
    for adir in (cwd / ".claude" / "agents", home / ".claude" / "agents"):
        if adir.is_dir():
            for f in sorted(adir.glob("*.md")):
                dest = Path(agent_dir) / "agents" / f.name
                report["agents"].append({"name": f.stem, "src": str(f), "dest": str(dest)})
                if not dry_run:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, dest)
                    report["written"].append(str(dest))
    sess = import_foreign_sessions("claude", agent_dir, dry_run=dry_run, cwd=str(cwd), home=home)
    report["sessions"].extend(sess["sessions"])
    report["warnings"].extend(sess["warnings"])


def _import_codex(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    codex_dir = home / ".codex"
    toml_path = codex_dir / "config.toml"
    json_path = codex_dir / "config.json"
    cfg = _parse_toml_basic(toml_path.read_text(encoding="utf-8", errors="replace")) if toml_path.is_file() else (
        _read_json(json_path) if json_path.is_file() else {}
    )
    if cfg.get("model"):
        res_info = _merge_json_file(Path(agent_dir) / "settings.json", {"defaultModel": str(cfg["model"])}, dry_run)
        if res_info["added_keys"]:
            report["configs"].append(res_info)
            if not dry_run:
                report["written"].append(res_info["target"])
    if isinstance(cfg.get("mcp_servers"), dict):
        _import_mcp_servers(agent_dir, cfg["mcp_servers"], dry_run, report)
    agents_md = codex_dir / "AGENTS.md"
    if agents_md.is_file():
        body = expand_at_includes(agents_md.read_text(encoding="utf-8", errors="replace"), codex_dir)
        info = _write_rule(agent_dir, "codex-agents", body, always=True, dry_run=dry_run)
        report["rules"].append(info)
        if not dry_run:
            report["written"].append(info["dest"])
    _import_skills_from_roots([codex_dir / "skills"], agent_dir, dry_run, report)
    sess = import_foreign_sessions("codex", agent_dir, dry_run=dry_run, cwd=str(cwd), home=home)
    report["sessions"].extend(sess["sessions"])
    report["warnings"].extend(sess["warnings"])


def _import_hermes(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    hdir = home / ".hermes"
    cfg_path = hdir / "config.yaml"
    if cfg_path.is_file():
        cfg = _parse_yaml_basic(cfg_path.read_text(encoding="utf-8", errors="replace"))
        model_val = cfg.get("model")
        if isinstance(model_val, dict):
            model_val = model_val.get("default") or model_val.get("name")
        if isinstance(model_val, str) and model_val:
            res_info = _merge_json_file(Path(agent_dir) / "settings.json", {"defaultModel": model_val}, dry_run)
            if res_info["added_keys"]:
                report["configs"].append(res_info)
                if not dry_run:
                    report["written"].append(res_info["target"])
        if isinstance(cfg.get("mcp_servers"), dict):
            _import_mcp_servers(agent_dir, cfg["mcp_servers"], dry_run, report)
    mem_dir = hdir / "memories"
    if mem_dir.is_dir():
        for fname in ("MEMORY.md", "USER.md"):
            src = mem_dir / fname
            if src.is_file():
                dest = Path(agent_dir) / "memories" / fname
                report["memories"].append({"file": fname, "src": str(src), "dest": str(dest)})
                if not dry_run:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                    report["written"].append(str(dest))
    _import_skills_from_roots([hdir / "skills"], agent_dir, dry_run, report)
    sess = import_foreign_sessions("hermes", agent_dir, dry_run=dry_run, cwd=str(cwd), home=home)
    report["sessions"].extend(sess["sessions"])
    report["warnings"].extend(sess["warnings"])


def _import_openclaw(agent_dir: Path, cwd: Path, home: Path, dry_run: bool, report: Dict[str, Any]) -> None:
    ocdir = home / ".openclaw"
    cfg_path = ocdir / "openclaw.json"
    if cfg_path.is_file():
        cfg = _read_json(cfg_path)
        agents_cfg = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
        defaults = agents_cfg.get("defaults") if isinstance(agents_cfg.get("defaults"), dict) else {}
        model_val = defaults.get("model") or cfg.get("model")
        if isinstance(model_val, dict):
            model_val = model_val.get("primary") or model_val.get("default")
        if isinstance(model_val, str) and model_val:
            res_info = _merge_json_file(Path(agent_dir) / "settings.json", {"defaultModel": model_val}, dry_run)
            if res_info["added_keys"]:
                report["configs"].append(res_info)
                if not dry_run:
                    report["written"].append(res_info["target"])
        if isinstance(cfg.get("mcpServers"), dict):
            _import_mcp_servers(agent_dir, cfg["mcpServers"], dry_run, report)
    _import_skills_from_roots([ocdir / "skills", ocdir / "workspace" / "skills"], agent_dir, dry_run, report)
    sess = import_foreign_sessions("openclaw", agent_dir, dry_run=dry_run, cwd=str(cwd), home=home)
    report["sessions"].extend(sess["sessions"])
    report["warnings"].extend(sess["warnings"])


_IMPORTERS = {
    "cursor": _import_cursor,
    "windsurf": _import_windsurf,
    "cline": _import_cline,
    "opencode": _import_opencode,
    "claude": _import_claude,
    "codex": _import_codex,
    "hermes": _import_hermes,
    "openclaw": _import_openclaw,
}


def import_from_harness(
    source: str,
    agent_dir: Path,
    cwd: Optional[str] = None,
    dry_run: bool = True,
    *,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Import configs, rules, skills, agents, memories, and sessions from a foreign harness into Omni/Pi."""
    norm = normalize_source(source)
    if norm != "all" and norm not in _IMPORTERS:
        raise ValueError(f"Unknown harness source '{source}'. Supported: {', '.join(HARNESS_SOURCES)}, all")
    agent = Path(agent_dir)
    cwd_path = Path(os.path.abspath(cwd or os.getcwd()))
    home_path = Path(home) if home is not None else Path.home()
    report: Dict[str, Any] = {
        "source": norm,
        "dry_run": bool(dry_run),
        "configs": [],
        "rules": [],
        "skills": [],
        "agents": [],
        "memories": [],
        "sessions": [],
        "written": [],
        "warnings": [],
    }
    targets = list(HARNESS_SOURCES) if norm == "all" else [norm]
    for src in targets:
        _IMPORTERS[src](agent, cwd_path, home_path, bool(dry_run), report)
    return report


def cli(argv: List[str], agent_dir: Optional[Path] = None) -> int:
    """CLI entrypoint for `omni import ...`."""
    agent = Path(agent_dir) if agent_dir else res.agent_dir()
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(
            "usage: omni import <source|all> [--cwd DIR] [--home DIR] [--apply] [--dry-run] [--json]\n"
            "       omni import list [--cwd DIR] [--home DIR] [--json]\n"
            f"sources: {', '.join(HARNESS_SOURCES)}"
        )
        return 0
    sub = argv[0]
    rest = argv[1:]
    cwd: Optional[str] = None
    home: Optional[Path] = None
    dry_run = True
    as_json = "--json" in rest
    pos: List[str] = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--cwd" and i + 1 < len(rest):
            cwd = rest[i + 1]
            i += 2
            continue
        if a == "--home" and i + 1 < len(rest):
            home = Path(rest[i + 1])
            i += 2
            continue
        if a == "--apply":
            dry_run = False
        elif a == "--dry-run":
            dry_run = True
        elif a == "--json":
            as_json = True
        elif not a.startswith("-"):
            pos.append(a)
        else:
            print(f"unknown option: {a}")
            return 2
        i += 1

    if sub == "list":
        res_map = {s: import_from_harness(s, agent, cwd=cwd, dry_run=True, home=home) for s in HARNESS_SOURCES}
        if as_json:
            print(json.dumps(res_map, indent=2))
        else:
            for s, r in res_map.items():
                n = len(r["configs"]) + len(r["rules"]) + len(r["skills"]) + len(r["agents"]) + len(r["memories"]) + len(r["sessions"])
                print(f"{s:<10} {n:>3} item(s) detected")
        return 0

    source = sub if sub != "import" else (pos[0] if pos else "")
    if not source:
        print("usage: omni import <source|all> [--apply]")
        return 2
    try:
        report = import_from_harness(source, agent, cwd=cwd, dry_run=dry_run, home=home)
    except ValueError as e:
        print(str(e))
        return 2
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        mode = "DRY RUN" if dry_run else "APPLIED"
        print(
            f"[{mode}] source={report['source']} configs={len(report['configs'])} rules={len(report['rules'])} "
            f"skills={len(report['skills'])} agents={len(report['agents'])} memories={len(report['memories'])} "
            f"sessions={len(report['sessions'])}"
        )
    return 0
