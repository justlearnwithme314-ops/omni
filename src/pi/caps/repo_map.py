"""`repo-map`: Aider-style AST/regex structural symbol map ranked by cross-references & focus files."""
from __future__ import annotations

import ast
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..tools.base import ToolDef, text_result
from . import Capability

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist", "build", ".omni", ".pi"}
_TS_JS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|interface|type|enum)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_GO_RE = re.compile(r"^\s*(?:func\s+(?:\([^)]+\)\s*)?|type\s+)([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_RUST_RE = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)


def _extract_python_symbols(text: str) -> List[str]:
    symbols: List[str] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return symbols
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))][:8]
            suffix = f" ({', '.join(methods)})" if methods else ""
            symbols.append(f"class {node.name}{suffix}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args[:5]]
            symbols.append(f"def {node.name}({', '.join(args)})")
    return symbols


def _extract_symbols(path: Path) -> List[str]:
    try:
        if path.stat().st_size > 256_000:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    suf = path.suffix.lower()
    if suf == ".py":
        return _extract_python_symbols(text)
    if suf in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        return _TS_JS_RE.findall(text)[:20]
    if suf == ".go":
        return _GO_RE.findall(text)[:20]
    if suf == ".rs":
        return _RUST_RE.findall(text)[:20]
    return []


def build_repo_map(
    cwd: str,
    max_tokens: int = 1500,
    focus_files: Optional[Iterable[str]] = None,
    query: str = "",
) -> str:
    """Build a compact token-budgeted symbol map of the repository under `cwd`."""
    root = Path(cwd).resolve()
    focus = {os.path.normcase(str(f)).replace("\\", "/") for f in (focus_files or ())}
    q_low = (query or "").strip().lower()
    records: List[Tuple[int, str, List[str]]] = []
    symbol_freq: Counter = Counter()

    all_entries: List[Tuple[str, List[str], str]] = []
    for dp, dn, fn in os.walk(root):
        dn[:] = sorted(d for d in dn if d not in _SKIP_DIRS and not d.startswith("."))
        for fname in sorted(fn):
            fp = Path(dp) / fname
            if fp.suffix.lower() not in (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs"):
                continue
            syms = _extract_symbols(fp)
            if not syms:
                continue
            rel = fp.relative_to(root).as_posix()
            all_entries.append((rel, syms, fname.lower()))
            for s in syms:
                tok = s.split("(")[0].split()[-1]
                symbol_freq[tok] += 1

    for rel, syms, _low in all_entries:
        score = len(syms)
        rel_norm = os.path.normcase(rel).replace("\\", "/")
        if rel_norm in focus or any(rel_norm.endswith(f) for f in focus):
            score += 100
        if q_low and (q_low in rel.lower() or any(q_low in s.lower() for s in syms)):
            score += 50
        records.append((score, rel, syms))

    records.sort(key=lambda r: (-r[0], r[1]))
    char_budget = max(400, int(max_tokens) * 4)
    lines: List[str] = []
    used = 0
    for _score, rel, syms in records:
        block = f"{rel}:\n" + "\n".join(f"  {s}" for s in syms[:18])
        if used + len(block) + 1 > char_budget and lines:
            break
        lines.append(block)
        used += len(block) + 1
    if not lines:
        return "(no mapped source symbols found)"
    return "\n".join(lines)


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        max_tok = int(p.get("max_tokens") or 1500)
        focus = p.get("focus_files") if isinstance(p.get("focus_files"), list) else None
        query = str(p.get("query") or "")
        out = build_repo_map(session.cwd, max_tokens=max_tok, focus_files=focus, query=query)
        return text_result(out, {"chars": len(out), "max_tokens": max_tok})

    return {
        "repo_map": ToolDef(
            name="repo_map",
            label="Repo Map",
            description="Generate a compact AST/regex structural symbol map of files, classes, and functions ranked by relevance.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional keyword/path filter to boost matching files"},
                    "max_tokens": {"type": "integer", "description": "Approximate token budget (default 1500)"},
                    "focus_files": {"type": "array", "items": {"type": "string"}, "description": "Files to prioritize at top"},
                },
            },
            execute=execute,
            prompt_snippet="Map repository files and symbols within a token budget",
        )
    }


def _cmd_map(session: Any, args: str) -> str:
    toks = args.split()
    max_tok = 1500
    query_parts: List[str] = []
    for t in toks:
        if t.isdigit():
            max_tok = int(t)
        else:
            query_parts.append(t)
    return build_repo_map(session.cwd, max_tokens=max_tok, query=" ".join(query_parts))


CAPABILITIES = [
    Capability(
        "repo-map",
        "Repository map",
        "Compact AST/regex structural symbol map ranked by relevance and token budget (Aider-style).",
        "Aider repo-map",
        tools=_tools,
        commands=lambda s: {"map": ("Show compact repository symbol map: /map [query] [tokens]", lambda a: _cmd_map(s, a))},
    )
]
