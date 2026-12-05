"""Profiles as data: `profiles/<name>.{json,yaml,yml}` (+ `~/.omni/profiles/`), resolved through `extends`.

A profile says which parts of the harness load, from the barebones `core` up to `full` / `enterprise`:
    tools              tool list spec ("read,bash,edit,write", "+grep", ...)
    capabilities       native modules to switch on (see `src/pi/caps`): ["todo", "ask"] replaces the inherited list,
                       ["+memory", "-ask"] edits it
    pi_extensions      load Pi / Oh My Pi extensions through the Node host
    omni_plugins_pi    also load extensions from Omni's plugins/pi folder
    only_extensions    ["pi-antigravity", ...]: load just these extensions (by folder or package name), even when
                       pi_extensions / omni_plugins_pi are false - a minimal profile with one or two extensions
    omni_registry      {"enabled": bool, "sources": [mcp, hermes, openclaw, omni]} - Omni's plugin registry
    permission_gate    confirm destructive tool calls
    mcp                false = do not start MCP servers
    skills             false = do not discover or load skills
    prompt_templates   false = do not discover or load prompt templates
    context_files      false = do not load AGENTS.md / CLAUDE.md context files
    ignore_overlay     true = ignore global omni-capabilities.json toggles
    skills_budget_chars  cap on the skills listing in the prompt (descriptions are shortened to fit)
    prompt_append      extra system prompt text
    accent / description  UI chrome

Built-in profiles are named for what they are; the names of the harnesses that inspired them still work as aliases
(`pi` -> core, `omp` -> coder, `hermes` -> assistant, `openclaw` -> autonomous).

Upgrades:
- Custom profile loading & saving in both JSON and YAML (`.json`, `.yaml`, `.yml`), using PyYAML lazily with a
  pure-stdlib YAML subset parser & serializer fallback.
- Per-profile capability overlays (`omni-capabilities.<name>.json`).
- 8-Harness composable presets (`HARNESS_PRESETS`), `compose_profile(...)`, and `capabilities_by_harness()`.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILE = "core"
PROFILE_EXTENSIONS = (".json", ".yaml", ".yml")

BUILTIN: Dict[str, Dict[str, Any]] = {
    "core": {"name": "core", "description": "Barebones core.", "accent": "#7aa2ff", "tools": "read,bash,edit,write",
             "pi_extensions": True, "omni_plugins_pi": True, "omni_registry": {"enabled": False}, "permission_gate": False,
             "capabilities": [], "prompt_append": ""},
}
ALIASES = {"default": "core", "minimal": "core", "barebones": "core", "pi": "core", "omp": "coder", "ohmypi": "coder",
           "hermes": "assistant", "openclaw": "autonomous", "bare": "pure", "zero": "pure", "naked": "pure"}
ORDER = ["core", "lean", "coder", "assistant", "balanced", "autonomous", "full", "evolve", "opencode", "enterprise", "pure"]

HARNESS_ORDER = ("Pi", "Oh My Pi", "OpenClaw", "OpenCode", "Hermes", "Temporal", "Daytona", "Langfuse")
HARNESS_PRESET_ALIASES = {
    "core": "pi",
    "pi-mono": "pi",
    "oh-my-pi": "omp",
    "ohmypi": "omp",
    "oh my pi": "omp",
    "open-code": "opencode",
    "open-claw": "openclaw",
    "hermes-agent": "hermes",
}
HARNESS_PRESETS: Dict[str, List[str]] = {
    "pi": ["console-bridge"],
    "omp": [
        "todo", "task", "ask", "fetch", "checkpoint", "plan", "ast", "web-search",
        "code-nav", "code-exec", "lsp", "github", "rules", "secrets", "file-inspect",
        "keywords", "quiet-output", "model-roles", "omp-tools", "mnemopi", "repo-map", "worktree",
    ],
    "opencode": [
        "opencode-compat", "opencode-snapshot", "lsp", "diagnostics", "plan", "approvals", "secrets",
    ],
    "openclaw": [
        "openclaw-plugins", "approvals", "advisor", "feeds", "board", "quiet-output", "scheduler", "nodes",
    ],
    "hermes": [
        "hermes-plugins", "memory", "memory-archive", "memory-reflect", "skill-authoring",
        "skill-curator", "session-search", "self-evolve", "consensus", "voice", "persona",
        "image-gen", "toolsets",
    ],
    "temporal": ["durable", "scheduler", "budget"],
    "daytona": ["sandbox"],
    "langfuse": ["tracing", "prompt-registry"],
}


# -------------------------------------------------------------------------------------- stdlib YAML subset & lazy PyYAML
def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and in_double:
            i += 2
            continue
        if ch == "'" and not in_double:
            if in_single and i + 1 < len(line) and line[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (i == 0 or line[i - 1].isspace()):
            return line[:i]
        i += 1
    return line


def _split_top_level(text: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    cur: List[str] = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and in_double:
            cur.append(ch)
            if i + 1 < len(text):
                cur.append(text[i + 1])
                i += 2
                continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == sep and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
                i += 1
                continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _unquote_yaml(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        try:
            return str(json.loads(raw))
        except ValueError:
            return raw[1:-1]
    return raw


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [] if not inner else [_parse_yaml_scalar(item) for item in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: Dict[str, Any] = {}
        for item in _split_top_level(inner, ","):
            if ":" not in item:
                raise ValueError(f"invalid YAML flow mapping entry: {item!r}")
            k, v = item.split(":", 1)
            out[_unquote_yaml(k.strip())] = _parse_yaml_scalar(v)
        return out
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return _unquote_yaml(s)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", s):
        return int(s)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", s) and ("." in s or "e" in s or "E" in s):
        return float(s)
    return s


def _find_colon_split(text: str) -> Optional[Tuple[str, str]]:
    in_single = False
    in_double = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and in_double:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if i + 1 == len(text) or text[i + 1].isspace():
                return text[:i].strip(), text[i + 1:].strip()
        i += 1
    return None


def _parse_yaml_subset(text: str) -> Any:
    """Pure-stdlib YAML subset parser supporting mappings, lists, flow collections, scalars, and block strings."""
    if text.startswith("\ufeff"):
        text = text[1:]
    raw_lines = text.splitlines()
    tokens: List[Tuple[int, str, str]] = []
    for raw in raw_lines:
        if "\t" in raw[:len(raw) - len(raw.lstrip(" \t"))]:
            raise ValueError("tabs are not allowed in YAML indentation")
        cleaned = _strip_yaml_comment(raw).rstrip()
        stripped = cleaned.strip()
        if not stripped or stripped in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, stripped, raw))

    if not tokens:
        return {}

    def collect_block_scalar(idx: int, parent_indent: int, style: str) -> Tuple[str, int]:
        # Gather raw lines belonging to | or > block
        raw_start = idx
        # Map back to raw_lines isn't trivial after skipping blanks; collect from tokens or use raw_lines directly.
        lines_out: List[str] = []
        base_indent: Optional[int] = None
        while idx < len(tokens):
            ind, content, raw_line = tokens[idx]
            if ind <= parent_indent:
                break
            if base_indent is None:
                base_indent = ind
            lines_out.append(raw_line[base_indent:] if len(raw_line) >= base_indent else content)
            idx += 1
        joined = "\n".join(lines_out) if style.startswith("|") else " ".join(x.strip() for x in lines_out)
        if not style.endswith("-") and joined:
            joined += "\n"
        del raw_start
        return joined, idx

    def parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(tokens):
            return None, idx
        block_indent, first_content, _ = tokens[idx]
        if block_indent < min_indent:
            return None, idx
        is_seq = first_content == "-" or first_content.startswith("- ")
        if is_seq:
            seq: List[Any] = []
            while idx < len(tokens):
                ind, content, _ = tokens[idx]
                if ind != block_indent or not (content == "-" or content.startswith("- ")):
                    break
                after = content[1:].strip()
                idx += 1
                if not after:
                    if idx < len(tokens) and tokens[idx][0] > block_indent:
                        val, idx = parse_block(idx, block_indent + 1)
                    else:
                        val = None
                    seq.append(val)
                elif after in ("|", "|-", ">", ">-"):
                    val, idx = collect_block_scalar(idx, block_indent, after)
                    seq.append(val)
                elif _find_colon_split(after) is not None and not after.startswith(("{", "[", '"', "'")):
                    k_raw, v_raw = _find_colon_split(after)  # type: ignore[misc]
                    item_dict: Dict[str, Any] = {}
                    key = _unquote_yaml(k_raw)
                    if not v_raw:
                        if idx < len(tokens) and tokens[idx][0] > block_indent:
                            val, idx = parse_block(idx, block_indent + 1)
                        else:
                            val = None
                        item_dict[key] = val
                    elif v_raw in ("|", "|-", ">", ">-"):
                        val, idx = collect_block_scalar(idx, block_indent, v_raw)
                        item_dict[key] = val
                    else:
                        item_dict[key] = _parse_yaml_scalar(v_raw)
                    if idx < len(tokens) and tokens[idx][0] > block_indent and not (tokens[idx][1] == "-" or tokens[idx][1].startswith("- ")):
                        rest_dict, idx = parse_block(idx, block_indent + 1)
                        if isinstance(rest_dict, dict):
                            item_dict.update(rest_dict)
                    seq.append(item_dict)
                else:
                    seq.append(_parse_yaml_scalar(after))
            return seq, idx

        mapping: Dict[str, Any] = {}
        while idx < len(tokens):
            ind, content, _ = tokens[idx]
            if ind != block_indent or content == "-" or content.startswith("- "):
                break
            split = _find_colon_split(content)
            if split is None:
                raise ValueError(f"invalid YAML mapping line: {content!r}")
            k_raw, v_raw = split
            key = _unquote_yaml(k_raw)
            idx += 1
            if v_raw in ("|", "|-", ">", ">-"):
                val, idx = collect_block_scalar(idx, block_indent, v_raw)
                mapping[key] = val
            elif not v_raw:
                if idx < len(tokens):
                    nxt_ind, nxt_content, _ = tokens[idx]
                    nxt_is_seq = nxt_content == "-" or nxt_content.startswith("- ")
                    if nxt_ind > block_indent or (nxt_ind == block_indent and nxt_is_seq):
                        val, idx = parse_block(idx, nxt_ind)
                    else:
                        val = None
                else:
                    val = None
                mapping[key] = val
            else:
                mapping[key] = _parse_yaml_scalar(v_raw)
        return mapping, idx

    result, _ = parse_block(0, 0)
    return result


def _yaml_scalar_str(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    needs_quote = (
        not s
        or s != s.strip()
        or "\n" in s
        or "\r" in s
        or ": " in s
        or s.endswith(":")
        or " #" in s
        or s.startswith(("#", "-", "[", "{", "*", "&", "!", "|", ">", "'", '"', "%", "@", "`", "?"))
        or s.lower() in ("true", "false", "null", "~", "yes", "no")
        or bool(re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", s))
    )
    return json.dumps(s, ensure_ascii=False) if needs_quote else s


def _dump_yaml_subset(data: Any, indent: int = 0) -> str:
    pad = " " * indent
    if isinstance(data, dict):
        if not data:
            return "{}" if indent > 0 else "{}\n"
        lines: List[str] = []
        for k, v in data.items():
            key_s = _yaml_scalar_str(str(k))
            if isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{key_s}: {{}}")
                else:
                    lines.append(f"{pad}{key_s}:")
                    lines.append(_dump_yaml_subset(v, indent + 2).rstrip("\n"))
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{key_s}: []")
                else:
                    lines.append(f"{pad}{key_s}:")
                    lines.append(_dump_yaml_subset(v, indent + 2).rstrip("\n"))
            else:
                lines.append(f"{pad}{key_s}: {_yaml_scalar_str(v)}")
        return "\n".join(lines) + ("\n" if indent == 0 else "")
    if isinstance(data, list):
        if not data:
            return "[]" if indent > 0 else "[]\n"
        lines = []
        for item in data:
            if isinstance(item, dict) and item:
                sub = _dump_yaml_subset(item, indent + 2).splitlines()
                first = sub[0].lstrip(" ")
                lines.append(f"{pad}- {first}")
                lines.extend(sub[1:])
            elif isinstance(item, list) and item:
                lines.append(f"{pad}-")
                lines.append(_dump_yaml_subset(item, indent + 2).rstrip("\n"))
            else:
                lines.append(f"{pad}- {_yaml_scalar_str(item)}")
        return "\n".join(lines) + ("\n" if indent == 0 else "")
    return f"{pad}{_yaml_scalar_str(data)}" + ("\n" if indent == 0 else "")


def parse_yaml(text: str) -> Any:
    """Parse YAML using PyYAML lazily if available, falling back to the stdlib YAML subset parser."""
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text)
    except ImportError:
        return _parse_yaml_subset(text)


def dump_yaml(data: Any) -> str:
    """Serialize data as YAML using PyYAML lazily if available, falling back to the stdlib YAML serializer."""
    try:
        import yaml  # type: ignore
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    except ImportError:
        return _dump_yaml_subset(data)


# -------------------------------------------------------------------------------------- core profile API
def canonical(name: Optional[str]) -> str:
    n = (name or DEFAULT_PROFILE).lower()
    return ALIASES.get(n, n)


def user_profiles_dir() -> Path:
    """Where `/profile save` writes: `OMNI_PROFILES_DIR` when set, else `~/.omni/profiles`."""
    extra = os.environ.get("OMNI_PROFILES_DIR")
    return Path(extra) if extra else Path.home() / ".omni" / "profiles"


def profile_dirs() -> List[Path]:
    dirs = [PROJECT_ROOT / "profiles", Path.home() / ".omni" / "profiles"]
    extra = os.environ.get("OMNI_PROFILES_DIR")
    if extra:
        dirs.append(Path(extra))
    return dirs


def _read_profile_file(path: Path) -> Dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        data = parse_yaml(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"profile {path} must define a mapping/object")
    return data


def _find_profile_files(directory: Path, name: str) -> List[Path]:
    return [directory / f"{name}{ext}" for ext in PROFILE_EXTENSIONS if (directory / f"{name}{ext}").is_file()]


def _raw(name: str) -> Optional[Dict[str, Any]]:
    found = None
    for d in profile_dirs():
        for p in _find_profile_files(d, name):
            try:
                found = _read_profile_file(p)  # later dirs override earlier ones
            except Exception:
                continue
    return found or BUILTIN.get(name)


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_profile(name: Optional[str]) -> Dict[str, Any]:
    name = ALIASES.get((name or DEFAULT_PROFILE).lower(), (name or DEFAULT_PROFILE).lower())
    chain: List[Dict[str, Any]] = []
    cur: Optional[str] = name
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        raw = _raw(cur)
        if raw is None:
            break
        chain.insert(0, raw)
        cur = raw.get("extends")
    if not chain:
        chain = [BUILTIN[DEFAULT_PROFILE]]
        name = DEFAULT_PROFILE
    from .caps import merge_capability_lists
    prof: Dict[str, Any] = {}
    caps: List[str] = []
    for c in chain:
        prof = _merge(prof, {k: v for k, v in c.items() if k not in ("extends", "capabilities")})
        if isinstance(c.get("capabilities"), list):
            caps = merge_capability_lists(caps, [str(x) for x in c["capabilities"]])
    prof["capabilities"] = caps
    prof["name"] = name
    return prof


def _all_profile_names() -> set:
    names = set(BUILTIN)
    for d in profile_dirs():
        if d.is_dir():
            for ext in PROFILE_EXTENSIONS:
                names.update(p.stem for p in d.glob(f"*{ext}"))
    return names


def list_profiles() -> List[Dict[str, Any]]:
    names = _all_profile_names()
    return [load_profile(n) for n in sorted(names, key=lambda n: (ORDER.index(n) if n in ORDER else 99, n))]


def delete_profile(name: str) -> None:
    name = (name or "").strip().lower()
    files = _find_profile_files(user_profiles_dir(), name) if name else []
    if not name or not files:
        raise ValueError(f"'{name}' is not a custom profile (built-in profiles cannot be deleted)")
    for f in files:
        f.unlink()


def describe_profile(name: Optional[str]) -> List[str]:
    """What a profile is made of, for `/profile show`."""
    from .caps import load_builtin
    prof = load_profile(name)
    caps = load_builtin()
    custom = bool(_find_profile_files(user_profiles_dir(), prof["name"]))
    lines = [f"{prof['name']}{' (custom)' if custom else ''} — {prof.get('description', '')}", f"  tools: {prof.get('tools', '')}", "  modules:"]
    lines += [f"    {c:<19} {caps[c].description if c in caps else '(unknown)'}" for c in prof.get("capabilities") or []] or ["    (none)"]
    on = [c.id for c in caps.values() if c.is_on is not None and c.is_on(prof)]
    lines.append(f"  hosts on: {', '.join(sorted(on)) or '(none)'}")
    disabled = [k for k in ("pi_extensions", "omni_plugins_pi", "mcp", "skills", "prompt_templates", "context_files")
                if prof.get(k) is False]
    if disabled:
        lines.append(f"  disabled: {', '.join(disabled)}")
    if prof.get("ignore_overlay"):
        lines.append("  ignore_overlay: true")
    skip = {"name", "description", "tools", "capabilities", "accent", "pi_extensions", "omni_plugins_pi",
            "omni_registry", "permission_gate", "mcp", "skills", "prompt_templates", "context_files",
            "bundled_skills", "ignore_overlay", "prompt_append", "_overlay"}
    for k in sorted(k for k in prof if k not in skip and prof.get(k)):
        lines.append(f"  {k}: {json.dumps(prof[k])}")
    return lines


def save_profile(name: str, extends: str, capabilities: List[str], description: str = "",
                 extra: Optional[Dict[str, Any]] = None, overwrite: bool = False, fmt: str = "json") -> Path:
    """Write a custom profile (`/profile save <name>`): parent profile plus capability list in JSON or YAML."""
    name = name.strip().lower()
    ext = fmt.strip().lower().lstrip(".")
    if ext not in ("json", "yaml", "yml"):
        raise ValueError(f"unsupported profile format '{fmt}' (use json, yaml, or yml)")
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", name):
        raise ValueError("profile names use lowercase letters, numbers, - and _ (max 32)")
    if name in ALIASES or _find_profile_files(PROJECT_ROOT / "profiles", name) or name in BUILTIN:
        raise ValueError(f"'{name}' is a built-in profile name; pick another")
    d = user_profiles_dir()
    d.mkdir(parents=True, exist_ok=True)
    data = {"name": name, "extends": extends, "description": description or f"Custom profile based on {extends}.",
            "capabilities": list(capabilities), **(extra or {})}
    existing = _find_profile_files(d, name)
    if existing and not overwrite:
        raise ValueError(f"a custom profile '{name}' already exists; use /profile edit {name} or pick another name")
    path = d / f"{name}.{ext}"
    if overwrite:
        for old in existing:
            if old != path:
                old.unlink()
    content = json.dumps(data, indent=2) if ext == "json" else dump_yaml(data)
    path.write_text(content, encoding="utf-8")
    return path


def _config_path() -> Path:
    return PROJECT_ROOT / "omni.config.json"


def active_profile_name() -> str:
    """omni.config.json `command_profile`, falling back to harness.config.json `active_mode`, then `core`."""
    names = _all_profile_names()
    for path, key in ((_config_path(), "command_profile"), (PROJECT_ROOT / "harness.config.json", "active_mode")):
        try:
            val = json.loads(path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError):
            continue
        if isinstance(val, str):
            val = ALIASES.get(val.lower(), val.lower())
            if val in names:
                return val
    return DEFAULT_PROFILE


def set_active_profile(name: str) -> None:
    path = _config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data["command_profile"] = name
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# -------------------------------------------------------------------------------------- per-profile capability overlays
def profile_overlay_file(profile_name: Optional[str]) -> str:
    """Filename for a profile-specific capability overlay: `omni-capabilities.<name>.json`."""
    name = canonical(profile_name)
    safe = re.sub(r"[^a-z0-9_-]", "", name)
    if not safe:
        raise ValueError(f"invalid profile name for overlay: {profile_name!r}")
    return f"omni-capabilities.{safe}.json"


def read_profile_overlay(agent_dir: Path, profile_name: Optional[str]) -> Dict[str, bool]:
    """Read `<agent-dir>/omni-capabilities.<profile>.json`, returning `{cap_id: bool}`."""
    p = Path(agent_dir) / profile_overlay_file(profile_name)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): bool(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_profile_overlay(agent_dir: Path, profile_name: Optional[str], overlay: Dict[str, bool]) -> Path:
    """Write or remove `<agent-dir>/omni-capabilities.<profile>.json`."""
    p = Path(agent_dir) / profile_overlay_file(profile_name)
    if overlay:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({str(k): bool(v) for k, v in overlay.items()}, indent=2, sort_keys=True), encoding="utf-8")
    elif p.exists():
        p.unlink()
    return p


def resolve_profile_overlays(profile: Dict[str, Any], agent_dir: Path, include_global: bool = True) -> Dict[str, Any]:
    """Apply global `omni-capabilities.json` and per-profile `omni-capabilities.<name>.json` (per-profile wins)."""
    from .caps import load_builtin, read_overlay
    caps = load_builtin()
    prof = json.loads(json.dumps(profile))
    enabled = [c for c in prof.get("capabilities") or [] if isinstance(c, str)]
    combined: Dict[str, bool] = {}
    if include_global and not prof.get("ignore_overlay"):
        combined.update(read_overlay(agent_dir))
    combined.update(read_profile_overlay(agent_dir, prof.get("name")))
    for cid, on in combined.items():
        cap = caps.get(cid)
        if cap is None:
            continue
        if cap.apply is not None:
            cap.apply(prof, on)
        elif on and cid not in enabled:
            enabled.append(cid)
        elif not on and cid in enabled:
            enabled.remove(cid)
    prof["capabilities"] = enabled
    prof["_overlay"] = combined
    return prof


# -------------------------------------------------------------------------------------- 8-harness presets & composition
def _normalize_preset_name(name: str) -> str:
    key = (name or "").strip().lower()
    key = HARNESS_PRESET_ALIASES.get(key, key)
    if key not in HARNESS_PRESETS:
        raise ValueError(f"unknown harness preset '{name}'. Available: {', '.join(HARNESS_PRESETS)}")
    return key


def compose_profile(
    name: str,
    base: str = "lean",
    presets: Sequence[str] = (),
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
    extra: Optional[Dict[str, Any]] = None,
    save: bool = False,
    overwrite: bool = False,
    fmt: str = "json",
    only_known: bool = True,
) -> Dict[str, Any]:
    """Compose a custom profile from a base profile, 8-harness presets, and explicit +/- capability edits."""
    from .caps import load_builtin
    known = load_builtin()
    base_name = canonical(base)
    base_prof = load_profile(base_name)
    caps_list = list(base_prof.get("capabilities") or [])
    preset_list = [presets] if isinstance(presets, str) else list(presets or ())
    add_list = [add] if isinstance(add, str) else list(add or ())
    remove_list = [remove] if isinstance(remove, str) else list(remove or ())

    merged = json.loads(json.dumps(base_prof))
    normalized_presets = [_normalize_preset_name(p) for p in preset_list if str(p).strip()]
    for preset in normalized_presets:
        if preset == "pi":
            merged["pi_extensions"] = True
            merged.setdefault("mcp", True)
        for cid in HARNESS_PRESETS[preset]:
            if only_known and cid not in known:
                continue
            cap = known.get(cid)
            if cap is not None and cap.is_on is not None:
                cap.apply(merged, True)
            elif cid not in caps_list:
                caps_list.append(cid)

    for raw_cid in add_list:
        cid = str(raw_cid).strip()
        if not cid:
            continue
        if only_known and cid not in known:
            raise ValueError(f"unknown capability '{cid}'")
        cap = known.get(cid)
        if cap is not None and cap.is_on is not None:
            cap.apply(merged, True)
        elif cid not in caps_list:
            caps_list.append(cid)

    for raw_cid in remove_list:
        cid = str(raw_cid).strip()
        if not cid:
            continue
        cap = known.get(cid)
        if cap is not None and cap.is_on is not None:
            cap.apply(merged, False)
        elif cid in caps_list:
            caps_list.remove(cid)

    if isinstance(extra, dict):
        merged = _merge(merged, {k: v for k, v in extra.items() if k not in ("name", "capabilities")})
        if isinstance(extra.get("capabilities"), list):
            for cid in extra["capabilities"]:
                if cid not in caps_list:
                    caps_list.append(str(cid))

    clean_name = name.strip().lower()
    desc = merged.get("description") if (extra and "description" in extra) else (
        f"Composed profile ({base_name}" + (f" + presets: {', '.join(normalized_presets)}" if normalized_presets else "") + ")."
    )
    merged["name"] = clean_name
    merged["extends"] = base_name
    merged["description"] = desc
    merged["capabilities"] = caps_list

    if save:
        delta_extra: Dict[str, Any] = {}
        for k, v in merged.items():
            if k in ("name", "extends", "description", "capabilities", "_overlay"):
                continue
            if json.dumps(v, sort_keys=True) != json.dumps(base_prof.get(k), sort_keys=True):
                delta_extra[k] = v
        save_profile(clean_name, base_name, caps_list, description=desc, extra=delta_extra, overwrite=overwrite, fmt=fmt)
    return merged


def capabilities_by_harness() -> Dict[str, List[Dict[str, Any]]]:
    """Group all built-in capabilities under the 8 target harness origins."""
    from .caps import load_builtin
    caps = load_builtin()
    preset_by_harness = {
        "Pi": set(HARNESS_PRESETS["pi"]) | {"extensions", "mcp"},
        "Oh My Pi": set(HARNESS_PRESETS["omp"]),
        "OpenClaw": set(HARNESS_PRESETS["openclaw"]),
        "OpenCode": set(HARNESS_PRESETS["opencode"]),
        "Hermes": set(HARNESS_PRESETS["hermes"]),
        "Temporal": set(HARNESS_PRESETS["temporal"]),
        "Daytona": set(HARNESS_PRESETS["daytona"]),
        "Langfuse": set(HARNESS_PRESETS["langfuse"]),
    }

    def _matches_harness(harness: str, inspired_by: str) -> bool:
        text = inspired_by or ""
        if harness == "Pi":
            # Avoid false match on "Oh My Pi" unless standalone "Pi" appears.
            tokens = [t.strip().lower() for t in re.split(r"[,;/]+", text)]
            return any(t == "pi" or t.startswith("pi ") for t in tokens)
        return harness.lower() in text.lower()

    grouped: Dict[str, List[Dict[str, Any]]] = {h: [] for h in HARNESS_ORDER}
    for harness in HARNESS_ORDER:
        entries: List[Dict[str, Any]] = []
        for cid, cap in sorted(caps.items()):
            if cid in preset_by_harness[harness] or _matches_harness(harness, cap.inspired_by):
                entries.append({
                    "id": cap.id,
                    "title": cap.title,
                    "description": cap.description,
                    "group": cap.group,
                    "inspired_by": cap.inspired_by,
                })
        grouped[harness] = entries
    return grouped
