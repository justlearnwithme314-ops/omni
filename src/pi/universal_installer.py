"""Universal plugin, marketplace, and skill installer across harnesses.

Auto-detects and installs packages/plugins/skills from:
  - Claude Code plugins (`.claude-plugin/plugin.json`) & marketplaces (`.claude-plugin/marketplace.json`)
  - OpenCode plugins & config bundles (`opencode.json[c]`, `.opencode/`, `@opencode-ai/plugin` JS/TS hooks)
  - OpenClaw plugins (`openclaw.plugin.json`, `package.json` `"openclaw"`)
  - Hermes plugins (`plugin.yaml` / `manifest.json` + Python `register(ctx)`)
  - Standalone or multi-skill repositories (`SKILL.md` / `skills/*/SKILL.md`)
  - Pi / Oh My Pi packages (`package.json` `"pi"`/`"omp"` or `extensions/`/`prompts/`/`themes/`)

Supports `npm:<pkg>[@ver]`, `git:<url>[@ref]`, `https://...`, `github:owner/repo[@ref][/subpath]`,
`owner/repo[/subpath]` shorthand, and local paths.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import packages as pkg_mod
from . import resources as res

UNIVERSAL_KINDS = (
    "auto",
    "pi",
    "claude-plugin",
    "claude-marketplace",
    "opencode-plugin",
    "openclaw-plugin",
    "hermes-plugin",
    "skill",
)

_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class UniversalInstallError(Exception):
    """Raised when a universal plugin, marketplace, or skill install fails."""


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _safe_copytree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))


def _slug(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(name or "").strip()).strip("-.").lower()
    return cleaned or "item"


def _skill_slug(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", str(name or "").strip().lower()).strip("-")
    return cleaned[:64] or "custom-skill"


def _parse_github_spec(raw: str) -> Optional[Tuple[str, Optional[str], str]]:
    """Parse `github:owner/repo[@ref][/subpath]` or `owner/repo[@ref][/subpath]`.

    Returns `(git_url, ref, subpath)` or None if not GitHub shorthand.
    """
    s = raw.strip()
    if s.startswith(("npm:", "git:", "git@", "http://", "https://", "ssh://", ".", "/", "~")):
        return None
    if re.match(r"^[A-Za-z]:[\\/]", s):
        return None
    if s.startswith("github:"):
        body = s[7:].strip("/")
    elif "/" in s and not Path(s).exists():
        body = s.strip("/")
    else:
        return None
    parts = [p for p in body.split("/") if p]
    if len(parts) < 2:
        return None
    owner = parts[0]
    repo_part = parts[1]
    ref: Optional[str] = None
    if "@" in repo_part:
        repo_part, ref = repo_part.split("@", 1)
    subpath = "/".join(parts[2:])
    if subpath and "@" in subpath and ref is None and not parts[2:]:
        subpath, ref = subpath.split("@", 1)
    if not owner or not repo_part:
        return None
    return f"https://github.com/{owner}/{repo_part}.git", ref, subpath


def _materialize_source(raw_spec: str, agent_dir: Path, cwd: str, *, local: bool = False) -> Tuple[Path, Optional[Path], pkg_mod.Source]:
    """Return `(resolved_dir_or_file, cleanup_tmp_dir, Source)` for any supported spec."""
    gh = _parse_github_spec(raw_spec)
    if gh is not None:
        git_url, ref, subpath = gh
        spec_for_src = f"{git_url}@{ref}" if ref else git_url
        src = pkg_mod.parse_source(spec_for_src, cwd)
        tmp = Path(tempfile.mkdtemp(prefix="omni-univ-"))
        clone_dir = tmp / "repo"
        try:
            cmd = ["git", "clone", "--depth", "1"]
            if ref:
                cmd += ["--branch", ref]
            cmd += [git_url, str(clone_dir)]
            exe = shutil.which("git")
            if not exe:
                raise UniversalInstallError("git was not found on PATH")
            r = subprocess.run([exe] + cmd[1:], capture_output=True, text=True)
            if r.returncode != 0:
                raise UniversalInstallError((r.stderr or r.stdout or "git clone failed").strip()[-1000:])
            target = (clone_dir / subpath).resolve() if subpath else clone_dir.resolve()
            if not target.exists():
                raise UniversalInstallError(f"subpath not found in repository: {subpath}")
            return target, tmp, src
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    src = pkg_mod.parse_source(raw_spec, cwd)
    if src.kind == "local":
        p = Path(src.path)
        if not p.exists():
            raise UniversalInstallError(f"local path not found: {p}")
        return p.resolve(), None, src

    if src.kind == "npm":
        tmp = Path(tempfile.mkdtemp(prefix="omni-univ-npm-"))
        try:
            (tmp / "package.json").write_text('{"name":"omni-stage","private":true}', encoding="utf-8")
            npm_exe = shutil.which("npm")
            if not npm_exe:
                raise UniversalInstallError("npm was not found on PATH")
            r = subprocess.run([npm_exe, "install", src.spec, "--legacy-peer-deps", "--no-audit", "--no-fund", "--omit=dev"],
                               cwd=str(tmp), capture_output=True, text=True)
            if r.returncode != 0:
                raise UniversalInstallError((r.stderr or r.stdout or "npm install failed").strip()[-1000:])
            pkg_root = tmp / "node_modules" / Path(*src.name.split("/"))
            if not pkg_root.exists():
                raise UniversalInstallError(f"npm package installed without directory: {pkg_root}")
            return pkg_root.resolve(), tmp, src
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    # git URL
    tmp = Path(tempfile.mkdtemp(prefix="omni-univ-git-"))
    clone_dir = tmp / "repo"
    try:
        git_exe = shutil.which("git")
        if not git_exe:
            raise UniversalInstallError("git was not found on PATH")
        r = subprocess.run([git_exe, "clone", src.url, str(clone_dir)], capture_output=True, text=True)
        if r.returncode != 0:
            raise UniversalInstallError((r.stderr or r.stdout or "git clone failed").strip()[-1000:])
        if src.ref:
            rc = subprocess.run([git_exe, "checkout", "--force", src.ref], cwd=str(clone_dir), capture_output=True, text=True)
            if rc.returncode != 0:
                raise UniversalInstallError((rc.stderr or rc.stdout or f"checkout {src.ref} failed").strip())
        return clone_dir.resolve(), tmp, src
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _looks_like_opencode_js(path: Path) -> bool:
    candidates = [path] if path.is_file() else [
        path / n for n in ("index.ts", "index.js", "index.mjs", "plugin.ts", "plugin.js", "plugin.mjs")
    ]
    for f in candidates:
        if not f.is_file() or f.suffix.lower() not in (".js", ".mjs", ".ts"):
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")[:8000]
        except OSError:
            continue
        if "@opencode-ai/plugin" in txt or "tool.execute.before" in txt or "chat.message" in txt or "experimental.chat.system.transform" in txt:
            return True
    return False


def detect_package_kind(path: Path) -> str:
    """Detect whether `path` is a Claude marketplace/plugin, OpenCode plugin, OpenClaw plugin, Hermes plugin, skill, or Pi package."""
    p = Path(path)
    if p.is_file():
        if p.name == "SKILL.md":
            return "skill"
        if _looks_like_opencode_js(p):
            return "opencode-plugin"
        return "pi"

    if (p / ".claude-plugin" / "marketplace.json").is_file():
        return "claude-marketplace"
    if (p / ".claude-plugin" / "plugin.json").is_file():
        return "claude-plugin"
    if (p / "openclaw.plugin.json").is_file():
        return "openclaw-plugin"

    pkg_data = _read_json(p / "package.json") if (p / "package.json").is_file() else {}
    if isinstance(pkg_data.get("pi"), dict) or isinstance(pkg_data.get("omp"), dict):
        return "pi"
    if isinstance(pkg_data.get("openclaw"), dict):
        return "openclaw-plugin"
    if isinstance(pkg_data.get("opencode"), dict):
        return "opencode-plugin"

    if (p / "plugin.yaml").is_file() or ((p / "manifest.json").is_file() and (p / "__init__.py").is_file()):
        return "hermes-plugin"

    if any((p / n).is_file() for n in ("opencode.json", "opencode.jsonc")) or (p / ".opencode").is_dir() or _looks_like_opencode_js(p):
        return "opencode-plugin"

    if (p / "SKILL.md").is_file():
        return "skill"

    # Pi conventional folders take priority over bare skills if extensions/prompts/themes exist
    if any((p / sub).is_dir() for sub in ("extensions", "prompts", "themes")):
        return "pi"

    # Skill collection repo (`skills/*/SKILL.md` or `<subdir>/SKILL.md`)
    if _find_skill_dirs(p):
        return "skill"

    return "pi"


def _find_skill_dirs(root: Path) -> List[Path]:
    root = Path(root)
    if root.is_file() and root.name == "SKILL.md":
        return [root.parent]
    if (root / "SKILL.md").is_file():
        return [root]
    found: List[Path] = []
    seen = set()
    for dp, dn, fn in os.walk(root):
        dn[:] = sorted(d for d in dn if d not in (".git", "node_modules", "__pycache__", ".venv"))
        if "SKILL.md" in fn:
            resolved = Path(dp).resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(Path(dp))
            dn[:] = []
    return found


def _validate_and_load_skill_meta(skill_dir: Path) -> Dict[str, Any]:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise UniversalInstallError(f"missing SKILL.md in {skill_dir}")
    fm, body = res.parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
    raw_name = str(fm.get("name") or skill_dir.name).strip()
    name = _skill_slug(raw_name)
    desc = str(fm.get("description") or "").strip()
    if not desc:
        first_line = next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
        desc = first_line[:240] or f"Skill installed from {skill_dir.name}"
    return {"name": name, "description": desc[:1024], "valid_name": bool(_SKILL_NAME_RE.match(raw_name))}


def _install_claude_plugin_dir(source_dir: Path, agent_dir: Path, cwd: str, *, local: bool, name_override: str = "") -> Dict[str, Any]:
    manifest = _read_json(source_dir / ".claude-plugin" / "plugin.json")
    name = _slug(name_override or str(manifest.get("name") or source_dir.name))
    dest_root = (Path(cwd) / ".omni" / "plugins") if local else (Path(agent_dir) / "plugins")
    dest = dest_root / name
    _safe_copytree(source_dir, dest)
    counts = {
        "commands": sum(1 for _ in (dest / "commands").rglob("*.md")) if (dest / "commands").is_dir() else 0,
        "agents": len(list((dest / "agents").glob("*.md"))) if (dest / "agents").is_dir() else 0,
        "skills": len(_find_skill_dirs(dest / "skills")) if (dest / "skills").is_dir() else 0,
        "hooks": int((dest / "hooks" / "hooks.json").is_file()),
        "mcp": int((dest / ".mcp.json").is_file()),
    }
    return {"kind": "claude-plugin", "name": name, "path": str(dest), "counts": counts, "version": str(manifest.get("version") or "")}


def _install_claude_marketplace(source_dir: Path, raw_spec: str, agent_dir: Path, cwd: str, *, local: bool, plugin_name: Optional[str]) -> Dict[str, Any]:
    mfile = source_dir / ".claude-plugin" / "marketplace.json"
    mdata = _read_json(mfile)
    mname = _slug(str(mdata.get("name") or source_dir.name))
    store_root = Path(agent_dir) / "marketplaces" / mname
    if source_dir.resolve() != store_root.resolve():
        _safe_copytree(source_dir, store_root)
    reg_path = Path(agent_dir) / "marketplaces.json"
    reg = _read_json(reg_path)
    entries = reg.setdefault("marketplaces", {})
    plugins_list = mdata.get("plugins") or []
    entries[mname] = {
        "name": mname,
        "source": raw_spec,
        "path": str(store_root),
        "plugins": [
            {"name": p.get("name"), "source": p.get("source"), "description": p.get("description", "")}
            for p in plugins_list if isinstance(p, dict) and p.get("name")
        ] if isinstance(plugins_list, list) else [],
    }
    _write_json(reg_path, reg)

    installed_plugins: List[Dict[str, Any]] = []
    if plugin_name:
        target_entry = None
        if isinstance(plugins_list, list):
            for p in plugins_list:
                if isinstance(p, dict) and str(p.get("name") or "").lower() == plugin_name.lower():
                    target_entry = p
                    break
        if target_entry is None:
            raise UniversalInstallError(f"plugin '{plugin_name}' not found in marketplace '{mname}'")
        psrc = target_entry.get("source")
        if isinstance(psrc, str) and not psrc.startswith(("http://", "https://", "git:", "npm:")):
            cand = (store_root / psrc).resolve()
            if not cand.is_dir():
                raise UniversalInstallError(f"marketplace plugin path missing: {cand}")
            installed_plugins.append(_install_claude_plugin_dir(cand, agent_dir, cwd, local=local, name_override=str(target_entry.get("name") or plugin_name)))
        elif isinstance(psrc, dict) and psrc.get("url"):
            sub_res = install_universal(str(psrc["url"]), agent_dir, cwd, local=local, kind="claude-plugin")
            installed_plugins.append(sub_res)
        elif isinstance(psrc, str):
            sub_res = install_universal(psrc, agent_dir, cwd, local=local, kind="claude-plugin")
            installed_plugins.append(sub_res)

    return {
        "kind": "claude-marketplace",
        "name": mname,
        "path": str(store_root),
        "registry": str(reg_path),
        "available_plugins": [p["name"] for p in entries[mname]["plugins"]],
        "installed_plugins": installed_plugins,
    }


def _install_opencode_plugin(source_dir: Path, raw_spec: str, agent_dir: Path, cwd: str, *, local: bool) -> Dict[str, Any]:
    if source_dir.is_file():
        name = _slug(source_dir.stem)
        dest_dir = ((Path(cwd) / ".opencode" / "plugins") if local else (Path(agent_dir) / "opencode-plugins"))
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / source_dir.name
        shutil.copy2(source_dir, dest)
        entry_file = dest
        skills_copied: List[str] = []
    else:
        pkg = _read_json(source_dir / "package.json")
        oc_cfg = _read_json(source_dir / "opencode.json")
        name = _slug(str(pkg.get("name") or oc_cfg.get("name") or source_dir.name).split("/")[-1])
        dest = ((Path(cwd) / ".opencode" / "plugins") if local else (Path(agent_dir) / "opencode-plugins")) / name
        _safe_copytree(source_dir, dest)
        entry_file = next(
            (dest / c for c in ("index.ts", "index.js", "index.mjs", "plugin.ts", "plugin.js", "plugin.mjs",
                                  ".opencode/plugins/index.ts", ".opencode/plugins/index.js") if (dest / c).is_file()),
            None,
        )
        skills_copied = []
        for sdir in (dest / ".opencode" / "skills", dest / "skills"):
            if sdir.is_dir():
                for sk in _find_skill_dirs(sdir):
                    sk_meta = _validate_and_load_skill_meta(sk)
                    s_target = ((Path(cwd) / ".opencode" / "skills") if local else (Path(agent_dir) / "skills")) / sk_meta["name"]
                    _safe_copytree(sk, s_target)
                    skills_copied.append(sk_meta["name"])

    reg_path = (Path(cwd) / ".opencode" / "omni-plugins.json") if local else (Path(agent_dir) / "opencode-plugins.json")
    reg = _read_json(reg_path)
    items = reg.setdefault("plugins", {})
    items[name] = {
        "name": name,
        "source": raw_spec,
        "path": str(dest),
        "entry": str(entry_file) if entry_file else "",
        "skills": skills_copied,
    }
    _write_json(reg_path, reg)
    return {
        "kind": "opencode-plugin",
        "name": name,
        "path": str(dest),
        "entry": str(entry_file) if entry_file else "",
        "skills": skills_copied,
        "registry": str(reg_path),
    }


def _install_openclaw_plugin(source_dir: Path, agent_dir: Path, cwd: str, *, local: bool) -> Dict[str, Any]:
    manifest = _read_json(source_dir / "openclaw.plugin.json")
    pkg = _read_json(source_dir / "package.json")
    name = _slug(str(manifest.get("id") or manifest.get("name") or pkg.get("name") or source_dir.name).split("/")[-1])
    dest = ((Path(cwd) / ".openclaw" / "extensions") if local else (Path(agent_dir) / "openclaw-plugins")) / name
    _safe_copytree(source_dir, dest)
    return {"kind": "openclaw-plugin", "name": name, "path": str(dest), "id": str(manifest.get("id") or name)}


def _install_hermes_plugin(source_dir: Path, agent_dir: Path, cwd: str, *, local: bool) -> Dict[str, Any]:
    name = _slug(source_dir.name)
    yaml_path = source_dir / "plugin.yaml"
    if yaml_path.is_file():
        for ln in yaml_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.strip().startswith("name:"):
                name = _slug(ln.split(":", 1)[1].strip().strip("'\""))
                break
    elif (source_dir / "manifest.json").is_file():
        m = _read_json(source_dir / "manifest.json")
        if m.get("name"):
            name = _slug(str(m["name"]))
    dest = ((Path(cwd) / ".omni" / "hermes-plugins") if local else (Path(agent_dir) / "hermes-plugins")) / name
    _safe_copytree(source_dir, dest)
    return {"kind": "hermes-plugin", "name": name, "path": str(dest)}


def _install_skills(source_path: Path, agent_dir: Path, cwd: str, *, local: bool) -> Dict[str, Any]:
    skill_dirs = _find_skill_dirs(source_path)
    if not skill_dirs:
        raise UniversalInstallError(f"no SKILL.md found in {source_path}")
    dest_base = (Path(cwd) / ".pi" / "skills") if local else (Path(agent_dir) / "skills")
    installed: List[Dict[str, str]] = []
    for sdir in skill_dirs:
        meta = _validate_and_load_skill_meta(sdir)
        dst = dest_base / meta["name"]
        _safe_copytree(sdir, dst)
        installed.append({"name": meta["name"], "path": str(dst), "description": meta["description"]})
    return {"kind": "skill", "skills": installed, "name": installed[0]["name"], "path": str(dest_base)}


def install_universal(
    raw_spec: str,
    agent_dir: Path,
    cwd: str,
    *,
    local: bool = False,
    kind: str = "auto",
    plugin_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Install any plugin, marketplace, skill, or Pi package into Omni."""
    agent_dir = Path(agent_dir)
    norm_kind = str(kind or "auto").strip().lower()
    if norm_kind not in UNIVERSAL_KINDS:
        raise UniversalInstallError(f"unknown kind '{kind}'. Supported: {', '.join(UNIVERSAL_KINDS)}")

    # Support `plugin-name@marketplace-name` when marketplace is already registered
    if "@" in raw_spec and not raw_spec.startswith(("npm:", "git:", "git@", "http://", "https://")) and "/" not in raw_spec and not Path(raw_spec).exists():
        pname, _, mname = raw_spec.partition("@")
        reg = _read_json(agent_dir / "marketplaces.json").get("marketplaces") or {}
        if mname in reg and Path(reg[mname].get("path") or "").is_dir():
            return _install_claude_marketplace(Path(reg[mname]["path"]), reg[mname].get("source") or mname, agent_dir, cwd, local=local, plugin_name=pname)

    resolved, cleanup, src = _materialize_source(raw_spec, agent_dir, cwd, local=local)
    try:
        detected = norm_kind if norm_kind != "auto" else detect_package_kind(resolved)
        if detected == "pi":
            root = pkg_mod.install_root(agent_dir, cwd, local)
            dest = pkg_mod.install_source(src, root)
            settings_path = pkg_mod.add_to_settings(agent_dir, cwd, src, local)
            res_map = pkg_mod.package_resources(dest)
            return {
                "kind": "pi",
                "name": src.identity,
                "path": str(dest),
                "settings": str(settings_path),
                "resources": {k: len(v) for k, v in res_map.items()},
            }
        if detected == "claude-marketplace":
            return _install_claude_marketplace(resolved, raw_spec, agent_dir, cwd, local=local, plugin_name=plugin_name)
        if detected == "claude-plugin":
            return _install_claude_plugin_dir(resolved, agent_dir, cwd, local=local, name_override=plugin_name or "")
        if detected == "opencode-plugin":
            return _install_opencode_plugin(resolved, raw_spec, agent_dir, cwd, local=local)
        if detected == "openclaw-plugin":
            return _install_openclaw_plugin(resolved, agent_dir, cwd, local=local)
        if detected == "hermes-plugin":
            return _install_hermes_plugin(resolved, agent_dir, cwd, local=local)
        if detected == "skill":
            return _install_skills(resolved, agent_dir, cwd, local=local)
        raise UniversalInstallError(f"unsupported package kind: {detected}")
    finally:
        if cleanup is not None:
            shutil.rmtree(cleanup, ignore_errors=True)


def list_installed_universal(agent_dir: Path, cwd: str) -> Dict[str, Any]:
    """Return unified inventory of installed Pi packages, plugins across harnesses, marketplaces, and skills."""
    agent_dir = Path(agent_dir)
    cwd_p = Path(cwd)
    pi_pkgs = [
        {"source": c.source.raw, "scope": c.scope, "path": str(c.dir), "installed": c.dir.exists()}
        for c in pkg_mod.configured_packages(agent_dir, cwd, True)
    ]

    claude_plugins: List[Dict[str, Any]] = []
    for scope, root in (("user", agent_dir / "plugins"), ("project", cwd_p / ".omni" / "plugins")):
        if root.is_dir():
            for d in sorted(p for p in root.iterdir() if p.is_dir()):
                if (d / ".claude-plugin" / "plugin.json").is_file():
                    m = _read_json(d / ".claude-plugin" / "plugin.json")
                    claude_plugins.append({"name": m.get("name") or d.name, "scope": scope, "path": str(d), "version": m.get("version", "")})

    openclaw_plugins: List[Dict[str, Any]] = []
    for scope, root in (("user", agent_dir / "openclaw-plugins"), ("project", cwd_p / ".openclaw" / "extensions")):
        if root.is_dir():
            for d in sorted(p for p in root.iterdir() if p.is_dir()):
                if (d / "openclaw.plugin.json").is_file() or (d / "package.json").is_file():
                    openclaw_plugins.append({"name": d.name, "scope": scope, "path": str(d)})

    hermes_plugins: List[Dict[str, Any]] = []
    for scope, root in (("user", agent_dir / "hermes-plugins"), ("project", cwd_p / ".omni" / "hermes-plugins")):
        if root.is_dir():
            for d in sorted(p for p in root.iterdir() if p.is_dir()):
                if (d / "plugin.yaml").is_file() or (d / "manifest.json").is_file():
                    hermes_plugins.append({"name": d.name, "scope": scope, "path": str(d)})

    opencode_plugins: List[Dict[str, Any]] = []
    for scope, reg_file in (("user", agent_dir / "opencode-plugins.json"), ("project", cwd_p / ".opencode" / "omni-plugins.json")):
        reg = _read_json(reg_file).get("plugins") or {}
        if isinstance(reg, dict):
            for name, info in sorted(reg.items()):
                opencode_plugins.append({"name": name, "scope": scope, **(info if isinstance(info, dict) else {})})

    skills: List[Dict[str, Any]] = []
    for scope, root in (("user", agent_dir / "skills"), ("project", cwd_p / ".pi" / "skills")):
        if root.is_dir():
            for sdir in _find_skill_dirs(root):
                meta = _validate_and_load_skill_meta(sdir)
                skills.append({"name": meta["name"], "scope": scope, "path": str(sdir), "description": meta["description"]})

    marketplaces = _read_json(agent_dir / "marketplaces.json").get("marketplaces") or {}
    return {
        "pi_packages": pi_pkgs,
        "claude_plugins": claude_plugins,
        "claude_marketplaces": marketplaces,
        "opencode_plugins": opencode_plugins,
        "openclaw_plugins": openclaw_plugins,
        "hermes_plugins": hermes_plugins,
        "skills": skills,
    }


def remove_universal(name_or_spec: str, agent_dir: Path, cwd: str, *, kind: str = "auto", local: bool = False) -> Dict[str, Any]:
    """Remove an installed plugin, marketplace, skill, or Pi package."""
    agent_dir = Path(agent_dir)
    cwd_p = Path(cwd)
    slug = _slug(name_or_spec)
    skill_slug = _skill_slug(name_or_spec)
    removed: List[Dict[str, str]] = []

    candidates: List[Tuple[str, Path]] = []
    if kind in ("auto", "claude-plugin"):
        candidates.append(("claude-plugin", (cwd_p / ".omni" / "plugins" / slug) if local else (agent_dir / "plugins" / slug)))
    if kind in ("auto", "openclaw-plugin"):
        candidates.append(("openclaw-plugin", (cwd_p / ".openclaw" / "extensions" / slug) if local else (agent_dir / "openclaw-plugins" / slug)))
    if kind in ("auto", "hermes-plugin"):
        candidates.append(("hermes-plugin", (cwd_p / ".omni" / "hermes-plugins" / slug) if local else (agent_dir / "hermes-plugins" / slug)))
    if kind in ("auto", "skill"):
        candidates.append(("skill", (cwd_p / ".pi" / "skills" / skill_slug) if local else (agent_dir / "skills" / skill_slug)))

    for k, target in candidates:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            removed.append({"kind": k, "name": target.name, "path": str(target)})

    if kind in ("auto", "opencode-plugin"):
        reg_file = (cwd_p / ".opencode" / "omni-plugins.json") if local else (agent_dir / "opencode-plugins.json")
        reg = _read_json(reg_file)
        plugins_map = reg.get("plugins") or {}
        if slug in plugins_map:
            entry = plugins_map.pop(slug)
            _write_json(reg_file, reg)
            p = Path(entry.get("path") or "")
            if p.exists():
                if p.is_file():
                    p.unlink(missing_ok=True)
                else:
                    shutil.rmtree(p, ignore_errors=True)
            removed.append({"kind": "opencode-plugin", "name": slug, "path": str(p)})

    if kind in ("auto", "claude-marketplace"):
        reg_file = agent_dir / "marketplaces.json"
        reg = _read_json(reg_file)
        m_map = reg.get("marketplaces") or {}
        if slug in m_map:
            entry = m_map.pop(slug)
            _write_json(reg_file, reg)
            mp = Path(entry.get("path") or "")
            if mp.is_dir():
                shutil.rmtree(mp, ignore_errors=True)
            removed.append({"kind": "claude-marketplace", "name": slug, "path": str(mp)})

    if kind in ("auto", "pi") and not removed:
        if pkg_mod.remove_from_settings(agent_dir, cwd, name_or_spec, local):
            removed.append({"kind": "pi", "name": name_or_spec, "path": "settings.json"})

    return {"removed": removed, "ok": bool(removed)}


def _extract_flag(argv: List[str], flag: str, takes_value: bool = True) -> Tuple[Optional[Any], List[str]]:
    if flag not in argv:
        return (None if takes_value else False), argv
    out = list(argv)
    idx = out.index(flag)
    if not takes_value:
        del out[idx]
        return True, out
    if idx + 1 >= len(out):
        raise UniversalInstallError(f"{flag} needs a value")
    val = out[idx + 1]
    del out[idx:idx + 2]
    return val, out


def marketplace_cli(argv: List[str], agent_dir: Optional[Path] = None, cwd: Optional[str] = None) -> int:
    agent = Path(agent_dir) if agent_dir else res.agent_dir()
    workdir = cwd or os.getcwd()
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: omni plugin marketplace add <url-or-path>\n"
              "       omni plugin marketplace list [--json]\n"
              "       omni plugin marketplace remove <name>")
        return 0
    sub, rest = argv[0], argv[1:]
    if sub == "list":
        reg = _read_json(agent / "marketplaces.json").get("marketplaces") or {}
        if "--json" in rest:
            print(json.dumps(reg, indent=2))
        elif not reg:
            print("No marketplaces registered.")
        else:
            for name, info in sorted(reg.items()):
                print(f"  {name:<24} {len(info.get('plugins') or [])} plugin(s)  {info.get('source', '')}")
        return 0
    if sub == "add" and rest:
        try:
            r = install_universal(rest[0], agent, workdir, kind="claude-marketplace")
            print(f"✓ added marketplace {r['name']} ({len(r.get('available_plugins') or [])} plugin(s))")
            return 0
        except UniversalInstallError as e:
            print(f"✗ {e}")
            return 1
    if sub in ("remove", "rm") and rest:
        r = remove_universal(rest[0], agent, workdir, kind="claude-marketplace")
        print(f"{'✓ removed' if r['ok'] else '· not found:'} {rest[0]}")
        return 0 if r["ok"] else 1
    print("usage: omni plugin marketplace <add|list|remove> ...")
    return 2


def plugin_cli(argv: List[str], agent_dir: Optional[Path] = None, cwd: Optional[str] = None) -> int:
    agent = Path(agent_dir) if agent_dir else res.agent_dir()
    workdir = cwd or os.getcwd()
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: omni plugin install <spec> [--kind auto|pi|claude-plugin|claude-marketplace|opencode-plugin|openclaw-plugin|hermes-plugin] [--name NAME] [-l|--local]\n"
              "       omni plugin list [--json]\n"
              "       omni plugin remove <name> [--kind auto|...] [-l|--local]\n"
              "       omni plugin marketplace <add|list|remove> ...")
        return 0
    sub, rest = argv[0], argv[1:]
    if sub == "marketplace":
        return marketplace_cli(rest, agent, workdir)
    if sub == "list":
        inv = list_installed_universal(agent, workdir)
        if "--json" in rest:
            print(json.dumps(inv, indent=2))
            return 0
        for section in ("pi_packages", "claude_plugins", "opencode_plugins", "openclaw_plugins", "hermes_plugins", "skills"):
            rows = inv.get(section) or []
            if rows:
                print(f"\n  [{section}]")
                for item in rows:
                    label = item.get("name") or item.get("source")
                    print(f"    {label:<28} {item.get('scope', ''):<8} {item.get('path', '')}")
        if not any(inv.values()):
            print("No plugins or skills installed.")
        return 0
    try:
        local, rest = _extract_flag(rest, "-l", takes_value=False)
        local2, rest = _extract_flag(rest, "--local", takes_value=False)
        is_local = bool(local or local2)
        kind_val, rest = _extract_flag(rest, "--kind", takes_value=True)
        pname_val, rest = _extract_flag(rest, "--name", takes_value=True)
    except UniversalInstallError as e:
        print(f"✗ {e}")
        return 2
    if sub == "install":
        if not rest:
            print("usage: omni plugin install <spec>")
            return 2
        try:
            r = install_universal(rest[0], agent, workdir, local=is_local, kind=kind_val or "auto", plugin_name=pname_val)
            print(f"✓ installed {r['kind']} '{r['name']}' -> {r['path']}")
            return 0
        except (UniversalInstallError, pkg_mod.PackageError) as e:
            print(f"✗ {e}")
            return 1
    if sub in ("remove", "uninstall", "rm"):
        if not rest:
            print("usage: omni plugin remove <name>")
            return 2
        r = remove_universal(rest[0], agent, workdir, kind=kind_val or "auto", local=is_local)
        if r["ok"]:
            for item in r["removed"]:
                print(f"✓ removed {item['kind']} '{item['name']}'")
            return 0
        print(f"· not found: {rest[0]}")
        return 1
    print(f"unknown plugin command: {sub}")
    return 2


def skill_cli(argv: List[str], agent_dir: Optional[Path] = None, cwd: Optional[str] = None) -> int:
    agent = Path(agent_dir) if agent_dir else res.agent_dir()
    workdir = cwd or os.getcwd()
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: omni skill install <spec> [-l|--local]\n"
              "       omni skill list [--json]\n"
              "       omni skill remove <name> [-l|--local]")
        return 0
    sub, rest = argv[0], argv[1:]
    if sub == "list":
        inv = list_installed_universal(agent, workdir)["skills"]
        if "--json" in rest:
            print(json.dumps(inv, indent=2))
            return 0
        if not inv:
            print("No installed user/project skills in <agent-dir>/skills.")
            return 0
        for sk in inv:
            print(f"  {sk['name']:<26} {sk['scope']:<8} {sk['description'][:64]}")
        return 0
    local = any(x in ("-l", "--local") for x in rest)
    targets = [x for x in rest if x not in ("-l", "--local")]
    if sub == "install" and targets:
        try:
            r = install_universal(targets[0], agent, workdir, local=local, kind="skill")
            for sk in r.get("skills") or []:
                print(f"✓ installed skill '{sk['name']}' -> {sk['path']}")
            return 0
        except UniversalInstallError as e:
            print(f"✗ {e}")
            return 1
    if sub in ("remove", "uninstall", "rm") and targets:
        r = remove_universal(targets[0], agent, workdir, kind="skill", local=local)
        print(f"{'✓ removed' if r['ok'] else '· not found:'} {targets[0]}")
        return 0 if r["ok"] else 1
    print("usage: omni skill <install|list|remove> ...")
    return 2
