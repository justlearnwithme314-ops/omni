"""`prompt-registry`: immutable versioned prompt registry with labels, placeholders, diffs, and Langfuse v2 sync.

Stores prompts locally in `<agent-dir>/prompts_registry.sqlite`:
- Immutable `text` and `chat` prompt versions (append-only version numbers 1, 2, ...).
- Deployment labels (`latest` managed automatically; `production`, `staging`, custom labels;
  atomic label moves and optional protected-label enforcement requiring `force=True`).
- Compilation of `{{variable}}` templates and `{{>placeholder}}` / `{"type": "placeholder"}` blocks
  with cycle detection across linked prompts.
- Model `config` JSON, `tags`, `commit_message`, and unified version diffing.
- Optional remote sync with Langfuse Prompt Management (`/api/public/v2/prompts`).
- Slash command `/prompt [list|get|create|label|diff|compile|protect|sync]` and `prompt_manage` tool.
"""
from __future__ import annotations

import base64
import contextlib
import difflib
import json
import os
import re
import shlex
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union

from .caps import Capability
from .tools.base import ToolDef, ToolError, text_result

DEFAULT_HOST = "https://cloud.langfuse.com"
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_.-]*)\s*\}\}")
_PLACEHOLDER_RE = re.compile(r"\{\{>\s*([a-zA-Z0-9_./:@-]+)\s*\}\}")


def db_path(agent_dir: Union[str, Path]) -> Path:
    return Path(agent_dir) / "prompts_registry.sqlite"


@contextlib.contextmanager
def _db(agent_dir: Union[str, Path]) -> Iterator[sqlite3.Connection]:
    path = db_path(agent_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS prompts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    type TEXT NOT NULL DEFAULT 'text',
                    prompt_json TEXT NOT NULL,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    commit_message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    UNIQUE(name, version)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS prompt_labels (
                    name TEXT NOT NULL,
                    label TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (name, label)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS protected_labels (
                    name TEXT NOT NULL,
                    label TEXT NOT NULL,
                    PRIMARY KEY (name, label)
                )
                """
            )
            yield conn
    finally:
        conn.close()


def _validate_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean or len(clean) > 255:
        raise ValueError("prompt name must be 1..255 characters")
    return clean


def _normalize_prompt_payload(prompt: Any, prompt_type: Optional[str] = None) -> Tuple[str, Any]:
    if prompt_type is None:
        prompt_type = "chat" if isinstance(prompt, list) else "text"
    ptype = str(prompt_type).strip().lower()
    if ptype not in ("text", "chat"):
        raise ValueError(f"unsupported prompt type '{prompt_type}'; expected 'text' or 'chat'")
    if ptype == "text":
        if not isinstance(prompt, str):
            raise ValueError("text prompt must be a string")
        return "text", prompt
    if isinstance(prompt, str):
        try:
            prompt = json.loads(prompt)
        except ValueError as exc:
            raise ValueError(f"chat prompt must be a list of messages ({exc})") from None
    if not isinstance(prompt, list):
        raise ValueError("chat prompt must be a list of message dicts")
    normalized: List[Dict[str, Any]] = []
    for item in prompt:
        if not isinstance(item, dict):
            raise ValueError("each chat prompt entry must be an object")
        if item.get("type") == "placeholder":
            pname = str(item.get("name") or "").strip()
            if not pname:
                raise ValueError("placeholder entry requires a non-empty `name`")
            normalized.append({"type": "placeholder", "name": pname})
        else:
            role = str(item.get("role") or "").strip()
            if not role:
                raise ValueError("chat message requires a `role`")
            msg: Dict[str, Any] = {"role": role, "content": item.get("content", "")}
            if item.get("type"):
                msg["type"] = str(item["type"])
            normalized.append(msg)
    return "chat", normalized


def _labels_for_version(conn: sqlite3.Connection, name: str, version: int) -> List[str]:
    rows = conn.execute(
        "SELECT label FROM prompt_labels WHERE name = ? AND version = ? ORDER BY label",
        (name, version),
    ).fetchall()
    return [r["label"] for r in rows]


def _protected_set(conn: sqlite3.Connection, name: str) -> Set[str]:
    rows = conn.execute("SELECT label FROM protected_labels WHERE name = ?", (name,)).fetchall()
    return {r["label"] for r in rows}


def _row_to_prompt(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "name": row["name"],
        "version": int(row["version"]),
        "type": row["type"],
        "prompt": json.loads(row["prompt_json"]),
        "config": json.loads(row["config_json"]),
        "tags": json.loads(row["tags_json"]),
        "labels": _labels_for_version(conn, row["name"], int(row["version"])),
        "protected_labels": sorted(_protected_set(conn, row["name"])),
        "commit_message": row["commit_message"],
        "created_at": float(row["created_at"]),
    }


def _apply_label_in_conn(
    conn: sqlite3.Connection,
    name: str,
    version: int,
    label: str,
    *,
    force: bool = False,
    protect: bool = False,
    allow_latest: bool = False,
) -> Dict[str, Any]:
    lbl = str(label or "").strip()
    if not lbl:
        raise ValueError("label cannot be empty")
    if lbl == "latest" and not allow_latest:
        raise ValueError("label 'latest' is managed automatically and cannot be moved manually")
    exists = conn.execute("SELECT 1 FROM prompts WHERE name = ? AND version = ?", (name, version)).fetchone()
    if not exists:
        raise ValueError(f"prompt '{name}' version {version} does not exist")
    cur = conn.execute("SELECT version FROM prompt_labels WHERE name = ? AND label = ?", (name, lbl)).fetchone()
    prev_version = int(cur["version"]) if cur else None
    is_prot = conn.execute(
        "SELECT 1 FROM protected_labels WHERE name = ? AND label = ?",
        (name, lbl),
    ).fetchone() is not None
    if is_prot and prev_version is not None and prev_version != version and not force:
        raise ValueError(
            f"label '{lbl}' on '{name}' is protected (currently v{prev_version}); pass force=True to move it"
        )
    now = time.time()
    conn.execute(
        """
        INSERT INTO prompt_labels (name, label, version, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(name, label) DO UPDATE SET version = excluded.version, updated_at = excluded.updated_at
        """,
        (name, lbl, version, now),
    )
    if protect:
        conn.execute("INSERT OR IGNORE INTO protected_labels (name, label) VALUES (?, ?)", (name, lbl))
    return {"name": name, "label": lbl, "version": version, "previous_version": prev_version}


def create_prompt(
    agent_dir: Union[str, Path],
    name: str,
    prompt: Any,
    *,
    prompt_type: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    labels: Optional[List[str]] = None,
    tags: Optional[List[str]] = None,
    commit_message: str = "",
    force: bool = False,
    protected_labels: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Create a new immutable version of `name` and return the created prompt dict."""
    clean_name = _validate_name(name)
    ptype, payload = _normalize_prompt_payload(prompt, prompt_type)
    cfg = dict(config or {})
    tag_list = sorted({str(t).strip() for t in (tags or []) if str(t).strip()})
    prot_req = {str(p).strip() for p in (protected_labels or []) if str(p).strip()}
    now = time.time()

    with _db(agent_dir) as conn:
        row = conn.execute("SELECT COALESCE(MAX(version), 0) AS mv FROM prompts WHERE name = ?", (clean_name,)).fetchone()
        next_ver = int(row["mv"]) + 1
        if not tag_list and next_ver > 1:
            prev = conn.execute(
                "SELECT tags_json FROM prompts WHERE name = ? AND version = ?",
                (clean_name, next_ver - 1),
            ).fetchone()
            if prev:
                tag_list = json.loads(prev["tags_json"])
        elif tag_list and next_ver > 1:
            # Langfuse applies prompt tags across versions of the same prompt.
            conn.execute("UPDATE prompts SET tags_json = ? WHERE name = ?", (json.dumps(tag_list), clean_name))

        conn.execute(
            """
            INSERT INTO prompts (name, version, type, prompt_json, config_json, tags_json, commit_message, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_name,
                next_ver,
                ptype,
                json.dumps(payload, ensure_ascii=False),
                json.dumps(cfg, ensure_ascii=False),
                json.dumps(tag_list, ensure_ascii=False),
                str(commit_message or ""),
                now,
            ),
        )
        _apply_label_in_conn(conn, clean_name, next_ver, "latest", force=True, allow_latest=True)
        for lbl in labels or []:
            lbl_s = str(lbl).strip()
            if not lbl_s or lbl_s == "latest":
                continue
            _apply_label_in_conn(
                conn,
                clean_name,
                next_ver,
                lbl_s,
                force=force,
                protect=(lbl_s in prot_req),
            )
        for lbl_s in prot_req:
            if lbl_s != "latest":
                conn.execute("INSERT OR IGNORE INTO protected_labels (name, label) VALUES (?, ?)", (clean_name, lbl_s))
        created = conn.execute(
            "SELECT * FROM prompts WHERE name = ? AND version = ?",
            (clean_name, next_ver),
        ).fetchone()
        return _row_to_prompt(conn, created)


def get_prompt(
    agent_dir: Union[str, Path],
    name: str,
    *,
    version: Optional[int] = None,
    label: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a prompt by exact `version` or `label` (default: `production` if assigned, else `latest`)."""
    clean_name = _validate_name(name)
    with _db(agent_dir) as conn:
        if version is not None:
            row = conn.execute(
                "SELECT * FROM prompts WHERE name = ? AND version = ?",
                (clean_name, int(version)),
            ).fetchone()
            return _row_to_prompt(conn, row) if row else None

        target_label = str(label).strip() if label else None
        if target_label:
            lbl_row = conn.execute(
                "SELECT version FROM prompt_labels WHERE name = ? AND label = ?",
                (clean_name, target_label),
            ).fetchone()
            if not lbl_row:
                return None
            row = conn.execute(
                "SELECT * FROM prompts WHERE name = ? AND version = ?",
                (clean_name, int(lbl_row["version"])),
            ).fetchone()
            return _row_to_prompt(conn, row) if row else None

        for fallback in ("production", "latest"):
            lbl_row = conn.execute(
                "SELECT version FROM prompt_labels WHERE name = ? AND label = ?",
                (clean_name, fallback),
            ).fetchone()
            if lbl_row:
                row = conn.execute(
                    "SELECT * FROM prompts WHERE name = ? AND version = ?",
                    (clean_name, int(lbl_row["version"])),
                ).fetchone()
                if row:
                    return _row_to_prompt(conn, row)
        row = conn.execute(
            "SELECT * FROM prompts WHERE name = ? ORDER BY version DESC LIMIT 1",
            (clean_name,),
        ).fetchone()
        return _row_to_prompt(conn, row) if row else None


def list_prompts(
    agent_dir: Union[str, Path],
    *,
    name: Optional[str] = None,
    label: Optional[str] = None,
    tag: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List prompt summaries with available versions, labels, tags, and latest config."""
    if not db_path(agent_dir).exists():
        return []
    with _db(agent_dir) as conn:
        rows = conn.execute("SELECT * FROM prompts ORDER BY name ASC, version ASC").fetchall()
        grouped: Dict[str, List[sqlite3.Row]] = {}
        for r in rows:
            grouped.setdefault(r["name"], []).append(r)
        out: List[Dict[str, Any]] = []
        for pname, prows in grouped.items():
            if name and name.lower() not in pname.lower():
                continue
            versions = [int(r["version"]) for r in prows]
            lbl_rows = conn.execute(
                "SELECT label, version FROM prompt_labels WHERE name = ? ORDER BY label",
                (pname,),
            ).fetchall()
            labels_map = {r["label"]: int(r["version"]) for r in lbl_rows}
            tags_list = json.loads(prows[-1]["tags_json"])
            if label and label not in labels_map:
                continue
            if tag and tag not in tags_list:
                continue
            out.append({
                "name": pname,
                "type": prows[-1]["type"],
                "versions": versions,
                "latest_version": versions[-1],
                "labels": sorted(labels_map.keys()),
                "label_versions": labels_map,
                "protected_labels": sorted(_protected_set(conn, pname)),
                "tags": tags_list,
                "last_config": json.loads(prows[-1]["config_json"]),
                "last_updated_at": float(prows[-1]["created_at"]),
            })
        return out


def set_label(
    agent_dir: Union[str, Path],
    name: str,
    version: int,
    label: str,
    *,
    force: bool = False,
    protect: bool = False,
) -> Dict[str, Any]:
    """Assign `label` to `version` (atomically moving it from any prior version)."""
    clean_name = _validate_name(name)
    with _db(agent_dir) as conn:
        return _apply_label_in_conn(conn, clean_name, int(version), label, force=force, protect=protect)


def protect_label(
    agent_dir: Union[str, Path],
    name: str,
    label: str,
    protected: bool = True,
) -> Dict[str, Any]:
    """Mark or unmark `label` on `name` as protected against moves without `force=True`."""
    clean_name = _validate_name(name)
    lbl = str(label or "").strip()
    if not lbl:
        raise ValueError("label cannot be empty")
    if lbl == "latest" and not protected:
        raise ValueError("label 'latest' cannot be unprotected")
    with _db(agent_dir) as conn:
        if protected:
            conn.execute("INSERT OR IGNORE INTO protected_labels (name, label) VALUES (?, ?)", (clean_name, lbl))
        else:
            conn.execute("DELETE FROM protected_labels WHERE name = ? AND label = ?", (clean_name, lbl))
        return {"name": clean_name, "label": lbl, "protected": bool(protected)}


def _format_for_diff(prompt_obj: Dict[str, Any]) -> List[str]:
    if prompt_obj["type"] == "text":
        lines = str(prompt_obj["prompt"]).splitlines(keepends=True)
    else:
        formatted = []
        for m in prompt_obj["prompt"]:
            if m.get("type") == "placeholder":
                formatted.append(f"[placeholder] {{{{>{m['name']}}}}}\n")
            else:
                formatted.append(f"[{m.get('role')}] {m.get('content', '')}\n")
        lines = formatted
    if prompt_obj.get("config"):
        cfg_text = "\n# config\n" + json.dumps(prompt_obj["config"], indent=2, sort_keys=True) + "\n"
        lines.extend(cfg_text.splitlines(keepends=True))
    return lines


def diff_prompts(
    agent_dir: Union[str, Path],
    name: str,
    version_a: int,
    version_b: int,
) -> str:
    """Return a unified diff between `version_a` and `version_b` of prompt `name`."""
    a = get_prompt(agent_dir, name, version=int(version_a))
    b = get_prompt(agent_dir, name, version=int(version_b))
    if a is None:
        raise ValueError(f"prompt '{name}' version {version_a} not found")
    if b is None:
        raise ValueError(f"prompt '{name}' version {version_b} not found")
    diff_lines = list(difflib.unified_diff(
        _format_for_diff(a),
        _format_for_diff(b),
        fromfile=f"{name}@v{version_a}",
        tofile=f"{name}@v{version_b}",
    ))
    return "".join(diff_lines) if diff_lines else f"(no changes between {name}@v{version_a} and {name}@v{version_b})"


def extract_variables(prompt_obj: Dict[str, Any]) -> List[str]:
    """Return sorted unique `{{variable}}` names declared in a prompt."""
    found: Set[str] = set()
    if prompt_obj["type"] == "text":
        found.update(_VAR_RE.findall(str(prompt_obj["prompt"])))
    else:
        for m in prompt_obj["prompt"]:
            if m.get("type") != "placeholder":
                found.update(_VAR_RE.findall(str(m.get("content") or "")))
    return sorted(found)


def _parse_ref(spec: str) -> Tuple[str, Optional[int], Optional[str]]:
    if "@" in spec:
        pname, ver = spec.rsplit("@", 1)
        if ver.isdigit():
            return pname, int(ver), None
    if ":" in spec:
        pname, lbl = spec.rsplit(":", 1)
        return pname, None, lbl
    return spec, None, None


def _compile_text(
    agent_dir: Optional[Union[str, Path]],
    text: str,
    variables: Dict[str, Any],
    placeholders: Dict[str, Any],
    strict: bool,
    stack: Set[str],
) -> str:
    def repl_placeholder(match: re.Match[str]) -> str:
        raw_ref = match.group(1).strip()
        if raw_ref in placeholders:
            val = placeholders[raw_ref]
            return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        if raw_ref in variables:
            val = variables[raw_ref]
            return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        if agent_dir is not None:
            pname, ver, lbl = _parse_ref(raw_ref)
            key = f"{pname}@v{ver}" if ver is not None else f"{pname}:{lbl or 'default'}"
            if key in stack:
                raise ValueError(f"cyclic prompt placeholder reference: {key}")
            sub = get_prompt(agent_dir, pname, version=ver, label=lbl)
            if sub is not None:
                compiled = _compile_obj(agent_dir, sub, variables, placeholders, strict=strict, stack=stack | {key})
                return compiled if isinstance(compiled, str) else json.dumps(compiled, ensure_ascii=False)
        if strict:
            raise ValueError(f"unresolved placeholder '{{{{>{raw_ref}}}}}'")
        return match.group(0)

    rendered = _PLACEHOLDER_RE.sub(repl_placeholder, text)

    def repl_var(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in variables:
            v = variables[key]
            return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if strict:
            raise ValueError(f"missing template variable '{key}'")
        return match.group(0)

    return _VAR_RE.sub(repl_var, rendered)


def _compile_obj(
    agent_dir: Optional[Union[str, Path]],
    prompt_obj: Dict[str, Any],
    variables: Dict[str, Any],
    placeholders: Dict[str, Any],
    *,
    strict: bool,
    stack: Set[str],
) -> Any:
    if prompt_obj["type"] == "text":
        return _compile_text(agent_dir, str(prompt_obj["prompt"]), variables, placeholders, strict, stack)
    out: List[Dict[str, Any]] = []
    for item in prompt_obj["prompt"]:
        if item.get("type") == "placeholder":
            pname = item["name"]
            val = placeholders.get(pname, variables.get(pname))
            if val is None and agent_dir is not None:
                ref_name, ver, lbl = _parse_ref(pname)
                key = f"{ref_name}@v{ver}" if ver is not None else f"{ref_name}:{lbl or 'default'}"
                if key in stack:
                    raise ValueError(f"cyclic prompt placeholder reference: {key}")
                sub = get_prompt(agent_dir, ref_name, version=ver, label=lbl)
                if sub is not None:
                    val = _compile_obj(agent_dir, sub, variables, placeholders, strict=strict, stack=stack | {key})
            if val is None:
                if strict:
                    raise ValueError(f"missing chat placeholder '{pname}'")
                continue
            if isinstance(val, list):
                for m in val:
                    if isinstance(m, dict):
                        msg = dict(m)
                        if isinstance(msg.get("content"), str):
                            msg["content"] = _compile_text(agent_dir, msg["content"], variables, placeholders, strict, stack)
                        out.append(msg)
                    else:
                        out.append({"role": "user", "content": str(m)})
            elif isinstance(val, dict):
                out.append(dict(val))
            else:
                out.append({"role": "user", "content": _compile_text(agent_dir, str(val), variables, placeholders, strict, stack)})
        else:
            msg = dict(item)
            if isinstance(msg.get("content"), str):
                msg["content"] = _compile_text(agent_dir, msg["content"], variables, placeholders, strict, stack)
            out.append(msg)
    return out


def compile_prompt(
    agent_dir: Union[str, Path],
    name: str,
    *,
    version: Optional[int] = None,
    label: Optional[str] = None,
    variables: Optional[Dict[str, Any]] = None,
    placeholders: Optional[Dict[str, Any]] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    """Fetch and compile `name` with `variables` (`{{var}}`) and `placeholders` (`{{>name}}` / chat placeholders)."""
    p = get_prompt(agent_dir, name, version=version, label=label)
    if p is None:
        raise ValueError(f"prompt '{name}' not found")
    vars_dict = dict(variables or {})
    ph_dict = dict(placeholders or {})
    key = f"{p['name']}@v{p['version']}"
    compiled = _compile_obj(agent_dir, p, vars_dict, ph_dict, strict=strict, stack={key})
    return {
        "name": p["name"],
        "version": p["version"],
        "type": p["type"],
        "config": p["config"],
        "labels": p["labels"],
        "compiled": compiled,
    }


# ---------------------------------------------------------------------------
# Optional Langfuse Remote Sync (`/api/public/v2/prompts`)
# ---------------------------------------------------------------------------

def _langfuse_creds(
    host: Optional[str] = None,
    public_key: Optional[str] = None,
    secret_key: Optional[str] = None,
) -> Tuple[str, str]:
    pk = public_key or os.environ.get("LANGFUSE_PUBLIC_KEY") or ""
    sk = secret_key or os.environ.get("LANGFUSE_SECRET_KEY") or ""
    if not pk or not sk:
        raise ValueError("LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are required for remote sync")
    base = (host or os.environ.get("LANGFUSE_HOST") or os.environ.get("LANGFUSE_BASE_URL") or DEFAULT_HOST).rstrip("/")
    token = base64.b64encode(f"{pk}:{sk}".encode()).decode()
    return base, token


def _http_json(method: str, url: str, token: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def pull_remote(
    agent_dir: Union[str, Path],
    name: str,
    *,
    version: Optional[int] = None,
    label: Optional[str] = None,
    host: Optional[str] = None,
    public_key: Optional[str] = None,
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Pull a prompt version from Langfuse `/api/public/v2/prompts/{name}` and store locally."""
    base, token = _langfuse_creds(host, public_key, secret_key)
    q = {}
    if version is not None:
        q["version"] = str(int(version))
    elif label:
        q["label"] = str(label)
    qs = ("?" + urllib.parse.urlencode(q)) if q else ""
    url = f"{base}/api/public/v2/prompts/{urllib.parse.quote(name, safe='')}{qs}"
    remote = _http_json("GET", url, token)
    return create_prompt(
        agent_dir,
        remote.get("name") or name,
        remote.get("prompt"),
        prompt_type=remote.get("type"),
        config=remote.get("config") if isinstance(remote.get("config"), dict) else {},
        labels=[l for l in (remote.get("labels") or []) if l != "latest"],
        tags=remote.get("tags") or [],
        commit_message=remote.get("commitMessage") or "",
        force=True,
    )


def push_remote(
    agent_dir: Union[str, Path],
    name: str,
    *,
    version: Optional[int] = None,
    label: Optional[str] = None,
    host: Optional[str] = None,
    public_key: Optional[str] = None,
    secret_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Push a local prompt version to Langfuse `POST /api/public/v2/prompts`."""
    p = get_prompt(agent_dir, name, version=version, label=label)
    if p is None:
        raise ValueError(f"local prompt '{name}' not found")
    base, token = _langfuse_creds(host, public_key, secret_key)
    body: Dict[str, Any] = {
        "name": p["name"],
        "type": p["type"],
        "prompt": p["prompt"],
        "config": p["config"],
        "labels": [l for l in p["labels"] if l != "latest"],
        "tags": p["tags"],
    }
    if p.get("commit_message"):
        body["commitMessage"] = p["commit_message"]
    return _http_json("POST", f"{base}/api/public/v2/prompts", token, body)


def list_remote(
    *,
    host: Optional[str] = None,
    public_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    name: Optional[str] = None,
    label: Optional[str] = None,
    tag: Optional[str] = None,
) -> Dict[str, Any]:
    base, token = _langfuse_creds(host, public_key, secret_key)
    q = {k: v for k, v in (("name", name), ("label", label), ("tag", tag)) if v}
    qs = ("?" + urllib.parse.urlencode(q)) if q else ""
    return _http_json("GET", f"{base}/api/public/v2/prompts{qs}", token)


def sync_remote(
    agent_dir: Union[str, Path],
    direction: str = "pull",
    name: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Sync prompts between `<agent-dir>/prompts_registry.sqlite` and Langfuse v2 prompts API."""
    d = direction.strip().lower()
    if d == "pull":
        if name:
            pulled = [pull_remote(agent_dir, name, **kwargs)]
        else:
            listing = list_remote(**{k: v for k, v in kwargs.items() if k in ("host", "public_key", "secret_key")})
            pulled = [pull_remote(agent_dir, item["name"], **kwargs) for item in listing.get("data") or [] if item.get("name")]
        return {"direction": "pull", "count": len(pulled), "prompts": [p["name"] for p in pulled]}
    if d == "push":
        names = [name] if name else [p["name"] for p in list_prompts(agent_dir)]
        pushed = [push_remote(agent_dir, n, **kwargs) for n in names]
        return {"direction": "push", "count": len(pushed), "prompts": names}
    raise ValueError(f"unsupported sync direction '{direction}'; expected 'pull' or 'push'")


class PromptRegistry:
    """Object-oriented convenience wrapper around `<agent-dir>/prompts_registry.sqlite`."""

    def __init__(self, agent_dir: Union[str, Path]):
        self.agent_dir = Path(agent_dir)

    def create(self, name: str, prompt: Any, **kwargs: Any) -> Dict[str, Any]:
        return create_prompt(self.agent_dir, name, prompt, **kwargs)

    def get(self, name: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return get_prompt(self.agent_dir, name, **kwargs)

    def list(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return list_prompts(self.agent_dir, **kwargs)

    def set_label(self, name: str, version: int, label: str, **kwargs: Any) -> Dict[str, Any]:
        return set_label(self.agent_dir, name, version, label, **kwargs)

    def protect_label(self, name: str, label: str, protected: bool = True) -> Dict[str, Any]:
        return protect_label(self.agent_dir, name, label, protected=protected)

    def diff(self, name: str, version_a: int, version_b: int) -> str:
        return diff_prompts(self.agent_dir, name, version_a, version_b)

    def compile(self, name: str, **kwargs: Any) -> Dict[str, Any]:
        return compile_prompt(self.agent_dir, name, **kwargs)

    def sync(self, direction: str = "pull", name: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        return sync_remote(self.agent_dir, direction=direction, name=name, **kwargs)


# ---------------------------------------------------------------------------
# Capability: `/prompt` slash command and `prompt_manage` tool
# ---------------------------------------------------------------------------

def _format_prompt_list(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "No prompts stored in the registry yet."
    rows = []
    for it in items:
        lbls = ", ".join(f"{k}=v{v}" for k, v in sorted(it["label_versions"].items()))
        rows.append(f"{it['name']} ({it['type']}) · versions {it['versions']} · {lbls}")
    return "\n".join(rows)


def _commands(session: Any) -> Dict[str, Any]:
    def cmd_prompt(args: str) -> str:
        try:
            tokens = shlex.split(args) if args.strip() else ["list"]
        except ValueError as e:
            return f"Usage error: {e}"
        sub = tokens[0].lower()
        rest = tokens[1:]
        agent_dir = Path(session.agent_dir)

        try:
            if sub == "list":
                return _format_prompt_list(list_prompts(agent_dir))

            if sub == "get":
                if not rest:
                    return "Usage: /prompt get <name> [--version N | --label L]"
                name = rest[0]
                ver, lbl = None, None
                i = 1
                while i < len(rest):
                    if rest[i] == "--version" and i + 1 < len(rest):
                        ver = int(rest[i + 1])
                        i += 2
                    elif rest[i] == "--label" and i + 1 < len(rest):
                        lbl = rest[i + 1]
                        i += 2
                    else:
                        i += 1
                p = get_prompt(agent_dir, name, version=ver, label=lbl)
                if not p:
                    return f"Prompt '{name}' not found."
                return json.dumps(p, indent=2, ensure_ascii=False)

            if sub == "create":
                if len(rest) < 2:
                    return "Usage: /prompt create <name> <text-or-json> [--type text|chat] [--label L] [--config JSON] [--message TEXT]"
                name = rest[0]
                raw_prompt = rest[1]
                ptype, labels, cfg, msg, force = None, [], {}, "", False
                i = 2
                while i < len(rest):
                    if rest[i] == "--type" and i + 1 < len(rest):
                        ptype = rest[i + 1]
                        i += 2
                    elif rest[i] == "--label" and i + 1 < len(rest):
                        labels.append(rest[i + 1])
                        i += 2
                    elif rest[i] == "--config" and i + 1 < len(rest):
                        cfg = json.loads(rest[i + 1])
                        i += 2
                    elif rest[i] in ("--message", "-m") and i + 1 < len(rest):
                        msg = rest[i + 1]
                        i += 2
                    elif rest[i] == "--force":
                        force = True
                        i += 1
                    else:
                        i += 1
                p = create_prompt(agent_dir, name, raw_prompt, prompt_type=ptype, config=cfg, labels=labels, commit_message=msg, force=force)
                return f"Created {p['name']} v{p['version']} ({p['type']}) · labels: {', '.join(p['labels'])}"

            if sub == "label":
                if len(rest) < 3:
                    return "Usage: /prompt label <name> <version> <label> [--force] [--protect]"
                name, ver, lbl = rest[0], int(rest[1]), rest[2]
                force = "--force" in rest[3:]
                prot = "--protect" in rest[3:]
                res = set_label(agent_dir, name, ver, lbl, force=force, protect=prot)
                prev = f" (moved from v{res['previous_version']})" if res.get("previous_version") else ""
                return f"Labeled {name} v{ver} as '{lbl}'{prev}."

            if sub == "diff":
                if len(rest) < 3:
                    return "Usage: /prompt diff <name> <version_a> <version_b>"
                return diff_prompts(agent_dir, rest[0], int(rest[1]), int(rest[2]))

            if sub == "compile":
                if not rest:
                    return "Usage: /prompt compile <name> [--version N | --label L] [--vars JSON] [--placeholders JSON]"
                name = rest[0]
                ver, lbl, variables, placeholders = None, None, {}, {}
                i = 1
                while i < len(rest):
                    if rest[i] == "--version" and i + 1 < len(rest):
                        ver = int(rest[i + 1])
                        i += 2
                    elif rest[i] == "--label" and i + 1 < len(rest):
                        lbl = rest[i + 1]
                        i += 2
                    elif rest[i] == "--vars" and i + 1 < len(rest):
                        variables = json.loads(rest[i + 1])
                        i += 2
                    elif rest[i] == "--placeholders" and i + 1 < len(rest):
                        placeholders = json.loads(rest[i + 1])
                        i += 2
                    else:
                        i += 1
                res = compile_prompt(agent_dir, name, version=ver, label=lbl, variables=variables, placeholders=placeholders)
                c = res["compiled"]
                return c if isinstance(c, str) else json.dumps(c, indent=2, ensure_ascii=False)

            if sub == "protect":
                if len(rest) < 2:
                    return "Usage: /prompt protect <name> <label> [off]"
                prot = not (len(rest) > 2 and rest[2].lower() in ("off", "false", "0"))
                protect_label(agent_dir, rest[0], rest[1], protected=prot)
                return f"Label '{rest[1]}' on '{rest[0]}' is now {'protected' if prot else 'unprotected'}."

            if sub == "sync":
                direction = rest[0] if rest else "pull"
                name = rest[1] if len(rest) > 1 else None
                res = sync_remote(agent_dir, direction=direction, name=name)
                return f"Synced ({res['direction']}): {res['count']} prompt(s)"

            return "Usage: /prompt [list|get|create|label|diff|compile|protect|sync]"
        except (ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            return f"/prompt error: {exc}"

    return {"prompt": ("Manage versioned prompts (list, get, create, label, diff, compile, sync)", cmd_prompt)}


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id: str, p: Dict[str, Any], signal=None, on_update=None, ctx=None) -> Dict[str, Any]:
        action = str(p.get("action") or "").strip().lower()
        agent_dir = Path(session.agent_dir)
        try:
            if action == "list":
                items = list_prompts(agent_dir, name=p.get("name"), label=p.get("label"), tag=p.get("tag"))
                return text_result(_format_prompt_list(items), {"prompts": items})

            if action == "get":
                name = str(p.get("name") or "")
                res = get_prompt(agent_dir, name, version=p.get("version"), label=p.get("label"))
                if not res:
                    raise ToolError(f"prompt '{name}' not found")
                return text_result(json.dumps(res, indent=2, ensure_ascii=False), res)

            if action == "create":
                res = create_prompt(
                    agent_dir,
                    str(p.get("name") or ""),
                    p.get("prompt"),
                    prompt_type=p.get("type"),
                    config=p.get("config"),
                    labels=p.get("labels") or ([p["label"]] if p.get("label") else None),
                    tags=p.get("tags"),
                    commit_message=str(p.get("commit_message") or ""),
                    force=bool(p.get("force")),
                    protected_labels=p.get("protected_labels"),
                )
                return text_result(f"Created {res['name']} v{res['version']} ({res['type']})", res)

            if action == "label":
                if p.get("version") is None or not p.get("label"):
                    raise ToolError("label action requires `name`, `version`, and `label`")
                res = set_label(
                    agent_dir,
                    str(p.get("name") or ""),
                    int(p["version"]),
                    str(p["label"]),
                    force=bool(p.get("force")),
                    protect=bool(p.get("protected")),
                )
                return text_result(f"Labeled {res['name']} v{res['version']} as '{res['label']}'", res)

            if action == "protect":
                if not p.get("name") or not p.get("label"):
                    raise ToolError("protect action requires `name` and `label`")
                res = protect_label(agent_dir, str(p["name"]), str(p["label"]), protected=bool(p.get("protected", True)))
                return text_result(f"{res['name']}:{res['label']} protected={res['protected']}", res)

            if action == "diff":
                if p.get("version_a") is None or p.get("version_b") is None:
                    raise ToolError("diff action requires `name`, `version_a`, and `version_b`")
                d = diff_prompts(agent_dir, str(p.get("name") or ""), int(p["version_a"]), int(p["version_b"]))
                return text_result(d, {"name": p.get("name"), "version_a": p["version_a"], "version_b": p["version_b"]})

            if action == "compile":
                res = compile_prompt(
                    agent_dir,
                    str(p.get("name") or ""),
                    version=p.get("version"),
                    label=p.get("label"),
                    variables=p.get("variables"),
                    placeholders=p.get("placeholders"),
                    strict=bool(p.get("strict")),
                )
                c = res["compiled"]
                return text_result(c if isinstance(c, str) else json.dumps(c, indent=2, ensure_ascii=False), res)

            if action == "sync":
                res = sync_remote(
                    agent_dir,
                    direction=str(p.get("direction") or "pull"),
                    name=p.get("name"),
                    version=p.get("version"),
                    label=p.get("label"),
                )
                return text_result(f"Synced ({res['direction']}): {res['count']} prompt(s)", res)

            raise ToolError(f"unknown action '{action}'; use list, get, create, label, protect, diff, compile, or sync")
        except (ValueError, urllib.error.URLError) as exc:
            raise ToolError(str(exc)) from None

    return {
        "prompt_manage": ToolDef(
            name="prompt_manage",
            label="Prompt Registry",
            description=(
                "Manage immutable versioned prompts (`text` or `chat`), deployment labels (`production`, `staging`), "
                "named `{{variable}}` and `{{>placeholder}}` compilation, unified diffs, and Langfuse remote sync."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "get", "create", "label", "protect", "diff", "compile", "sync"],
                    },
                    "name": {"type": "string"},
                    "prompt": {"description": "Prompt string (text) or list of chat message/placeholder dicts (chat)"},
                    "type": {"type": "string", "enum": ["text", "chat"]},
                    "version": {"type": "integer"},
                    "version_a": {"type": "integer"},
                    "version_b": {"type": "integer"},
                    "label": {"type": "string"},
                    "labels": {"type": "array", "items": {"type": "string"}},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "config": {"type": "object"},
                    "commit_message": {"type": "string"},
                    "variables": {"type": "object"},
                    "placeholders": {"type": "object"},
                    "strict": {"type": "boolean"},
                    "force": {"type": "boolean"},
                    "protected": {"type": "boolean"},
                    "protected_labels": {"type": "array", "items": {"type": "string"}},
                    "direction": {"type": "string", "enum": ["pull", "push"]},
                },
                "required": ["action"],
            },
            execute=execute,
        )
    }


CAPABILITIES = [
    Capability(
        "prompt-registry",
        "Prompt Registry",
        "Versioned SQLite prompt registry with labels, placeholders, unified diffs, and Langfuse v2 sync.",
        "Langfuse",
        tools=_tools,
        commands=_commands,
        group="feature",
    )
]
