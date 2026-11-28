"""`web-search` and `session-search`.

`web_search`      (Oh My Pi `web_search`, Hermes `web_search`) returns titles, URLs and snippets; read a result with
                  `fetch`. Backends, first one configured wins (or set OMNI_SEARCH_BACKEND):
                    tavily  TAVILY_API_KEY      brave  BRAVE_API_KEY      exa  EXA_API_KEY
                    duckduckgo                  no key; HTML scraping, best effort
`session_search`  (Hermes `session_search`) finds earlier conversations across all projects using an incremental
                  SQLite FTS5 index (`<agent-dir>/sessions_fts.sqlite` with BM25 ranking and tool-call metadata),
                  automatically falling back to linear JSONL scan if SQLite lacks FTS5. Also available as `/search <words>`.
"""
from __future__ import annotations

import contextlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, check_abort, text_result
from . import Capability

ENDPOINTS = {"tavily": "https://api.tavily.com/search", "brave": "https://api.search.brave.com/res/v1/web/search",
             "exa": "https://api.exa.ai/search", "duckduckgo": "https://html.duckduckgo.com/html/"}
KEYS = {"tavily": "TAVILY_API_KEY", "brave": "BRAVE_API_KEY", "exa": "EXA_API_KEY"}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def _http(url: str, body: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None, timeout: float = 25.0) -> str:
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=timeout) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise ToolError(f"search backend returned HTTP {e.code}: {e.read(300).decode('utf-8', 'replace')}") from None
    except (urllib.error.URLError, OSError) as e:
        raise ToolError(f"search backend unreachable: {getattr(e, 'reason', e)}") from None


def _tavily(q: str, n: int) -> List[Dict[str, str]]:
    d = json.loads(_http(ENDPOINTS["tavily"], {"api_key": os.environ["TAVILY_API_KEY"], "query": q, "max_results": n}))
    return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")} for r in d.get("results") or []]


def _brave(q: str, n: int) -> List[Dict[str, str]]:
    url = ENDPOINTS["brave"] + "?" + urllib.parse.urlencode({"q": q, "count": n})
    d = json.loads(_http(url, headers={"X-Subscription-Token": os.environ["BRAVE_API_KEY"]}))
    return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": re.sub(r"<[^>]+>", "", r.get("description", ""))}
            for r in (d.get("web") or {}).get("results") or []]


def _exa(q: str, n: int) -> List[Dict[str, str]]:
    d = json.loads(_http(ENDPOINTS["exa"], {"query": q, "numResults": n, "contents": {"highlights": True}},
                         headers={"x-api-key": os.environ["EXA_API_KEY"]}))
    return [{"title": r.get("title") or "", "url": r.get("url", ""),
             "snippet": " ".join(r.get("highlights") or []) or (r.get("text") or "")[:300]} for r in d.get("results") or []]


def parse_duckduckgo(page: str, n: int) -> List[Dict[str, str]]:
    out = []
    clean = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s)).strip()  # noqa: E731
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', page, re.S)
    for i, m in enumerate(re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)):
        url = html.unescape(m.group(1))
        if "uddg=" in url:  # DuckDuckGo wraps results in a redirect
            url = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("uddg", [url])[0])
        if url.startswith("//"):
            url = "https:" + url
        out.append({"title": clean(m.group(2)), "url": url, "snippet": clean(snippets[i]) if i < len(snippets) else ""})
        if len(out) >= n:
            break
    return out


def _duckduckgo(q: str, n: int) -> List[Dict[str, str]]:
    return parse_duckduckgo(_http(ENDPOINTS["duckduckgo"] + "?" + urllib.parse.urlencode({"q": q})), n)


BACKENDS: Dict[str, Callable[[str, int], List[Dict[str, str]]]] = {"tavily": _tavily, "brave": _brave, "exa": _exa,
                                                                  "duckduckgo": _duckduckgo}


def register_web_search_provider(name: str, fn: Callable[[str, int], List[Dict[str, str]]]) -> None:
    """Register or replace a web search backend in `BACKENDS`."""
    BACKENDS[str(name).strip().lower()] = fn


def unregister_web_search_provider(name: str) -> None:
    BACKENDS.pop(str(name).strip().lower(), None)


def pick_backend() -> str:
    forced = (os.environ.get("OMNI_SEARCH_BACKEND") or "").lower()
    if forced in BACKENDS:
        return forced
    return next((name for name, key in KEYS.items() if os.environ.get(key)), "duckduckgo")


def _web_tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        query = str(p.get("query") or "").strip()
        if not query:
            raise ToolError("query is required")
        n = max(1, min(int(p.get("max_results") or 6), 15))
        backend = pick_backend()
        if backend in KEYS and not os.environ.get(KEYS[backend]):
            raise ToolError(f"{backend} needs {KEYS[backend]} to be set")
        results = [r for r in BACKENDS[backend](query, n) if r.get("url")][:n]
        if not results:
            return text_result(f"No results for: {query}", {"backend": backend, "results": 0})
        rows = [f"{i}. {r['title'] or r['url']}\n   {r['url']}" + (f"\n   {r['snippet'][:300]}" if r.get("snippet") else "")
                for i, r in enumerate(results, 1)]
        return text_result("\n".join(rows), {"backend": backend, "results": len(results)})

    return {"web_search": ToolDef(
        name="web_search", label="Web search",
        description="Search the web. Returns titles, URLs and short snippets; open a result with `fetch` when you "
                    "need its content. Use for current facts, documentation and error messages.",
        parameters={"type": "object", "properties": {"query": {"type": "string"}, "max_results": {"type": "integer"}},
                    "required": ["query"]},
        execute=execute, prompt_snippet="Search the web", read_only=True)}


# ------------------------------------------------------------------------------------- session search (FTS5 + fallback)
FTS_DB_NAME = "sessions_fts.sqlite"
_FTS_OPERATORS = frozenset({"AND", "OR", "NOT"})


def _text_of(message: Dict[str, Any]) -> str:
    c = message.get("content")
    if isinstance(c, str):
        return c
    return " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")


def _tool_meta_of(message: Dict[str, Any]) -> Tuple[str, str]:
    """Return `(tool_names, tool_args)` extracted from assistant toolCalls or toolResult."""
    role = message.get("role")
    if role == "toolResult":
        tname = str(message.get("toolName") or "").strip()
        return tname, ""
    c = message.get("content")
    if not isinstance(c, list):
        return "", ""
    names: List[str] = []
    args_parts: List[str] = []
    for b in c:
        if isinstance(b, dict) and b.get("type") == "toolCall":
            n = str(b.get("name") or "").strip()
            if n:
                names.append(n)
            raw_args = b.get("arguments")
            if raw_args:
                args_parts.append(json.dumps(raw_args, ensure_ascii=False, default=str)[:800])
    return " ".join(names), " ".join(args_parts)


def fts5_available() -> bool:
    """Return True when the local SQLite build supports FTS5 virtual tables."""
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(x)")
            return True
    except sqlite3.Error:
        return False


def _fts_db_path(agent_dir: Path) -> Path:
    return Path(agent_dir) / FTS_DB_NAME


def _open_fts_db(agent_dir: Path) -> sqlite3.Connection:
    db_path = _fts_db_path(agent_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions_meta (
            path TEXT PRIMARY KEY,
            session_id TEXT,
            name TEXT,
            cwd TEXT,
            mtime REAL,
            size INTEGER
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            path UNINDEXED,
            session_id UNINDEXED,
            role UNINDEXED,
            content,
            tool_names,
            tool_args,
            tokenize='unicode61'
        )
    """)
    return conn


def _parse_session_rows(path: str, fallback_id: str, fallback_name: str) -> Tuple[str, str, str, List[Tuple[str, str, str, str]]]:
    """Read a JSONL session file -> `(session_id, name, cwd, [(role, content, tool_names, tool_args), ...])`."""
    sid, name, cwd = fallback_id, fallback_name, ""
    rows: List[Tuple[str, str, str, str]] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            sline = line.strip()
            if not sline:
                continue
            try:
                e = json.loads(sline)
            except ValueError:
                continue
            etype = e.get("type")
            if etype == "session":
                cwd = str(e.get("cwd") or cwd)
                sid = str(e.get("id") or sid)
            elif etype == "session_info":
                if e.get("name"):
                    name = str(e["name"])
            elif etype == "message":
                m = e.get("message") or {}
                role = m.get("role")
                if role not in ("user", "assistant", "toolResult"):
                    continue
                text = _text_of(m)
                tnames, targs = _tool_meta_of(m)
                if text.strip() or tnames or targs:
                    rows.append((str(role), text, tnames, targs))
    return sid, name, cwd, rows


def sync_session_index(agent_dir: Path, max_files: int = 400) -> Dict[str, int]:
    """Incrementally sync `<agent-dir>/sessions_fts.sqlite` with session JSONLs by `(mtime, size)`."""
    from ..session import SessionManager
    sessions = SessionManager.list_all_sessions(Path(agent_dir))[:max_files]
    live_paths = {str(info.get("path") or "") for info in sessions if info.get("path")}
    stats = {"indexed": 0, "skipped": 0, "deleted": 0}
    with contextlib.closing(_open_fts_db(Path(agent_dir))) as conn:
        existing = {
            row["path"]: (row["mtime"], row["size"])
            for row in conn.execute("SELECT path, mtime, size FROM sessions_meta")
        }
        stale = [p for p in existing if p not in live_paths]
        for p in stale:
            conn.execute("DELETE FROM messages_fts WHERE path = ?", (p,))
            conn.execute("DELETE FROM sessions_meta WHERE path = ?", (p,))
            stats["deleted"] += 1

        for info in sessions:
            path = str(info.get("path") or "")
            if not path:
                continue
            try:
                st = os.stat(path)
                mtime, size = float(st.st_mtime), int(st.st_size)
            except OSError:
                continue
            prev = existing.get(path)
            if prev is not None and prev[0] == mtime and prev[1] == size:
                stats["skipped"] += 1
                continue
            try:
                sid, name, cwd, rows = _parse_session_rows(path, str(info.get("id") or ""), str(info.get("name") or ""))
            except OSError:
                continue
            conn.execute("DELETE FROM messages_fts WHERE path = ?", (path,))
            if rows:
                conn.executemany(
                    "INSERT INTO messages_fts (path, session_id, role, content, tool_names, tool_args) VALUES (?, ?, ?, ?, ?, ?)",
                    [(path, sid, role, content, tnames, targs) for role, content, tnames, targs in rows],
                )
            conn.execute(
                "INSERT OR REPLACE INTO sessions_meta (path, session_id, name, cwd, mtime, size) VALUES (?, ?, ?, ?, ?, ?)",
                (path, sid, name, cwd, mtime, size),
            )
            stats["indexed"] += 1
        conn.commit()
    return stats


def _fts5_match_expr(query: str) -> str:
    """Turn a user query into a safe FTS5 MATCH string (quoting tokens, keeping AND/OR/NOT)."""
    tokens = re.findall(r'"[^"]+"|\S+', query)
    parts: List[str] = []
    for tok in tokens:
        up = tok.upper()
        if up in _FTS_OPERATORS and parts and parts[-1] not in _FTS_OPERATORS:
            parts.append(up)
        else:
            clean = tok.strip('"')
            if re.search(r"[\w]", clean):
                parts.append('"' + clean.replace('"', '""') + '"')
    while parts and parts[-1] in _FTS_OPERATORS:
        parts.pop()
    return " ".join(parts)


def _make_snippet(role: str, content: str, tool_names: str, tool_args: str, words: List[str]) -> str:
    body = content or ""
    if not body.strip() and (tool_names or tool_args):
        body = f"[tools: {tool_names}] {tool_args}".strip()
    elif tool_names:
        body = f"{body} [tools: {tool_names}]"
    tl = body.lower()
    idx = 0
    for w in words:
        pos = tl.find(w)
        if pos >= 0:
            idx = max(0, pos - 80)
            break
    return f"{role}: " + re.sub(r"\s+", " ", body[idx:idx + 240]).strip()


def _search_sessions_fts5(agent_dir: Path, query: str, limit: int, max_files: int, skip: Optional[str]) -> List[Dict[str, Any]]:
    expr = _fts5_match_expr(query)
    if not expr:
        raise sqlite3.OperationalError("empty FTS5 expression")
    sync_session_index(agent_dir, max_files=max_files)
    words = [w.lower() for w in re.findall(r"\S+", query) if w.upper() not in _FTS_OPERATORS]
    by_path: Dict[str, Dict[str, Any]] = {}
    with contextlib.closing(_open_fts_db(Path(agent_dir))) as conn:
        rows = conn.execute(
            """
            SELECT f.path, f.session_id, f.role, f.content, f.tool_names, f.tool_args,
                   bm25(messages_fts) AS score,
                   m.name, m.cwd, m.mtime
            FROM messages_fts f
            JOIN sessions_meta m ON m.path = f.path
            WHERE messages_fts MATCH ?
            ORDER BY score ASC, m.mtime DESC
            LIMIT ?
            """,
            (expr, max(50, limit * 16)),
        ).fetchall()
    for r in rows:
        path = str(r["path"] or "")
        if not path or path == skip:
            continue
        entry = by_path.get(path)
        if entry is None:
            entry = {
                "path": path,
                "id": r["session_id"],
                "name": r["name"] or "",
                "cwd": r["cwd"] or "",
                "mtime": r["mtime"],
                "matches": 0,
                "snippets": [],
                "score": float(r["score"]),
                "tools": [],
                "backend": "fts5",
            }
            by_path[path] = entry
        entry["matches"] += 1
        entry["score"] = min(entry["score"], float(r["score"]))
        if r["tool_names"]:
            for tn in str(r["tool_names"]).split():
                if tn not in entry["tools"]:
                    entry["tools"].append(tn)
        if len(entry["snippets"]) < 2:
            snip = _make_snippet(str(r["role"]), str(r["content"] or ""), str(r["tool_names"] or ""), str(r["tool_args"] or ""), words)
            if snip not in entry["snippets"]:
                entry["snippets"].append(snip)
    hits = sorted(by_path.values(), key=lambda h: (h["score"], -(h.get("mtime") or 0)))
    return hits[:limit]


def _search_sessions_linear(agent_dir: Path, query: str, limit: int = 8, max_files: int = 400, skip: Optional[str] = None) -> List[Dict[str, Any]]:
    from ..session import SessionManager
    words = [w.lower() for w in re.findall(r"\S+", query)]
    if not words:
        return []
    hits: List[Dict[str, Any]] = []
    for info in SessionManager.list_all_sessions(Path(agent_dir))[:max_files]:
        path = str(info.get("path") or "")
        if not path or path == skip:
            continue
        snippets, cwd, name, count, tools_seen = [], "", info.get("name") or "", 0, []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    low = line.lower()
                    if '"type": "session"' in line[:40] or '"type":"session"' in line[:40]:
                        try:
                            cwd = json.loads(line).get("cwd", "")
                        except ValueError:
                            pass
                        continue
                    if not all(w in low for w in words):
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    m = e.get("message") if e.get("type") == "message" else None
                    if not m or m.get("role") not in ("user", "assistant", "toolResult"):
                        continue
                    text = _text_of(m)
                    tnames, targs = _tool_meta_of(m)
                    combined = f"{text} {tnames} {targs}".lower()
                    if not all(w in combined for w in words):
                        continue
                    count += 1
                    for tn in tnames.split():
                        if tn not in tools_seen:
                            tools_seen.append(tn)
                    if len(snippets) < 2:
                        snippets.append(_make_snippet(str(m["role"]), text, tnames, targs, words))
        except OSError:
            continue
        if count:
            hits.append({"path": path, "id": info.get("id"), "name": name, "cwd": cwd, "mtime": info.get("mtime"),
                         "matches": count, "snippets": snippets, "tools": tools_seen, "backend": "linear"})
        if len(hits) >= limit:
            break
    return hits


def search_sessions(
    agent_dir: Path,
    query: str,
    limit: int = 8,
    max_files: int = 400,
    skip: Optional[str] = None,
    *,
    use_fts: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    words = [w.lower() for w in re.findall(r"\S+", query)]
    if not words:
        return []
    want_fts = fts5_available() if use_fts is None else bool(use_fts and fts5_available())
    if want_fts:
        try:
            return _search_sessions_fts5(Path(agent_dir), query, limit, max_files, skip)
        except sqlite3.Error:
            pass
    return _search_sessions_linear(Path(agent_dir), query, limit, max_files, skip)


def format_hits(hits: List[Dict[str, Any]], query: str) -> str:
    if not hits:
        return f"No earlier session mentions: {query}"
    rows = []
    for h in hits:
        when = time.strftime("%Y-%m-%d", time.localtime(h["mtime"])) if h.get("mtime") else "?"
        rows.append(f"{when}  {h.get('name') or (h.get('id') or '')[:8]}  ({h['matches']} match{'es' if h['matches'] != 1 else ''})"
                    f"  {h.get('cwd', '')}\n   " + "\n   ".join(h["snippets"]) + f"\n   resume: omni --session {h.get('id')}")
    return "\n".join(rows)


def _session_tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        query = str(p.get("query") or "").strip()
        if not query:
            raise ToolError("query is required")
        hits = search_sessions(session.agent_dir, query, max(1, min(int(p.get("limit") or 6), 20)),
                               skip=str(session.sessions.file or ""))
        return text_result(format_hits(hits, query), {"sessions": len(hits)})

    return {"session_search": ToolDef(
        name="session_search", label="Session search",
        description="Search earlier conversations (all projects) for the given words. Use it when the user refers "
                    "to something done before, or to check whether a problem was already solved.",
        parameters={"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["query"]},
        execute=execute, prompt_snippet="Search earlier conversations", read_only=True)}


def _session_commands(session: Any) -> Dict[str, Any]:
    def run(args: str) -> str:
        if not args.strip():
            return "Usage: /search <words>"
        return format_hits(search_sessions(session.agent_dir, args, 10, skip=str(session.sessions.file or "")), args)
    return {"search": ("Search earlier sessions by text", run)}


CAPABILITIES = [
    Capability("web-search", "Web search", "web_search through Tavily, Brave, Exa (with a key) or DuckDuckGo (no key).",
               "Oh My Pi web_search, Hermes web_search", tools=_web_tools),
    Capability("session-search", "Session search", "Find earlier conversations by text (SQLite FTS5 + BM25, /search).",
               "Hermes session_search", tools=_session_tools, commands=_session_commands),
]
