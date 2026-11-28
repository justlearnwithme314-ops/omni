"""`omp-tools`: Oh My Pi productivity tools (`think`, `security_scan`, `jfind`, `autoresearch`) and slash commands."""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, check_abort, resolve_to_cwd, text_result
from ..tools.search import walk_files
from ..tools.shell import run_shell
from . import Capability
from . import code_nav

MAX_SCAN_FILES = 3000
MAX_SCAN_BYTES = 512_000
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}

# Pre-compiled static security rules: (rule_id, severity, description, regex, file_exts_or_None)
_SECRET_PLACEHOLDERS = ("example", "placeholder", "changeme", "your_", "dummy", "test_key", "xxxx", "****", "<", "${")

_SECURITY_RULES: List[Tuple[str, str, str, re.Pattern[str], Optional[Tuple[str, ...]]]] = [
    (
        "private-key",
        "critical",
        "Embedded private key material",
        re.compile(r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY-----"),
        None,
    ),
    (
        "aws-access-key",
        "critical",
        "Hardcoded AWS access key ID",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        None,
    ),
    (
        "api-token-prefix",
        "critical",
        "Hardcoded API token/secret prefix",
        re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
        None,
    ),
    (
        "hardcoded-secret",
        "high",
        "Possible hardcoded password or secret assignment",
        re.compile(
            r"""(?i)\b(?:password|passwd|pwd|secret|api_key|apikey|access_token|auth_token|private_key|client_secret)\b\s*[:=]\s*["']([^"'\r\n]{8,})["']"""
        ),
        None,
    ),
    (
        "eval-exec",
        "high",
        "Dynamic code execution via eval/exec/Function",
        re.compile(r"(?<![.\w])(?:eval|exec)\s*\(|new\s+Function\s*\("),
        (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"),
    ),
    (
        "shell-injection",
        "high",
        "Shell invocation with shell=True or os.system/os.popen",
        re.compile(r"\bsubprocess\.\w+\s*\([^)]*shell\s*=\s*True|\bos\.(?:system|popen)\s*\(|\bchild_process\.exec\s*\("),
        (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"),
    ),
    (
        "sql-injection",
        "high",
        "Possible SQL injection via string interpolation/concatenation",
        re.compile(
            r"""(?is)\.(?:execute|executemany|raw)\s*\(\s*(?:f["'][^"']*(?:select|insert|update|delete)\b|["'][^"']*(?:select|insert|update|delete)\b[^"']*["']\s*(?:\+|%|\.format\s*\())"""
        ),
        (".py", ".js", ".ts"),
    ),
    (
        "unsafe-yaml",
        "high",
        "Unsafe YAML deserialization (use yaml.safe_load)",
        re.compile(r"\byaml\.unsafe_load\s*\(|\byaml\.load\s*\((?![^)]*Loader\s*=\s*(?:yaml\.)?(?:SafeLoader|CSafeLoader))"),
        (".py",),
    ),
    (
        "unsafe-pickle",
        "high",
        "Unsafe binary deserialization via pickle/marshal",
        re.compile(r"\b(?:pickle|cPickle|marshal)\.loads?\s*\("),
        (".py",),
    ),
    (
        "path-traversal",
        "medium",
        "Potential path traversal (`../`) or unvalidated archive extraction",
        re.compile(r"""(?:open|Path|send_file|os\.path\.join)\s*\([^)]*\.\.[/\\]|\.(?:extractall)\s*\("""),
        (".py", ".js", ".ts"),
    ),
    (
        "tls-verify-disabled",
        "medium",
        "TLS certificate verification disabled",
        re.compile(r"verify\s*=\s*False|_create_unverified_context|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]0['\"]"),
        None,
    ),
]


def _scan_security(root: str, target_rel: str = ".", min_severity: str = "all", limit: int = 80) -> Dict[str, Any]:
    base = resolve_to_cwd(target_rel or ".", root)
    if not os.path.exists(base):
        raise ToolError(f"Path not found: {target_rel}")
    is_file = os.path.isfile(base)
    files = [base] if is_file else [os.path.join(base, rel) for rel in walk_files(base)]
    cutoff = SEVERITY_ORDER.get(min_severity.lower(), 99)
    findings: List[Dict[str, Any]] = []
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    scanned = 0

    for full in files[:MAX_SCAN_FILES]:
        if not os.path.isfile(full):
            continue
        try:
            if os.path.getsize(full) > MAX_SCAN_BYTES:
                continue
            raw = Path(full).read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", "replace")
        scanned += 1
        ext = os.path.splitext(full)[1].lower()
        rel = os.path.relpath(full, root).replace("\\", "/")
        lines = text.splitlines()
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith(("# pragma: allowlist", "// allowlist")):
                continue
            for rule_id, sev, desc, rx, exts in _SECURITY_RULES:
                if exts is not None and ext not in exts:
                    continue
                if SEVERITY_ORDER[sev] > cutoff:
                    continue
                m = rx.search(line)
                if not m:
                    continue
                if rule_id == "hardcoded-secret":
                    val = (m.group(1) or "").lower()
                    if any(ph in val for ph in _SECRET_PLACEHOLDERS) or val.isupper():
                        continue
                counts[sev] += 1
                findings.append({
                    "rule": rule_id,
                    "severity": sev,
                    "description": desc,
                    "path": rel,
                    "line": lineno,
                    "snippet": stripped[:140],
                })
    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["path"], f["line"]))
    return {"findings": findings[:limit], "total": len(findings), "counts": counts, "files_scanned": scanned}


# ---------------------------------------------------------------------------------------- jfind cascade
def _split_ident(text: str) -> List[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [t.lower() for t in re.findall(r"[A-Za-z0-9]+", spaced) if t]


def _py_defs(path: str, text: str) -> List[Tuple[int, str, str]]:
    out: List[Tuple[int, str, str]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return code_nav.outline(path, text)

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                out.append((child.lineno, "class", f"{prefix}{child.name}"))
                walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if prefix else "function"
                out.append((child.lineno, kind, f"{prefix}{child.name}"))
            elif isinstance(child, ast.Assign) and not prefix:
                for tgt in child.targets:
                    if isinstance(tgt, ast.Name):
                        out.append((child.lineno, "var", tgt.id))

    walk(tree, "")
    return out


def _jfind_search(
    root: str,
    query: str,
    target_rel: str = ".",
    kind: str = "all",
    limit: int = 40,
    case_sensitive: bool = False,
) -> List[Dict[str, Any]]:
    base = resolve_to_cwd(target_rel or ".", root)
    if not os.path.exists(base):
        raise ToolError(f"Path not found: {target_rel}")
    q = query.strip()
    if not q:
        raise ToolError("query is required")
    q_low = q if case_sensitive else q.lower()
    q_tokens = _split_ident(q)
    files = [os.path.relpath(base, root).replace("\\", "/")] if os.path.isfile(base) else list(walk_files(base))
    base_prefix = "" if os.path.isfile(base) else os.path.relpath(base, root).replace("\\", "/")
    hits: Dict[Tuple[str, int], Dict[str, Any]] = {}

    def record(rel_p: str, line_no: int, tier: str, sym_kind: str, score: int, snippet: str) -> None:
        key = (rel_p, line_no)
        cur = hits.get(key)
        if cur is None or score > cur["score"]:
            hits[key] = {
                "path": rel_p,
                "line": line_no,
                "tier": tier,
                "kind": sym_kind,
                "score": score,
                "snippet": snippet.strip()[:160],
            }

    word_rx = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(q) + r"(?![A-Za-z0-9_])", 0 if case_sensitive else re.I)

    for rel in files[:code_nav.MAX_FILES]:
        rel_from_root = rel if os.path.isfile(base) else (rel if base_prefix in (".", "") else f"{base_prefix}/{rel}")
        full = os.path.join(root, rel_from_root)
        # Tier 3: file path match
        if kind in ("all", "file"):
            fname = os.path.basename(rel_from_root)
            fn_cmp = fname if case_sensitive else fname.lower()
            rp_cmp = rel_from_root if case_sensitive else rel_from_root.lower()
            if q_low == fn_cmp or q_low == rp_cmp:
                record(rel_from_root, 0, "file", "file", 65, rel_from_root)
            elif q_low in fn_cmp:
                record(rel_from_root, 0, "file", "file", 45, rel_from_root)
            elif q_low in rp_cmp or (q_tokens and all(t in rp_cmp for t in q_tokens)):
                record(rel_from_root, 0, "file", "file", 30, rel_from_root)
            if kind == "file":
                continue

        ext = os.path.splitext(full)[1].lower()
        text = code_nav.read(full)
        if text is None:
            continue
        lines = text.splitlines()

        # Tier 1: AST / declaration symbol cascade
        if kind in ("all", "definition") and ext in code_nav.CODE_EXT:
            defs = _py_defs(full, text) if ext == ".py" else code_nav.outline(full, text)
            for ln, skind, sig in defs:
                short = sig.split("(")[0].split(".")[-1]
                cmp_short = short if case_sensitive else short.lower()
                cmp_sig = sig if case_sensitive else sig.lower()
                score = 0
                if cmp_short == q_low or cmp_sig.split("(")[0] == q_low:
                    score = 100
                elif cmp_short.startswith(q_low):
                    score = 85
                elif q_low in cmp_short:
                    score = 72
                elif q_tokens and all(t in _split_ident(short) for t in q_tokens):
                    score = 65
                if score:
                    src = lines[ln - 1] if 0 < ln <= len(lines) else sig
                    record(rel_from_root, ln, "ast_def" if ext == ".py" else "decl_def", skind, score, src)

        if kind == "definition":
            continue

        # Tier 2 & 4: lexical references and text matches
        text_cmp = text if case_sensitive else text.lower()
        if q_low not in text_cmp and not (q_tokens and all(t in text_cmp for t in q_tokens)):
            continue
        for idx, line in enumerate(lines, 1):
            if word_rx.search(line):
                if kind in ("all", "reference"):
                    record(rel_from_root, idx, "lexical_ref", "ref", 50, line)
            else:
                line_cmp = line if case_sensitive else line.lower()
                if q_low in line_cmp and kind in ("all", "text"):
                    record(rel_from_root, idx, "text", "match", 25, line)
                elif q_tokens and len(q_tokens) > 1 and all(t in _split_ident(line) for t in q_tokens) and kind in ("all", "reference", "text"):
                    record(rel_from_root, idx, "token_cascade", "match", 20, line)

    ranked = sorted(hits.values(), key=lambda h: (-h["score"], h["path"], h["line"]))
    return ranked[:limit]


# ---------------------------------------------------------------------------------------- autoresearch
def _exp_dir(session: Any) -> Path:
    d = Path(session.agent_dir) / "experiments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower()
    if not s:
        raise ToolError("experiment name must contain letters or digits")
    return s


def _load_exp(session: Any, name: Optional[str]) -> Tuple[str, Path, Dict[str, Any]]:
    slug = _slug(name) if name else getattr(session, "_active_experiment", None)
    if not slug:
        raise ToolError("no active experiment; pass `name` or call `init_experiment` first")
    meta_path = _exp_dir(session) / f"{slug}.json"
    if not meta_path.is_file():
        raise ToolError(f"experiment '{slug}' not found; call `init_experiment` first")
    return slug, meta_path, json.loads(meta_path.read_text(encoding="utf-8"))


def _is_better(value: float, best: Optional[float], direction: str) -> bool:
    if best is None:
        return True
    return value < best if direction == "minimize" else value > best


def _extract_metric(output: str, metric_name: str, regex: Optional[str] = None, json_key: Optional[str] = None) -> Optional[float]:
    if json_key:
        for line in reversed(output.splitlines()):
            s = line.strip()
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                    cur: Any = obj
                    for part in json_key.split("."):
                        cur = cur[part]
                    return float(cur)
                except Exception:
                    pass
    if regex:
        m = re.search(regex, output, re.M)
        if m:
            raw = m.group(1) if m.lastindex else m.group(0)
            return float(raw)
    if metric_name:
        m = re.search(rf"{re.escape(metric_name)}\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", output, re.I)
        if m:
            return float(m.group(1))
    nums = re.findall(r"(?:^|\s)([-+]?\d+(?:\.\d+)?)\s*$", output.strip(), re.M)
    if nums:
        return float(nums[-1])
    return None


# ---------------------------------------------------------------------------------------- slash command helpers
def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _pins(session: Any) -> List[str]:
    pins: List[str] = list(getattr(session, "_pinned_entries", []) or [])
    for e in session.sessions.get_branch():
        if e.get("type") == "custom" and e.get("customType") == "omp-pins":
            pins = list((e.get("data") or {}).get("ids") or [])
    session._pinned_entries = pins
    return pins


def _save_pins(session: Any, pins: List[str]) -> None:
    uniq = list(dict.fromkeys(pins))
    session._pinned_entries = uniq
    session.sessions.append_custom("omp-pins", {"ids": uniq})


def _tangents(session: Any) -> List[Dict[str, Any]]:
    stack: List[Dict[str, Any]] = []
    for e in session.sessions.get_branch():
        if e.get("type") == "custom" and e.get("customType") == "omp-tangent":
            d = e.get("data") or {}
            if d.get("op") == "push":
                stack.append({"leafId": d.get("leafId"), "topic": d.get("topic", "")})
            elif d.get("op") == "pop" and stack:
                stack.pop()
    return stack


def _extra_dirs(session: Any) -> List[str]:
    dirs = list(getattr(session, "_extra_dirs", []) or [])
    for e in session.sessions.get_branch():
        if e.get("type") == "custom" and e.get("customType") == "omp-extra-dirs":
            dirs = list((e.get("data") or {}).get("dirs") or [])
    session._extra_dirs = dirs
    return dirs


def _goal_value(session: Any) -> str:
    val = getattr(session, "_omp_goal", None)
    if val is None:
        val = ""
        for e in session.sessions.get_branch():
            if e.get("type") == "custom" and e.get("customType") == "omp-goal":
                val = str((e.get("data") or {}).get("goal") or "")
    return val


def _vibe_value(session: Any) -> str:
    val = getattr(session, "_omp_vibe", None)
    if val is None:
        val = ""
        for e in session.sessions.get_branch():
            if e.get("type") == "custom" and e.get("customType") == "omp-vibe":
                val = str((e.get("data") or {}).get("vibe") or "")
    return val


def _git_cmd(cwd: str, *args: str) -> Tuple[int, str]:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return r.returncode, ((r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")).strip()
    except Exception as e:
        return 1, str(e)


def _live_prompt(session: Any) -> str:
    parts: List[str] = []
    goal = _goal_value(session).strip()
    if goal:
        parts.append(f"Session goal: {goal}")
    vibe = _vibe_value(session).strip()
    if vibe:
        parts.append(f"Response style / vibe: {vibe}")
    edirs = _extra_dirs(session)
    if edirs:
        parts.append("Additional workspace directories:\n" + "\n".join(f"- {d}" for d in edirs))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------------------- capability registration
def _tools(session: Any) -> Dict[str, ToolDef]:
    def think_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        thought = str(p.get("thought") or "").strip()
        if not thought:
            raise ToolError("thought is required")
        category = str(p.get("category") or "reasoning").strip()
        log = getattr(session, "_think_log", None)
        if log is None:
            log = session._think_log = []
        entry = {"index": len(log) + 1, "thought": thought, "category": category, "timestamp": time.time()}
        log.append(entry)
        return text_result(f"Thought #{entry['index']} noted ({category}).", entry)

    def security_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        res = _scan_security(
            getattr(ctx, "cwd", None) or session.cwd,
            str(p.get("path") or "."),
            str(p.get("severity") or "all"),
            max(1, min(int(p.get("limit") or 80), 300)),
        )
        findings = res["findings"]
        if not findings:
            return text_result(f"Security scan clean: scanned {res['files_scanned']} file(s), 0 findings.", res)
        rows = [f"[{f['severity'].upper()}] {f['path']}:{f['line']} ({f['rule']}) — {f['description']}\n  {f['snippet']}"
                for f in findings]
        c = res["counts"]
        head = (
            f"Security scan found {res['total']} issue(s) across {res['files_scanned']} file(s) "
            f"(critical={c['critical']}, high={c['high']}, medium={c['medium']}, low={c['low']}):"
        )
        return text_result(head + "\n" + "\n".join(rows), res)

    def jfind_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        hits = _jfind_search(
            getattr(ctx, "cwd", None) or session.cwd,
            str(p.get("query") or ""),
            str(p.get("path") or "."),
            str(p.get("kind") or "all"),
            max(1, min(int(p.get("limit") or 40), 200)),
            bool(p.get("case_sensitive", False)),
        )
        if not hits:
            return text_result(f"No symbols or matches found for '{p.get('query')}'.", {"count": 0, "results": []})
        rows = [
            f"{h['path']}" + (f":{h['line']}" if h["line"] else "") + f"  [{h['tier']}/{h['kind']} score={h['score']}]  {h['snippet']}"
            for h in hits
        ]
        return text_result(f"{len(hits)} match(es) for '{p.get('query')}':\n" + "\n".join(rows),
                           {"count": len(hits), "results": hits})

    def init_exp_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        name = str(p.get("name") or "").strip()
        if not name:
            raise ToolError("name is required")
        slug = _slug(name)
        direction = str(p.get("direction") or "maximize").lower()
        if direction not in ("maximize", "minimize"):
            raise ToolError("direction must be 'maximize' or 'minimize'")
        metric_name = str(p.get("metric_name") or "score").strip()
        baseline = float(p["baseline"]) if p.get("baseline") is not None else None
        d = _exp_dir(session)
        meta = {
            "name": name,
            "slug": slug,
            "hypothesis": str(p.get("hypothesis") or "").strip(),
            "metric_name": metric_name,
            "direction": direction,
            "baseline": baseline,
            "best_value": baseline,
            "best_run": 0 if baseline is not None else None,
            "run_count": 0,
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        (d / f"{slug}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        if p.get("notes"):
            (d / f"{slug}_notes.md").write_text(f"# Experiment: {name}\n\n{p['notes']}\n", encoding="utf-8")
        session._active_experiment = slug
        return text_result(
            f"Initialized experiment '{slug}' (metric={metric_name}, direction={direction}"
            + (f", baseline={baseline}" if baseline is not None else "") + ").",
            meta,
        )

    def log_exp_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        if p.get("metric_value") is None:
            raise ToolError("metric_value is required")
        val = float(p["metric_value"])
        slug, meta_path, meta = _load_exp(session, p.get("name"))
        status = str(p.get("status") or "keep").lower()
        if status not in ("keep", "discard", "crash", "baseline"):
            raise ToolError("status must be keep, discard, crash, or baseline")
        run_id = int(meta.get("run_count", 0)) + 1
        meta["run_count"] = run_id
        if status == "baseline" and meta.get("baseline") is None:
            meta["baseline"] = val
        is_best = status != "crash" and _is_better(val, meta.get("best_value"), meta["direction"])
        if is_best:
            meta["best_value"] = val
            meta["best_run"] = run_id
        delta_base = (val - meta["baseline"]) if meta.get("baseline") is not None else None
        entry = {
            "run": run_id,
            "metric_name": meta["metric_name"],
            "metric_value": val,
            "status": status,
            "is_best": is_best,
            "delta_baseline": delta_base,
            "params": p.get("params") or {},
            "description": str(p.get("description") or "").strip(),
            "timestamp": time.time(),
        }
        log_path = _exp_dir(session) / f"{slug}.jsonl"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        meta["updated_at"] = time.time()
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        msg = f"Logged run #{run_id} for '{slug}': {meta['metric_name']}={val} ({status}" + (", NEW BEST" if is_best else "") + ")."
        return text_result(msg, entry)

    def run_exp_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        command = str(p.get("command") or "").strip()
        if not command:
            raise ToolError("command is required")
        slug, _meta_path, meta = _load_exp(session, p.get("name"))
        timeout = max(1.0, min(float(p.get("timeout") or 120), 600.0))
        res = run_shell(command, getattr(ctx, "cwd", None) or session.cwd, timeout=timeout, signal=signal)
        if res["cancelled"]:
            raise ToolError("Experiment run aborted")
        if res["timedOut"]:
            return text_result(f"Experiment timed out after {timeout:.0f}s.\n{res['output'][-2000:]}", {"timedOut": True}, True)
        metric_val = _extract_metric(
            res["output"],
            meta["metric_name"],
            regex=p.get("metric_regex"),
            json_key=p.get("metric_json_key"),
        )
        logged = None
        if p.get("auto_log", True):
            if res["exitCode"] not in (0, None):
                logged = log_exp_exec(_id, {
                    "name": slug,
                    "metric_value": metric_val if metric_val is not None else 0.0,
                    "status": "crash",
                    "params": p.get("params") or {},
                    "description": p.get("description") or f"exit={res['exitCode']}: {command[:80]}",
                }, signal=signal, ctx=ctx)["details"]
            elif metric_val is not None:
                logged = log_exp_exec(_id, {
                    "name": slug,
                    "metric_value": metric_val,
                    "status": "keep",
                    "params": p.get("params") or {},
                    "description": p.get("description") or command[:80],
                }, signal=signal, ctx=ctx)["details"]
        summary = f"Command exited {res['exitCode']}; {meta['metric_name']}={metric_val}"
        if logged:
            summary += f" (logged run #{logged['run']}, best={logged['is_best']})"
        tail = (res["output"] or "").strip()[-4000:]
        return text_result(f"{summary}\n\n{tail}".strip(), {"exitCode": res["exitCode"], "metric": metric_val, "logged": logged},
                           res["exitCode"] not in (0, None))

    def update_notes_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        notes = str(p.get("notes") or "").strip()
        if not notes:
            raise ToolError("notes is required")
        slug, meta_path, meta = _load_exp(session, p.get("name"))
        notes_path = _exp_dir(session) / f"{slug}_notes.md"
        section = str(p.get("section") or "").strip()
        block = f"## {section}\n{notes}\n" if section else f"{notes}\n"
        if p.get("replace") or not notes_path.is_file():
            notes_path.write_text(f"# Experiment: {meta['name']}\n\n{block}", encoding="utf-8")
        else:
            with open(notes_path, "a", encoding="utf-8") as f:
                f.write("\n" + block)
        meta["updated_at"] = time.time()
        meta["notes_path"] = str(notes_path)
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return text_result(f"Updated notes for '{slug}' at {notes_path}.", {"path": str(notes_path), "slug": slug})

    return {
        "think": ToolDef(
            name="think",
            label="Think",
            description="External scratchpad for structured intermediate reasoning without polluting user-facing prose.",
            parameters={"type": "object", "properties": {
                "thought": {"type": "string"},
                "category": {"type": "string"},
            }, "required": ["thought"]},
            execute=think_exec,
            read_only=True,
        ),
        "security_scan": ToolDef(
            name="security_scan",
            label="Security Scan",
            description="Static security scanner for hardcoded secrets, eval/exec, shell=True, SQLi, unsafe YAML/pickle, and path traversal.",
            parameters={"type": "object", "properties": {
                "path": {"type": "string"},
                "severity": {"type": "string", "enum": ["all", "critical", "high", "medium", "low"]},
                "limit": {"type": "integer"},
            }},
            execute=security_exec,
            read_only=True,
        ),
        "jfind": ToolDef(
            name="jfind",
            label="JFind",
            description="Cascade search combining Python AST definitions, declaration regexes, lexical references, and file paths.",
            parameters={"type": "object", "properties": {
                "query": {"type": "string"},
                "path": {"type": "string"},
                "kind": {"type": "string", "enum": ["all", "definition", "reference", "file", "text"]},
                "limit": {"type": "integer"},
                "case_sensitive": {"type": "boolean"},
            }, "required": ["query"]},
            execute=jfind_exec,
            read_only=True,
        ),
        "init_experiment": ToolDef(
            name="init_experiment",
            label="Init Experiment",
            description="Initialize an autoresearch experiment and metric baseline.",
            parameters={"type": "object", "properties": {
                "name": {"type": "string"},
                "hypothesis": {"type": "string"},
                "metric_name": {"type": "string"},
                "direction": {"type": "string", "enum": ["maximize", "minimize"]},
                "baseline": {"type": "number"},
                "notes": {"type": "string"},
            }, "required": ["name"]},
            execute=init_exp_exec,
        ),
        "log_experiment": ToolDef(
            name="log_experiment",
            label="Log Experiment",
            description="Record an autoresearch experiment metric and status.",
            parameters={"type": "object", "properties": {
                "name": {"type": "string"},
                "metric_value": {"type": "number"},
                "status": {"type": "string", "enum": ["keep", "discard", "crash", "baseline"]},
                "params": {"type": "object"},
                "description": {"type": "string"},
            }, "required": ["metric_value"]},
            execute=log_exp_exec,
        ),
        "run_experiment": ToolDef(
            name="run_experiment",
            label="Run Experiment",
            description="Run an autoresearch evaluation command, parse its metric, and log the result.",
            parameters={"type": "object", "properties": {
                "command": {"type": "string"},
                "name": {"type": "string"},
                "metric_regex": {"type": "string"},
                "metric_json_key": {"type": "string"},
                "timeout": {"type": "number"},
                "auto_log": {"type": "boolean"},
                "params": {"type": "object"},
                "description": {"type": "string"},
            }, "required": ["command"]},
            execute=run_exp_exec,
        ),
        "update_notes": ToolDef(
            name="update_notes",
            label="Update Experiment Notes",
            description="Append or update markdown notes for an autoresearch experiment.",
            parameters={"type": "object", "properties": {
                "notes": {"type": "string"},
                "name": {"type": "string"},
                "section": {"type": "string"},
                "replace": {"type": "boolean"},
            }, "required": ["notes"]},
            execute=update_notes_exec,
        ),
    }


def _commands(session: Any) -> Dict[str, Any]:
    def cmd_todo(args: str) -> str:
        from . import todo as todo_mod
        sub = args.strip()
        if sub == "clear":
            session.sessions.append_custom("todo", {"todos": []})
            session._notify({"type": "todo_changed", "todos": []})
            return "Cleared todo list."
        if sub.lower().startswith("add "):
            content = sub[4:].strip()
            if not content:
                return "Usage: /todo add <item>"
            cur = todo_mod.current(session)
            tid = str(len(cur) + 1)
            cur.append({"id": tid, "content": content, "status": "pending"})
            session.sessions.append_custom("todo", {"todos": cur})
            session._notify({"type": "todo_changed", "todos": cur})
            return todo_mod.render(cur)
        return todo_mod.render(todo_mod.current(session))

    def _reset_session(msg: str) -> str:
        session.dequeue_all()
        if session.new_session():
            if session.ui is not None and hasattr(session.ui, "reset_transcript"):
                try:
                    session.ui.reset_transcript()
                except Exception:
                    pass
            return msg
        return "Session reset cancelled."

    def cmd_shake(args: str) -> str:
        mode = (args.strip().lower() or "elide")
        if mode not in ("elide", "images", "thinking", "all"):
            return "Usage: /shake [elide|images|thinking|all]"
        branch = session.sessions.get_branch()
        pinned = set(_pins(session))
        edits = {e["targetId"]: e for e in branch if e.get("type") == "context_edit"}
        # Keep the last 2 user/assistant entries untouched
        msg_entries = [e for e in branch if e.get("type") == "message"]
        protected = {e["id"] for e in msg_entries[-2:]} | pinned
        trimmed, saved_chars = 0, 0

        for e in branch:
            if e["id"] in protected or e["id"] in edits or e.get("type") != "message":
                continue
            m = e["message"]
            role = m.get("role")
            if mode in ("elide", "all") and role == "toolResult":
                txt = _text_of(m.get("content"))
                if len(txt) > 300:
                    repl = f"[elided {m.get('toolName', 'tool')} result: {len(txt)} chars]"
                    session.sessions._append({"type": "context_edit", "targetId": e["id"],
                                              "replacement": {"content": [{"type": "text", "text": repl}]}})
                    trimmed += 1
                    saved_chars += len(txt) - len(repl)
                    continue
            c = m.get("content")
            if isinstance(c, list):
                changed = False
                new_c = []
                for b in c:
                    if mode in ("images", "all") and isinstance(b, dict) and b.get("type") == "image":
                        new_c.append({"type": "text", "text": "[image stripped by /shake]"})
                        saved_chars += len(b.get("data") or "")
                        changed = True
                    elif mode in ("thinking", "all") and isinstance(b, dict) and b.get("type") == "thinking":
                        saved_chars += len(b.get("thinking") or "")
                        changed = True
                    else:
                        new_c.append(b)
                if changed:
                    session.sessions._append({"type": "context_edit", "targetId": e["id"],
                                              "replacement": {"content": new_c or [{"type": "text", "text": "(trimmed)"}]}})
                    trimmed += 1
        return f"Shook ({mode}): trimmed {trimmed} entry(ies), freed ~{saved_chars // 4:,} tokens."

    def cmd_pin(args: str) -> str:
        pins = _pins(session)
        arg = args.strip()
        if not arg or arg == "list":
            if not pins:
                return "No pinned entries. Use /pin <entry_id|last>."
            return "Pinned entries:\n" + "\n".join(f"- {pid}" for pid in pins)
        target = arg
        if arg == "last":
            msgs = [e for e in session.sessions.get_branch() if e.get("type") == "message"]
            if not msgs:
                return "No messages to pin."
            target = msgs[-1]["id"]
        elif session.sessions.get_entry(target) is None:
            return f"Entry '{target}' not found."
        if target not in pins:
            pins.append(target)
            _save_pins(session, pins)
        return f"Pinned entry {target} ({len(pins)} total)."

    def cmd_unpin(args: str) -> str:
        pins = _pins(session)
        arg = args.strip()
        if arg == "all":
            _save_pins(session, [])
            return "Unpinned all entries."
        if arg == "last":
            if not pins:
                return "No pinned entries."
            removed = pins.pop()
            _save_pins(session, pins)
            return f"Unpinned {removed}."
        if not arg:
            return "Usage: /unpin <entry_id|last|all>"
        if arg not in pins:
            return f"Entry '{arg}' is not pinned."
        pins.remove(arg)
        _save_pins(session, pins)
        return f"Unpinned {arg}."

    def cmd_tan(args: str) -> str:
        arg = args.strip()
        stack = _tangents(session)
        if arg in ("back", "pop", "return"):
            if not stack:
                return "No active tangent to return from."
            top = stack[-1]
            session.sessions.append_custom("omp-tangent", {"op": "pop"})
            if top.get("leafId"):
                session.navigate_tree(top["leafId"])
            return f"Returned from tangent" + (f" ({top['topic']})" if top.get("topic") else "") + f" to {top.get('leafId')}."
        if arg == "list":
            if not stack:
                return "No active tangents."
            return "\n".join(f"- {t.get('leafId')}  {t.get('topic') or '(tangent)'}" for t in stack)
        leaf = session.sessions.leaf_id
        session.sessions.append_custom("omp-tangent", {"op": "push", "leafId": leaf, "topic": arg})
        return f"Entered tangent branch at {leaf}" + (f": {arg}" if arg else "") + ". Use `/tan back` to return."

    def cmd_wt(args: str) -> str:
        parts = args.strip().split()
        sub = parts[0].lower() if parts else "list"
        if sub in ("list", "status"):
            code, out = _git_cmd(session.cwd, "worktree", "list")
            return out if code == 0 else f"git worktree failed: {out}"
        if sub in ("create", "add") and len(parts) >= 2:
            branch = parts[1]
            target = parts[2] if len(parts) >= 3 else os.path.join(os.path.dirname(session.cwd), f"wt-{branch}")
            code, out = _git_cmd(session.cwd, "worktree", "add", "-b", branch, target)
            if code != 0:
                code, out = _git_cmd(session.cwd, "worktree", "add", target, branch)
            return out or (f"Created worktree for '{branch}' at {target}" if code == 0 else f"git worktree add failed: {code}")
        if sub in ("remove", "rm") and len(parts) >= 2:
            code, out = _git_cmd(session.cwd, "worktree", "remove", parts[1])
            return out or (f"Removed worktree {parts[1]}" if code == 0 else f"git worktree remove failed: {code}")
        return "Usage: /wt [list|status|create <branch> [path]|remove <path>]"

    def cmd_add_dir(args: str) -> str:
        raw = args.strip()
        if not raw:
            return "Usage: /add-dir <path>"
        abs_p = resolve_to_cwd(raw, session.cwd)
        if not os.path.isdir(abs_p):
            return f"Directory does not exist: {abs_p}"
        dirs = _extra_dirs(session)
        if abs_p not in dirs:
            dirs.append(abs_p)
            session._extra_dirs = dirs
            session.sessions.append_custom("omp-extra-dirs", {"dirs": dirs})
        return f"Added directory: {abs_p} ({len(dirs)} extra dir(s))"

    def cmd_remove_dir(args: str) -> str:
        raw = args.strip()
        if not raw:
            return "Usage: /remove-dir <path>"
        abs_p = resolve_to_cwd(raw, session.cwd)
        dirs = _extra_dirs(session)
        match = next((d for d in dirs if d in (raw, abs_p)), None)
        if match is None:
            return f"Directory not in extra dirs: {raw}"
        dirs.remove(match)
        session._extra_dirs = dirs
        session.sessions.append_custom("omp-extra-dirs", {"dirs": dirs})
        return f"Removed directory: {match}"

    def cmd_dirs(_args: str) -> str:
        dirs = _extra_dirs(session)
        lines = [f"cwd: {session.cwd}"]
        lines += [f"extra: {d}" for d in dirs] or ["extra: (none)"]
        return "\n".join(lines)

    def cmd_branch(args: str) -> str:
        arg = args.strip()
        if not arg or arg == "list":
            rows = session.sessions.tree_rows()
            if not rows:
                return "Session tree is empty."
            out = []
            for r in rows[-20:]:
                e = r["entry"]
                mark = "*" if e["id"] == session.sessions.leaf_id else ("|" if r["onPath"] else " ")
                lab = f" [{r['label']}]" if r.get("label") else ""
                out.append(f"{mark} {e['id']} ({e['type']}){lab}")
            return "\n".join(out)
        if arg.startswith("rewind "):
            tid = arg.split(" ", 1)[1].strip()
            if session.sessions.get_entry(tid) is None:
                return f"Entry '{tid}' not found."
            session.navigate_tree(tid)
            return f"Rewound branch leaf to {session.sessions.leaf_id}."
        if session.sessions.get_entry(arg) is not None:
            session.navigate_tree(arg)
            return f"Switched branch leaf to {session.sessions.leaf_id}."
        if session.sessions.leaf_id:
            session.sessions.append_label(session.sessions.leaf_id, arg)
            return f"Labeled current leaf {session.sessions.leaf_id} as '{arg}'."
        return "No active entry to label."

    def cmd_agents(_args: str) -> str:
        from . import task as task_mod
        agents = task_mod.discover_agents(session)
        if not agents:
            return "No named agents found."
        return "\n".join(
            f"- {name}: {a['description'] or '(no description)'}" + (f" [model={a['model']}]" if a.get("model") else "")
            for name, a in sorted(agents.items())
        )

    def cmd_git(args: str) -> str:
        sub = args.strip() or "status"
        if sub == "status":
            code, out = _git_cmd(session.cwd, "status", "-sb")
            return out if code == 0 else f"Not a git repository ({out})"
        if sub == "branch":
            _c, out = _git_cmd(session.cwd, "branch", "-vv")
            return out or "(no branches)"
        if sub == "log":
            _c, out = _git_cmd(session.cwd, "log", "-10", "--oneline")
            return out or "(no commits)"
        if sub == "diff":
            _c, out = _git_cmd(session.cwd, "diff", "--stat")
            return out or "(working tree clean)"
        return "Usage: /git [status|branch|log|diff]"

    def cmd_skills(args: str) -> str:
        q = args.strip().lower()
        items = [sk for sk in session.skills if not q or q in sk.name.lower() or q in sk.description.lower()]
        if not items:
            return f"No skills match '{args.strip()}'." if q else "No skills loaded."
        return "\n".join(f"- {sk.name}: {sk.description} ({sk.file_path})" for sk in items)

    def cmd_stats(_args: str) -> str:
        t = session.totals()
        u = session.context_usage()
        turns = sum(1 for e in session.sessions.get_branch()
                    if e.get("type") == "message" and (e["message"] or {}).get("role") == "assistant")
        pct = f" ({u['percent']:.1f}%)" if u.get("percent") is not None else ""
        return (
            f"turns={turns} · messages={t['messages']} · toolCalls={t['toolCalls']}\n"
            f"tokens: in={t['input']:,} out={t['output']:,} cacheRead={t['cacheRead']:,} cacheWrite={t['cacheWrite']:,}\n"
            f"cost=${t['cost']:.4f} · context={u['tokens']:,}/{u['contextWindow']:,}{pct}"
        )

    def cmd_goal(args: str) -> str:
        arg = args.strip()
        if not arg:
            cur = _goal_value(session)
            return f"Goal: {cur}" if cur else "No goal set. Use `/goal <text>`."
        if arg.lower() in ("clear", "off", "none"):
            session._omp_goal = ""
            session.sessions.append_custom("omp-goal", {"goal": ""})
            return "Cleared session goal."
        session._omp_goal = arg
        session.sessions.append_custom("omp-goal", {"goal": arg})
        return f"Goal set: {arg}"

    def cmd_vibe(args: str) -> str:
        arg = args.strip()
        if not arg:
            cur = _vibe_value(session)
            return f"Vibe: {cur}" if cur else "No vibe set. Use `/vibe <style>`."
        if arg.lower() in ("clear", "off", "none"):
            session._omp_vibe = ""
            session.sessions.append_custom("omp-vibe", {"vibe": ""})
            return "Cleared vibe."
        session._omp_vibe = arg
        session.sessions.append_custom("omp-vibe", {"vibe": arg})
        return f"Vibe set: {arg}"

    def cmd_queue(args: str) -> str:
        arg = args.strip()
        if arg == "clear":
            items = session.dequeue_all()
            return f"Cleared {len(items)} queued message(s)."
        if arg.startswith("steer "):
            msg = arg[6:].strip()
            session.steer(msg)
            return f"Queued steer message ({len(session.steer_queue)} steering)."
        if arg.startswith("follow "):
            msg = arg[7:].strip()
            session.follow_up(msg)
            return f"Queued follow-up message ({len(session.follow_queue)} follow-up)."
        lines = [f"steering ({len(session.steer_queue)}): " + (", ".join(_text_of(m["content"])[:50] for m in session.steer_queue) or "none"),
                 f"followUp ({len(session.follow_queue)}): " + (", ".join(_text_of(m["content"])[:50] for m in session.follow_queue) or "none")]
        return "\n".join(lines)

    def cmd_memory(_args: str) -> str:
        parts = []
        if session.caps.is_enabled("memory"):
            from . import memory as mem_mod
            d = mem_mod.memory_dir(session)
            for label, spec in mem_mod.blocks(session).items():
                entries = mem_mod.read_entries(d, label, spec["file"])
                parts.append(f"core:{label} -> {len(entries)} entries ({mem_mod.used(entries)}/{spec['limit']} chars)")
        if session.caps.is_enabled("memory-archive"):
            from . import archive as arch_mod
            parts.append(f"archive -> {arch_mod.count(session)} passages")
        if session.caps.is_enabled("mnemopi"):
            from . import mnemopi as mp_mod
            st = mp_mod.stats(session)
            parts.append(f"mnemopi -> {st['memories']} memories, {st['triples']} triples")
        return "\n".join(parts) if parts else "No memory capabilities enabled (turn on memory, memory-archive, or mnemopi)."

    def cmd_seance(args: str) -> str:
        from ..session import SessionManager
        from . import search as search_mod
        q = args.strip()
        cur = str(session.sessions.file or "")
        if q:
            hits = search_mod.search_sessions(session.agent_dir, q, limit=5, skip=cur)
            return search_mod.format_hits(hits, q)
        recent = [s for s in SessionManager.list_all_sessions(session.agent_dir) if s["path"] != cur][:5]
        if not recent:
            return "No earlier sessions found for recall."
        lines = ["Recent sessions (read-only recall; use `/seance <query>` to search):"]
        for info in recent:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(info["mtime"]))
            label = info.get("name") or info.get("firstMessage") or "(empty)"
            lines.append(f"- [{info['id'][:8]}] {when} ({info['messageCount']} msgs): {label[:90]}")
        return "\n".join(lines)

    return {
        "todo": ("View, add, or clear todo items", cmd_todo),
        "clear": ("Clear conversation messages and start fresh", lambda _a: _reset_session("Session cleared.")),
        "fresh": ("Start a fresh session", lambda _a: _reset_session("Started fresh session.")),
        "shake": ("Trim context: /shake [elide|images|thinking|all]", cmd_shake),
        "pin": ("Pin an entry in context: /pin [entry_id|last|list]", cmd_pin),
        "unpin": ("Unpin an entry: /unpin [entry_id|last|all]", cmd_unpin),
        "tan": ("Fork/return from a tangent branch: /tan [topic|back|list]", cmd_tan),
        "wt": ("Manage git worktrees: /wt [list|create|remove]", cmd_wt),
        "add-dir": ("Add an extra workspace directory", cmd_add_dir),
        "remove-dir": ("Remove an extra workspace directory", cmd_remove_dir),
        "dirs": ("List current and extra workspace directories", cmd_dirs),
        "branch": ("Inspect, label, or rewind session branch", cmd_branch),
        "agents": ("List discovered named subagents", cmd_agents),
        "git": ("Quick git status/branch/log/diff", cmd_git),
        "skills": ("List or search active skills", cmd_skills),
        "stats": ("Show session token, cost, and turn summary", cmd_stats),
        "goal": ("Set or inspect the current session goal", cmd_goal),
        "vibe": ("Set or inspect the response tone/vibe", cmd_vibe),
        "queue": ("Inspect or manage steering/follow-up queues", cmd_queue),
        "memory": ("Summarize active memory stores", cmd_memory),
        "seance": ("Read-only recall across earlier sessions", cmd_seance),
    }


CAPABILITIES = [
    Capability(
        id="omp-tools",
        title="OMP productivity tools & commands",
        description="think, security_scan, jfind, autoresearch experiment tools, and 21 OMP workflow slash commands.",
        inspired_by="Oh My Pi tools & slash commands",
        tools=_tools,
        live_prompt=_live_prompt,
        commands=_commands,
    )
]
