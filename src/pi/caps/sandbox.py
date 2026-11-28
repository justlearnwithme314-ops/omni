"""`sandbox`: Daytona-grade isolated execution for Omni sessions.

Supports three backends via ``profile["sandbox"]["backend"]``:
- ``"local"`` (default): hardened Docker/Podman container per session with snapshots,
  persistent volumes, egress allowlist proxy, container-native FS/Git/Process/CodeInterpreter/LSP.
- ``"worktree"``: lightweight ``git worktree`` isolation on throw-away branches.
- ``"daytona"``: remote Daytona REST + Toolbox backend (or optional ``daytona`` SDK).

When ``isolate_fs: true`` is configured, ``read``, ``write``, ``edit``, ``grep``, ``find``,
and ``ls`` execute strictly inside the sandbox via ``SandboxFS`` instead of the host filesystem.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

from ..sandbox_backends import (
    DaytonaApiBackend,
    Image,
    LocalContainerBackend,
    NetworkPolicy,
    SandboxBackend,
    SandboxError,
    SandboxInfo,
    SnapshotRegistry,
    VolumeMount,
    VolumeService,
    WorktreeBackend,
    create_backend,
)
from ..tools.base import ToolDef, ToolError, check_abort, text_result
from ..tools.files import apply_edits, prepare_edit_arguments, unified_diff
from ..tools.truncate import DEFAULT_MAX_BYTES, GREP_MAX_LINE_LENGTH, format_size, truncate_head, truncate_line
from . import Capability

DEFAULT_IMAGE = "python:3.12-slim"
MAX_OUTPUT = 30_000
INSTALL = "no container runtime found (install Docker or Podman, or set OMNI_SANDBOX_RUNTIME)"


def runtime() -> Optional[List[str]]:
    custom = os.environ.get("OMNI_SANDBOX_RUNTIME")
    if custom:
        return [t.strip('"') for t in shlex.split(custom, posix=os.name != "nt")]
    for name in ("docker", "podman"):
        found = shutil.which(name)
        if found:
            return [found]
    return None


class Sandbox:
    """Session-scoped sandbox facade wrapping the configured ``SandboxBackend``."""

    def __init__(self, session: Any):
        self.session = session
        opt = session.profile.get("sandbox") if isinstance(session.profile.get("sandbox"), dict) else {}
        self.opt: Dict[str, Any] = dict(opt)
        self.backend_name = str(opt.get("backend") or "local").strip().lower()
        self.image = str(opt.get("image") or DEFAULT_IMAGE)
        self.network_cfg = opt.get("network_policy") if opt.get("network_policy") is not None else opt.get("network", False)
        if isinstance(self.network_cfg, dict):
            pol = NetworkPolicy.from_config(self.network_cfg)
            self.network = not pol.block_all or pol.has_allowlist()
        else:
            self.network = bool(self.network_cfg)
        self.mount = "ro" if opt.get("mount") == "ro" else "rw"
        self.memory, self.cpus = opt.get("memory"), opt.get("cpus")
        self.name = "omni-" + "".join(ch for ch in str(session.sessions.session_id) if ch.isalnum())[:16].lower()
        self.started = False
        self.info: Optional[SandboxInfo] = None
        self.backend: SandboxBackend = create_backend(
            self.backend_name,
            agent_dir=session.agent_dir,
            cwd=session.cwd,
            opt=self.opt,
            runtime_getter=runtime,
        )

    def _run(self, args: List[str], timeout: float, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
        rt = runtime()
        if rt is None:
            raise ToolError(INSTALL)
        return subprocess.run(
            rt + args, capture_output=True, text=True, timeout=timeout, input=stdin,
            encoding="utf-8", errors="replace",
        )

    def _create_config(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {
            "id": self.name,
            "name": self.name,
            "image": self.image,
            "cwd": self.session.cwd,
            "workdir": "/workspace" if self.backend_name != "worktree" else self.session.cwd,
            "mount": self.mount,
            "network": self.network_cfg,
            "memory": self.memory,
            "cpus": self.cpus,
            "disk": self.opt.get("disk"),
            "gpu": self.opt.get("gpu"),
            "pids_limit": self.opt.get("pids_limit", 256),
            "hardening": self.opt.get("hardening", True),
            "read_only": self.opt.get("read_only", False),
            "user": self.opt.get("user"),
            "env": self.opt.get("env") or {},
            "ports": self.opt.get("ports") or [],
            "volumes": self.opt.get("volumes") or [],
            "labels": self.opt.get("labels") or {},
            "snapshot": self.opt.get("snapshot"),
            "auto_stop_interval": self.opt.get("auto_stop_interval", 15.0),
            "auto_archive_interval": self.opt.get("auto_archive_interval"),
            "auto_delete_interval": self.opt.get("auto_delete_interval"),
            "ephemeral": self.opt.get("ephemeral", False),
            "target": self.opt.get("target"),
            "auto_start": True,
        }
        return cfg

    def ensure(self) -> None:
        if self.started and self.info is not None:
            return
        try:
            self.info = self.backend.create(self._create_config())
            if self.info.state != "running":
                self.info = self.backend.start(self.info.id)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        self.started = True

    def _sandbox_id(self) -> str:
        self.ensure()
        assert self.info is not None
        return self.info.id

    def exec(self, command: str, timeout: float = 120) -> Dict[str, Any]:
        sid = self._sandbox_id()
        try:
            res = self.backend.exec(sid, command, timeout=timeout)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        if res.timed_out:
            return {"code": None, "output": res.output or f"Command timed out after {timeout:.0f} seconds"}
        out = res.output or ""
        if len(out) > MAX_OUTPUT:
            out = f"[{len(out) - MAX_OUTPUT} earlier characters omitted]\n" + out[-MAX_OUTPUT:]
        return {"code": res.exit_code, "output": out}

    def destroy(self) -> None:
        if not self.started or self.info is None:
            self.started = False
            self.info = None
            return
        sid = self.info.id
        self.started = False
        self.info = None
        try:
            self.backend.delete(sid, force=True)
        except Exception:
            pass

    def fs(self):
        return self.backend.fs(self._sandbox_id())

    def git(self):
        return self.backend.git(self._sandbox_id())

    def process(self):
        return self.backend.process(self._sandbox_id())

    def code_interpreter(self):
        return self.backend.code_interpreter(self._sandbox_id())

    def lsp(self, language_id: str = "python", path_to_project: Optional[str] = None, command: Optional[List[str]] = None):
        return self.backend.lsp(self._sandbox_id(), language_id=language_id, path_to_project=path_to_project, command=command)

    def snapshot(self, name: str) -> str:
        name = name.strip() or f"omni-snapshot-{int(time.time())}"
        if not self.started or self.info is None:
            return "Nothing to snapshot yet: the sandbox starts with the first command."
        if isinstance(self.backend, LocalContainerBackend):
            try:
                self.backend.snapshot_commit(self.info.id, name)
            except Exception as e:
                return f"Snapshot failed: {str(e).replace('Snapshot failed: ', '')}"
            return (f"Saved the sandbox as image `{name}`. To start from it, set \"sandbox\": {{\"image\": \"{name}\"}} "
                    "in a profile.")
        if isinstance(self.backend, DaytonaApiBackend):
            try:
                self.backend.create_snapshot(name, self.image)
                return f"Saved remote Daytona snapshot `{name}`."
            except Exception as e:
                return f"Snapshot failed: {e}"
        if isinstance(self.backend, WorktreeBackend):
            committed = self.backend.commit(self.info.id, message=f"omni snapshot: {name}")
            return f"Saved worktree snapshot '{name}' (committed={committed}) on branch {self.info.branch}."
        return "Snapshot not supported on this backend."

    def describe(self) -> str:
        state = (self.info.state if self.info else "running") if self.started else "not started yet (starts with the first command)"
        if self.backend_name == "local":
            rt_str = " ".join(runtime() or ["(none)"])
            base = (f"Sandbox {self.name}: {state}\n  image {self.image} · network {'on' if self.network else 'off'} · "
                    f"project mounted {self.mount} at /workspace · runtime {rt_str}")
        elif self.backend_name == "worktree":
            branch = self.info.branch if self.info else "(pending)"
            base = f"Sandbox {self.name} (worktree): {state}\n  branch {branch} · path {self.info.worktree_path if self.info else self.session.cwd}"
        else:
            base = f"Sandbox {self.name} (daytona): {state}\n  image {self.image} · api {getattr(self.backend, 'api_url', '')}"
        return base


def sandbox_of(session: Any) -> Optional[Sandbox]:
    return getattr(session, "_sandbox", None)


# --------------------------------------------------------------------------- isolated file tools (`isolate_fs: true`)
def _isolated_fs_tools(session: Any, box: Sandbox) -> Dict[str, ToolDef]:
    """Wrap read/write/edit/grep/find/ls so every file operation runs inside ``SandboxFS``."""
    builtins = session.builtin_tools
    tools: Dict[str, ToolDef] = {}

    def _read_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path = p["path"]
        offset, limit = p.get("offset"), p.get("limit")
        try:
            text = box.fs().read_file(path)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        if text.startswith("\ufeff"):
            text = text[1:]
        text = text.replace("\r\n", "\n")
        all_lines = text.split("\n")
        if text.endswith("\n"):
            all_lines.pop()
        total = len(all_lines)
        start = max(0, int(offset) - 1) if offset else 0
        if start >= total and not (total == 0 and start == 0):
            raise ToolError(f"Offset {offset} is beyond end of file ({total} lines total)")
        end = total if limit is None else min(start + int(limit), total)
        tr = truncate_head("\n".join(all_lines[start:end]))
        start_disp = start + 1
        details = None
        if tr["firstLineExceedsLimit"]:
            size = format_size(len(all_lines[start].encode("utf-8")))
            out = (f"[Line {start_disp} is {size}, exceeds {format_size(DEFAULT_MAX_BYTES)} limit. "
                   f"Use bash: sed -n '{start_disp}p' {path} | head -c {DEFAULT_MAX_BYTES}]")
            details = {"truncation": tr}
        elif tr["truncated"]:
            end_disp = start_disp + tr["outputLines"] - 1
            out = tr["content"] + f"\n\n[Showing lines {start_disp}-{end_disp} of {total}. Use offset={end_disp + 1} to continue.]"
            details = {"truncation": tr}
        elif limit is not None and end < total:
            out = f"{tr['content']}\n\n[{total - end} more lines in file. Use offset={end + 1} to continue.]"
        else:
            out = tr["content"]
        return {"content": [{"type": "text", "text": out}], "details": details}

    def _write_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path, content = p["path"], p.get("content", "")
        try:
            box.fs().write_file(path, content)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        return text_result(f"Successfully wrote to {path}")

    def _edit_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        p = prepare_edit_arguments(p)
        path = p["path"]
        edits = p.get("edits") or []
        if not isinstance(edits, list) or not edits:
            raise ToolError("Edit tool input is invalid. edits must contain at least one replacement.")
        try:
            raw = box.fs().read_file(path)
        except SandboxError as exc:
            raise ToolError(f"Could not edit file: {path}. {exc}") from None
        bom = "\ufeff" if raw.startswith("\ufeff") else ""
        text = raw[len(bom):]
        crlf = "\r\n" in text
        base, new, first_line = apply_edits(text.replace("\r\n", "\n"), edits, path)
        diff = unified_diff(path, base, new)
        final = new.replace("\n", "\r\n") if crlf else new
        try:
            box.fs().write_file(path, bom + final)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        return {"content": [{"type": "text", "text": f"Successfully replaced {len(edits)} block(s) in {path}."}],
                "details": {"diff": diff, "firstChangedLine": first_line}}

    def _ls_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path = p.get("path") or "."
        limit = max(1, int(p.get("limit") or 500))
        try:
            items = box.fs().list_files(path)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        if not items:
            return text_result("(empty directory)")
        names = [str(it["name"]) + ("/" if it.get("is_dir") else "") for it in items]
        tr = truncate_head("\n".join(names[:limit]), max_lines=10 ** 9)
        out = tr["content"]
        details: Dict[str, Any] = {}
        if len(names) > limit:
            out += f"\n\n[{limit} entries limit reached. Use limit={limit * 2} for more]"
            details["entryLimitReached"] = limit
        return {"content": [{"type": "text", "text": out}], "details": details or None}

    def _find_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        pattern = p["pattern"]
        path = p.get("path") or "."
        limit = max(1, int(p.get("limit") or 1000))
        try:
            hits = box.fs().find_files(path, pattern)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        if not hits:
            return text_result("No files found matching pattern")
        limit_hit = len(hits) > limit
        tr = truncate_head("\n".join(sorted(hits[:limit])), max_lines=10 ** 9)
        out = tr["content"]
        details: Dict[str, Any] = {}
        if limit_hit:
            out += f"\n\n[{limit} results limit reached]"
            details["resultLimitReached"] = limit
        return {"content": [{"type": "text", "text": out}], "details": details or None}

    def _grep_exec(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        pattern = p["pattern"]
        path = p.get("path") or "."
        limit = max(1, int(p.get("limit") or 100))
        try:
            matches = box.fs().search_files(
                path, pattern,
                glob=p.get("glob"),
                ignore_case=bool(p.get("ignoreCase", False)),
                literal=bool(p.get("literal", False)),
            )
        except SandboxError as exc:
            raise ToolError(str(exc)) from None
        if not matches:
            return text_result("No matches found")
        limit_hit = len(matches) > limit
        rows = []
        lines_trunc = False
        for m in matches[:limit]:
            t, w = truncate_line(str(m.get("content", "")))
            lines_trunc = lines_trunc or w
            rows.append(f"{m.get('file')}:{m.get('line')}: {t}")
        tr = truncate_head("\n".join(rows), max_lines=10 ** 9)
        out = tr["content"]
        notices, details = [], {}
        if limit_hit:
            notices.append(f"{limit} matches limit reached. Use limit={limit * 2} for more, or refine pattern")
            details["matchLimitReached"] = limit
        if lines_trunc:
            notices.append(f"Some lines truncated to {GREP_MAX_LINE_LENGTH} chars. Use read tool to see full lines")
            details["linesTruncated"] = True
        if notices:
            out += f"\n\n[{'. '.join(notices)}]"
        return {"content": [{"type": "text", "text": out}], "details": details or None}

    specs = {
        "read": (_read_exec, True, None),
        "write": (_write_exec, False, None),
        "edit": (_edit_exec, False, prepare_edit_arguments),
        "ls": (_ls_exec, True, None),
        "find": (_find_exec, True, None),
        "grep": (_grep_exec, True, None),
    }
    for name, (fn, ro, prep) in specs.items():
        orig = builtins.get(name)
        tools[name] = ToolDef(
            name=name,
            label=name,
            description=(orig.description if orig else f"Sandboxed {name}") + " (isolated inside sandbox)",
            parameters=(orig.parameters if orig else {"type": "object", "properties": {}}),
            execute=fn,
            prompt_snippet=orig.prompt_snippet if orig else None,
            prompt_guidelines=list(orig.prompt_guidelines) if orig else [],
            prepare_arguments=prep,
            read_only=ro,
        )
    return tools


# --------------------------------------------------------------------------- `sandbox` management tool
def _make_management_tool(session: Any, box: Sandbox) -> ToolDef:
    def _target_id(p: Dict[str, Any]) -> str:
        sid = p.get("sandbox_id") or p.get("id")
        if sid:
            return str(sid)
        return box._sandbox_id()

    def execute(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        action = str(p.get("action") or "status").strip().lower()
        try:
            if action == "status":
                return text_result(box.describe(), box.info.to_dict() if box.info else {"started": box.started})

            if action == "create":
                cfg = {k: p[k] for k in (
                    "name", "image", "snapshot", "memory", "cpus", "cpu", "disk", "gpu", "volumes", "ports",
                    "labels", "env", "network_policy", "network", "auto_stop_interval",
                    "auto_archive_interval", "auto_delete_interval", "read_only", "hardening", "cwd"
                ) if k in p}
                cfg.setdefault("cwd", session.cwd)
                info = box.backend.create(cfg)
                return text_result(f"Created sandbox {info.id} ({info.name}) [{info.state}]", info.to_dict())

            if action == "list":
                items = box.backend.list(states=p.get("states"), labels=p.get("labels"))
                if not items:
                    return text_result("No sandboxes found.", {"sandboxes": []})
                lines = [f"{it.id} ({it.name}) · {it.backend} · {it.state} · {it.image}" for it in items]
                return text_result("\n".join(lines), {"sandboxes": [it.to_dict() for it in items]})

            if action in ("start", "stop", "pause", "unpause", "archive", "recover"):
                sid = _target_id(p)
                info = getattr(box.backend, action)(sid)
                if box.info and box.info.id == info.id:
                    box.info = info
                    box.started = info.state == "running"
                return text_result(f"Sandbox {info.id} is now {info.state}.", info.to_dict())

            if action == "fork":
                sid = _target_id(p)
                info = box.backend.fork(sid, new_name=p.get("name"), labels=p.get("labels"))
                return text_result(f"Forked sandbox {sid} -> {info.id} ({info.name})", info.to_dict())

            if action == "delete":
                sid = str(p.get("sandbox_id") or p.get("id") or (box.info.id if box.info else ""))
                if not sid:
                    return text_result("No active sandbox to delete.")
                ok = box.backend.delete(sid, force=bool(p.get("force", True)))
                if box.info and box.info.id == sid:
                    box.info = None
                    box.started = False
                return text_result(f"Deleted sandbox {sid}: {ok}", {"deleted": ok, "id": sid})

            if action == "resize":
                sid = _target_id(p)
                res = {k: p[k] for k in ("cpu", "cpus", "memory", "disk", "gpu") if k in p}
                info = box.backend.resize(sid, res)
                return text_result(f"Resized sandbox {info.id}: {info.resources}", info.to_dict())

            if action == "snapshot":
                sub = str(p.get("subaction") or ("create" if p.get("name") else "list")).lower()
                reg = SnapshotRegistry(session.agent_dir)
                if sub == "list":
                    snaps = reg.list()
                    lines = [f"{s.name} ({s.id}) · {s.state} · {s.image}" for s in snaps] or ["(no snapshots)"]
                    return text_result("\n".join(lines), {"snapshots": [s.to_dict() for s in snaps]})
                if sub == "create":
                    nm = str(p.get("name") or f"omni-snapshot-{int(time.time())}")
                    if p.get("image"):
                        rec = reg.create(nm, p["image"], cpu=p.get("cpu"), memory=p.get("memory"), disk=p.get("disk"), gpu=p.get("gpu"))
                        return text_result(f"Created snapshot '{rec.name}' -> {rec.image}", rec.to_dict())
                    return text_result(box.snapshot(nm))
                if sub == "activate":
                    rec = reg.activate(str(p["name"]))
                    return text_result(f"Activated snapshot '{rec.name}'", rec.to_dict())
                if sub == "delete":
                    ok = reg.delete(str(p["name"]))
                    return text_result(f"Deleted snapshot '{p.get('name')}': {ok}", {"deleted": ok})
                raise ToolError(f"Unknown snapshot subaction: {sub}")

            if action == "volume":
                sub = str(p.get("subaction") or "list").lower()
                vols = VolumeService(session.agent_dir)
                if sub == "list":
                    items = vols.list()
                    lines = [f"{v.name} ({v.id}) -> {v.host_path}" for v in items] or ["(no volumes)"]
                    return text_result("\n".join(lines), {"volumes": [v.to_dict() for v in items]})
                if sub == "create":
                    rec = vols.create(str(p["name"]), host_path=p.get("host_path"))
                    return text_result(f"Created volume '{rec.name}' ({rec.id}) at {rec.host_path}", rec.to_dict())
                if sub == "get":
                    rec = vols.get(str(p["name"]))
                    if rec is None:
                        raise ToolError(f"Volume '{p.get('name')}' not found")
                    return text_result(f"{rec.name} ({rec.id}) -> {rec.host_path}", rec.to_dict())
                if sub == "delete":
                    ok = vols.delete(str(p["name"]), remove_data=bool(p.get("remove_data", False)))
                    return text_result(f"Deleted volume '{p.get('name')}': {ok}", {"deleted": ok})
                raise ToolError(f"Unknown volume subaction: {sub}")

            if action == "preview":
                sid = _target_id(p)
                port = int(p.get("port") or 8000)
                sub = str(p.get("subaction") or "get").lower()
                if sub == "signed" and isinstance(box.backend, DaytonaApiBackend):
                    res = box.backend.create_signed_preview_url(sid, port, int(p.get("expires_in_seconds") or 3600))
                elif sub == "expire" and isinstance(box.backend, DaytonaApiBackend):
                    res = box.backend.expire_signed_preview_url(sid, port, str(p["token"]))
                else:
                    res = box.backend.get_preview_link(sid, port)
                return text_result(json.dumps(res, indent=2), res)

            if action == "ssh":
                if not isinstance(box.backend, DaytonaApiBackend):
                    raise ToolError("SSH access links are only supported on the 'daytona' backend")
                sid = _target_id(p)
                sub = str(p.get("subaction") or "create").lower()
                if sub == "revoke":
                    res = box.backend.revoke_ssh_access(sid, p.get("token"))
                else:
                    res = box.backend.create_ssh_access(sid, int(p.get("expires_in_minutes") or 60))
                return text_result(json.dumps(res, indent=2), res)

            if action == "git":
                g = box.git()
                sub = str(p.get("subaction") or "status").lower()
                path = str(p.get("path") or ".")
                if sub == "status":
                    res = g.status(path)
                    return text_result(json.dumps(res, indent=2), res)
                if sub == "clone":
                    res = g.clone(str(p["url"]), path=p.get("path"), branch=p.get("branch"), commit_id=p.get("commit_id"))
                    return text_result(f"Cloned into {res.get('path')}", res)
                if sub == "add":
                    g.add(path, p.get("files") or (".",))
                    return text_result("Staged changes.")
                if sub == "commit":
                    res = g.commit(path, str(p.get("message") or "omni commit"))
                    return text_result(f"Committed {res.get('sha', '')}", res)
                if sub == "diff":
                    d = g.diff(path, base=p.get("base"))
                    return text_result(d or "(no diff)")
                if sub == "branches":
                    br = g.branches(path)
                    return text_result("\n".join(br) or "(none)", {"branches": br})
                if sub == "create_branch":
                    g.create_branch(path, str(p["name"]), checkout=bool(p.get("checkout", True)))
                    return text_result(f"Created branch {p['name']}")
                if sub == "checkout":
                    g.checkout_branch(path, str(p["name"]))
                    return text_result(f"Checked out {p['name']}")
                if sub == "push":
                    g.push(path, remote=str(p.get("remote") or "origin"), branch=p.get("branch"))
                    return text_result("Pushed changes.")
                if sub == "pull":
                    g.pull(path, remote=str(p.get("remote") or "origin"), branch=p.get("branch"))
                    return text_result("Pulled changes.")
                raise ToolError(f"Unknown git subaction: {sub}")

            if action == "exec_session":
                proc = box.process()
                sub = str(p.get("subaction") or "list").lower()
                if sub == "list":
                    sess = proc.list_sessions()
                    return text_result(json.dumps(sess, indent=2), {"sessions": sess})
                if sub == "create":
                    res = proc.create_session(str(p["session_id"]))
                    return text_result(f"Created session {res['session_id']}", res)
                if sub == "exec":
                    res = proc.exec_async(str(p["session_id"]), str(p["command"]),
                                          run_async=bool(p.get("run_async", False)), cwd=p.get("cwd"))
                    return text_result(res.get("output") or f"Started command {res.get('cmd_id')}", res)
                if sub == "logs":
                    out = proc.logs(str(p["session_id"]), p.get("cmd_id"))
                    return text_result(out or "(no logs)")
                if sub == "send_input":
                    proc.send_input(str(p["session_id"]), str(p["cmd_id"]), str(p.get("data") or ""))
                    return text_result("Sent input.")
                if sub == "delete":
                    ok = proc.delete_session(str(p["session_id"]))
                    return text_result(f"Deleted session: {ok}", {"deleted": ok})
                raise ToolError(f"Unknown exec_session subaction: {sub}")

            if action == "code_run":
                ci = box.code_interpreter()
                sub = str(p.get("subaction") or "run").lower()
                if sub == "create_context":
                    ctx_obj = ci.create_context(cwd=p.get("cwd"), language=str(p.get("language") or "python"))
                    return text_result(f"Created context {ctx_obj['id']}", ctx_obj)
                if sub == "list_contexts":
                    ctxs = ci.list_contexts()
                    return text_result(json.dumps(ctxs, indent=2), {"contexts": ctxs})
                if sub == "delete_context":
                    ok = ci.delete_context(str(p["context_id"]))
                    return text_result(f"Deleted context: {ok}", {"deleted": ok})
                res = ci.run_code(
                    str(p.get("code") or ""),
                    language=str(p.get("language") or "python"),
                    context_id=p.get("context_id"),
                    timeout=float(p.get("timeout") or 30),
                    env=p.get("env"),
                )
                return text_result(res.output or "(no output)", res.to_dict(), is_error=(res.exit_code not in (0, None)))

            if action == "network":
                pol = NetworkPolicy.from_config(box.network_cfg)
                sub = str(p.get("subaction") or "status").lower()
                if sub == "check":
                    allowed, reason = pol.is_allowed(str(p.get("url") or p.get("host") or ""))
                    return text_result(reason, {"allowed": allowed})
                return text_result(json.dumps(pol.to_dict(), indent=2), pol.to_dict())

            if action == "worktree":
                if not isinstance(box.backend, WorktreeBackend):
                    raise ToolError("worktree action requires backend='worktree'")
                sid = _target_id(p)
                sub = str(p.get("subaction") or "diff").lower()
                if sub == "diff":
                    return text_result(box.backend.diff(sid, p.get("base")) or "(no diff)")
                if sub == "commit":
                    ok = box.backend.commit(sid, str(p.get("message") or "omni: worktree changes"))
                    return text_result("Committed changes." if ok else "Nothing to commit.")
                if sub == "merge":
                    ok, msg = box.backend.merge(sid)
                    return text_result(msg, {"merged": ok}, is_error=not ok)
                if sub == "discard":
                    ok = box.backend.discard(sid)
                    return text_result(f"Discarded worktree {sid}: {ok}", {"discarded": ok})
                raise ToolError(f"Unknown worktree subaction: {sub}")

            raise ToolError(f"Unknown sandbox action: {action}")
        except SandboxError as exc:
            raise ToolError(str(exc)) from None

    return ToolDef(
        name="sandbox",
        label="sandbox",
        description=("Manage sandboxes, snapshots, volumes, preview links, git, background sessions, "
                     "stateful code interpreter, network policy, and worktrees."),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": (
                    "status|create|list|start|stop|pause|unpause|archive|recover|fork|delete|"
                    "resize|snapshot|volume|preview|ssh|git|exec_session|code_run|network|worktree"
                )},
                "subaction": {"type": "string"},
                "sandbox_id": {"type": "string"},
                "name": {"type": "string"},
                "image": {"type": "string"},
                "code": {"type": "string"},
                "command": {"type": "string"},
                "session_id": {"type": "string"},
                "cmd_id": {"type": "string"},
                "context_id": {"type": "string"},
                "port": {"type": "integer"},
                "path": {"type": "string"},
                "url": {"type": "string"},
            },
            "required": ["action"],
        },
        execute=execute,
        prompt_snippet="Manage sandbox lifecycle, snapshots, volumes, git, sessions, and code interpreter",
    )


def _tools(session: Any) -> Dict[str, ToolDef]:
    _unload(session)
    box = session._sandbox = Sandbox(session)
    orig = session.builtin_tools.get("bash")

    def execute(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        command = str(p.get("command") or "").strip()
        if not command:
            raise ToolError("command is required")
        r = box.exec(command, float(p.get("timeout") or 120))
        out = r["output"].rstrip() or "(no output)"
        if r["code"] is None:
            return text_result(out, {"sandbox": box.name, "timedOut": True}, True)
        if r["code"] != 0:
            return text_result(f"{out}\n\nCommand exited with code {r['code']}", {"sandbox": box.name, "exitCode": r["code"]}, True)
        return text_result(out, {"sandbox": box.name, "exitCode": 0})

    params = orig.parameters if orig is not None else {"type": "object", "properties": {
        "command": {"type": "string"}, "timeout": {"type": "number"}}, "required": ["command"]}
    env_label = "git worktree" if box.backend_name == "worktree" else f"isolated Linux container (image {box.image})"
    tools: Dict[str, ToolDef] = {
        "bash": ToolDef(
            name="bash", label="bash",
            description=f"Run a shell command inside an {env_label}. The project is mounted "
                        f"at /workspace ({'read-write' if box.mount == 'rw' else 'read-only'}) and is the working directory; "
                        f"the network is {'available' if box.network else 'disabled'}. Nothing outside /workspace persists.",
            parameters=params, execute=execute, prompt_snippet="Run shell commands in an isolated sandbox",
        )
    }
    if box.opt.get("isolate_fs"):
        tools.update(_isolated_fs_tools(session, box))
    if box.opt.get("management_tool", True):
        tools["sandbox"] = _make_management_tool(session, box)
    return tools


def _unload(session: Any) -> None:
    box = sandbox_of(session)
    if box is not None:
        box.destroy()
        session._sandbox = None


def _commands(session: Any) -> Dict[str, Any]:
    def run(args: str) -> str:
        box = sandbox_of(session)
        if box is None:
            return "The sandbox is not active."
        raw = args.strip()
        if not raw or raw == "status":
            return box.describe() + "\n/sandbox snapshot [name] saves its state as an image · /sandbox reset discards it"
        parts = raw.split(None, 2)
        word = parts[0].lower()
        rest = raw[len(parts[0]):].strip()

        if word == "reset":
            box.destroy()
            return "Sandbox removed; a fresh one starts with the next command."

        if word == "snapshot":
            return box.snapshot(rest)

        if word == "snapshots":
            reg = SnapshotRegistry(session.agent_dir)
            if rest.startswith("activate "):
                rec = reg.activate(rest[9:].strip())
                return f"Activated snapshot '{rec.name}'."
            if rest.startswith("delete "):
                ok = reg.delete(rest[7:].strip())
                return f"Deleted snapshot: {ok}"
            snaps = reg.list()
            return "\n".join(f"{s.name} ({s.id}) · {s.state} · {s.image}" for s in snaps) or "No snapshots saved."

        if word == "list":
            states = [rest] if rest else None
            items = box.backend.list(states=states)
            return "\n".join(f"{it.id} ({it.name}) · {it.backend} · {it.state} · {it.image}" for it in items) or "No sandboxes."

        if word == "volumes":
            vols = VolumeService(session.agent_dir)
            sub = parts[1].lower() if len(parts) > 1 else "list"
            if sub == "create" and len(parts) > 2:
                v_parts = parts[2].split(None, 1)
                rec = vols.create(v_parts[0], host_path=v_parts[1] if len(v_parts) > 1 else None)
                return f"Created volume '{rec.name}' ({rec.id}) -> {rec.host_path}"
            if sub == "delete" and len(parts) > 2:
                return f"Deleted volume: {vols.delete(parts[2].strip())}"
            items = vols.list()
            return "\n".join(f"{v.name} ({v.id}) -> {v.host_path}" for v in items) or "No volumes."

        if word == "preview":
            if not rest:
                return "Usage: /sandbox preview <port>"
            res = box.backend.get_preview_link(box._sandbox_id(), int(rest))
            return f"Preview: {res.get('url')}"

        if word == "network":
            pol = NetworkPolicy.from_config(box.network_cfg)
            if rest.startswith("allow "):
                dom = rest[6:].strip().lower()
                if dom and dom not in pol.domain_allow_list:
                    pol.domain_allow_list.append(dom)
                box.network_cfg = {"block_all": pol.block_all, "domain_allow_list": pol.domain_allow_list,
                                   "cidr_allow_list": pol.cidr_allow_list, "credential_placeholders": pol.credential_placeholders}
                return f"Allowed domain '{dom}'."
            if rest.startswith("block "):
                dom = rest[6:].strip().lower()
                pol.domain_allow_list = [d for d in pol.domain_allow_list if d != dom]
                box.network_cfg = {"block_all": pol.block_all, "domain_allow_list": pol.domain_allow_list,
                                   "cidr_allow_list": pol.cidr_allow_list, "credential_placeholders": pol.credential_placeholders}
                return f"Removed domain '{dom}' from allowlist."
            return json.dumps(pol.to_dict(), indent=2)

        if word in ("stop", "start", "pause", "unpause", "archive", "recover"):
            info = getattr(box.backend, word)(box._sandbox_id())
            box.info = info
            box.started = info.state == "running"
            return f"Sandbox {info.id} is now {info.state}."

        if word == "fork":
            info = box.backend.fork(box._sandbox_id(), new_name=rest or None)
            return f"Forked sandbox -> {info.id} ({info.name})"

        if word == "worktree":
            wt_backend = box.backend if isinstance(box.backend, WorktreeBackend) else WorktreeBackend(session.agent_dir, session.cwd)
            sub = parts[1].lower() if len(parts) > 1 else "list"
            if sub == "create":
                info = wt_backend.create({"name": parts[2] if len(parts) > 2 else None, "cwd": session.cwd})
                return f"Created worktree {info.id} on branch {info.branch} at {info.worktree_path}"
            if sub == "list":
                items = wt_backend.list()
                return "\n".join(f"{w.id} · {w.branch} · {w.state} · {w.worktree_path}" for w in items) or "No worktrees."
            if sub == "diff":
                return wt_backend.diff(box._sandbox_id()) or "(no diff)"
            if sub == "commit":
                ok = wt_backend.commit(box._sandbox_id(), parts[2] if len(parts) > 2 else "omni: worktree changes")
                return "Committed worktree changes." if ok else "Nothing to commit."
            if sub == "merge":
                ok, msg = wt_backend.merge(box._sandbox_id())
                return msg
            if sub == "discard":
                ok = wt_backend.discard(box._sandbox_id())
                return f"Discarded worktree: {ok}"

        return box.describe() + "\n/sandbox snapshot [name] saves its state as an image · /sandbox reset discards it"

    return {"sandbox": ("Show the sandbox container, `snapshot [name]`, `volumes`, `preview`, `network`, `worktree`, or `reset` it", run)}


def _available(session: Any) -> Optional[str]:
    opt = session.profile.get("sandbox") if isinstance(session.profile.get("sandbox"), dict) else {}
    backend = str(opt.get("backend") or "local").strip().lower()
    if backend == "local":
        return None if runtime() else INSTALL
    if backend == "worktree":
        return None if shutil.which("git") else "git is not installed (required for worktree sandbox)"
    if backend == "daytona":
        if (
            opt.get("api_key")
            or os.environ.get("DAYTONA_API_KEY")
            or os.environ.get("DAYTONA_JWT_TOKEN")
            or opt.get("api_url")
            or os.environ.get("DAYTONA_API_URL")
        ):
            return None
        return "Daytona API key or URL is not configured (set DAYTONA_API_KEY or DAYTONA_API_URL)"
    return f"unknown sandbox backend: {backend}"


CAPABILITIES = [
    Capability(
        "sandbox",
        "Sandboxed shell",
        "bash runs in a per-session container with the project mounted and the network off.",
        "Daytona sandboxes",
        tools=_tools,
        commands=_commands,
        unload=_unload,
        available=_available,
        group="host",
    )
]
