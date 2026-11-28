"""Pluggable tool operations interfaces and local default implementations (Pi's operations abstraction).

Allows built-in tools (`read`, `write`, `edit`, `bash`, `grep`, `find`, `ls`) and `user_bash` to be backed
either by `LocalOperations` or by remote / sandbox / SSH / in-memory adapters implementing the protocols.
"""
from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Union, runtime_checkable

from .base import ToolDef, ToolError, check_abort, expand_path, file_mutation_lock, resolve_to_cwd, text_result
from .files import _sniff_image, apply_edits, prepare_edit_arguments, unified_diff
from .search import glob_to_regex, walk_files
from .shell import format_bash_output, run_shell
from .truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, GREP_MAX_LINE_LENGTH, format_size, truncate_head, truncate_line, truncate_tail


@runtime_checkable
class BashOperations(Protocol):
    def exec(
        self,
        command: str,
        cwd: str,
        *,
        timeout: Optional[float] = None,
        signal: Any = None,
        on_data: Optional[Callable[[Union[bytes, str]], None]] = None,
        env: Optional[Dict[str, str]] = None,
        shell_path: Optional[str] = None,
        prefix: Optional[str] = None,
    ) -> Dict[str, Any]: ...


@runtime_checkable
class ReadOperations(Protocol):
    def read_file(self, absolute_path: str) -> bytes: ...
    def access(self, absolute_path: str) -> None: ...
    def detect_image_mime_type(self, absolute_path: str) -> Optional[str]: ...
    def is_directory(self, absolute_path: str) -> bool: ...


@runtime_checkable
class WriteOperations(Protocol):
    def write_file(self, absolute_path: str, content: str) -> None: ...
    def mkdir(self, directory: str) -> None: ...


@runtime_checkable
class EditOperations(Protocol):
    def read_file(self, absolute_path: str) -> bytes: ...
    def write_file(self, absolute_path: str, content: str) -> None: ...
    def access(self, absolute_path: str) -> None: ...


@runtime_checkable
class GrepOperations(Protocol):
    def is_directory(self, absolute_path: str) -> bool: ...
    def read_file(self, absolute_path: str) -> Union[bytes, str]: ...
    def walk_files(self, absolute_path: str, signal: Any = None) -> Iterable[str]: ...


@runtime_checkable
class FindOperations(Protocol):
    def exists(self, absolute_path: str) -> bool: ...
    def glob(
        self,
        pattern: str,
        cwd: str,
        *,
        ignore: Optional[List[str]] = None,
        limit: int = 1000,
    ) -> List[str]: ...


@runtime_checkable
class LsOperations(Protocol):
    def exists(self, absolute_path: str) -> bool: ...
    def stat(self, absolute_path: str) -> Dict[str, Any]: ...
    def readdir(self, absolute_path: str) -> List[str]: ...


class LocalOperations:
    """Default local-filesystem / local-shell implementation of all 7 tool operations protocols."""

    def __init__(self, cwd: Optional[str] = None):
        self.cwd = os.path.abspath(cwd) if cwd else None

    # -- BashOperations
    def exec(
        self,
        command: str,
        cwd: str,
        *,
        timeout: Optional[float] = None,
        signal: Any = None,
        on_data: Optional[Callable[[Union[bytes, str]], None]] = None,
        env: Optional[Dict[str, str]] = None,
        shell_path: Optional[str] = None,
        prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        on_output = None
        if on_data is not None:
            def on_output(chunk: str) -> None:
                on_data(chunk.encode("utf-8"))
        return run_shell(
            command,
            cwd,
            timeout=timeout,
            signal=signal,
            on_output=on_output,
            shell_path=shell_path,
            prefix=prefix,
            env=env,
        )

    # -- Read / Write / Edit / Grep / Find / Ls
    def read_file(self, absolute_path: str) -> bytes:
        with open(absolute_path, "rb") as f:
            return f.read()

    def write_file(self, absolute_path: str, content: str) -> None:
        with open(absolute_path, "w", encoding="utf-8", newline="") as f:
            f.write(content)

    def mkdir(self, directory: str) -> None:
        if directory:
            os.makedirs(directory, exist_ok=True)

    def access(self, absolute_path: str) -> None:
        if not os.path.exists(absolute_path):
            raise FileNotFoundError(f"ENOENT: no such file or directory, access '{absolute_path}'")
        if not os.access(absolute_path, os.R_OK):
            raise PermissionError(f"EACCES: permission denied, access '{absolute_path}'")

    def detect_image_mime_type(self, absolute_path: str) -> Optional[str]:
        return _sniff_image(absolute_path)

    def is_directory(self, absolute_path: str) -> bool:
        return os.path.isdir(absolute_path)

    def exists(self, absolute_path: str) -> bool:
        return os.path.exists(absolute_path)

    def stat(self, absolute_path: str) -> Dict[str, Any]:
        st = os.stat(absolute_path)
        return {"is_dir": os.path.isdir(absolute_path), "size": st.st_size, "mtime": st.st_mtime}

    def readdir(self, absolute_path: str) -> List[str]:
        return os.listdir(absolute_path)

    def walk_files(self, absolute_path: str, signal: Any = None) -> Iterable[str]:
        return walk_files(absolute_path, signal)

    def glob(
        self,
        pattern: str,
        cwd: str,
        *,
        ignore: Optional[List[str]] = None,
        limit: int = 1000,
    ) -> List[str]:
        pat = re.sub(r"^(?:\./)+", "", pattern.replace("\\", "/"))
        full_path = "/" in pat
        rx = glob_to_regex(pat)
        ignore_rxs = [glob_to_regex(ig) for ig in (ignore or [])]
        results: List[str] = []
        seen_dirs = set()
        for rel in self.walk_files(cwd):
            if any(irx.match(rel) for irx in ignore_rxs):
                continue
            target = rel if full_path else os.path.basename(rel)
            if rx.match(target):
                results.append(rel)
                if len(results) >= limit:
                    break
            parts = rel.split("/")[:-1]
            for i in range(len(parts)):
                d = "/".join(parts[:i + 1])
                if d in seen_dirs:
                    continue
                seen_dirs.add(d)
                if rx.match(d if full_path else parts[i]):
                    results.append(d + "/")
                    if len(results) >= limit:
                        break
            if len(results) >= limit:
                break
        return sorted(results[:limit])


@dataclass
class OperationsBundle:
    """Bundled operations for all built-in tools and `user_bash.operations`."""

    bash: BashOperations
    read: ReadOperations
    write: WriteOperations
    edit: EditOperations
    grep: GrepOperations
    find: FindOperations
    ls: LsOperations

    @classmethod
    def local(cls, cwd: Optional[str] = None) -> "OperationsBundle":
        ops = LocalOperations(cwd)
        return cls(bash=ops, read=ops, write=ops, edit=ops, grep=ops, find=ops, ls=ops)

    def with_overrides(self, **overrides: Any) -> "OperationsBundle":
        return replace(self, **overrides)

    def create_tools(
        self,
        cwd: str,
        settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
        env_getter: Optional[Callable[[], Dict[str, str]]] = None,
    ) -> Dict[str, ToolDef]:
        return create_tools_with_operations(cwd, self, settings_getter=settings_getter, env_getter=env_getter)


def run_user_bash(
    command: str,
    cwd: str,
    *,
    operations: Optional[BashOperations] = None,
    timeout: Optional[float] = None,
    signal: Any = None,
    on_output: Optional[Callable[[str], None]] = None,
    shell_path: Optional[str] = None,
    prefix: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Execute a `user_bash` command through a pluggable `BashOperations` adapter."""
    ops = operations or LocalOperations(cwd)

    def on_data(chunk: Union[bytes, str]) -> None:
        if on_output:
            on_output(chunk.decode("utf-8", "replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk))

    res = ops.exec(
        command,
        cwd,
        timeout=timeout,
        signal=signal,
        on_data=on_data if on_output else None,
        env=env,
        shell_path=shell_path,
        prefix=prefix,
    )
    if "truncation" not in res:
        out = res.get("output", "")
        res = dict(res, truncation=truncate_tail(out))
    return res


def _as_text(raw: Union[bytes, str]) -> str:
    return raw.decode("utf-8", "strict") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _is_virtual_posix(op: Any, *paths: str) -> bool:
    return not isinstance(op, LocalOperations) and any(str(p).strip().lstrip("@").startswith("/") for p in paths)


def _resolve_op_path(op: Any, path: str, base_cwd: str) -> str:
    """Resolve tool paths, preserving POSIX separators for non-local POSIX/virtual adapters."""
    if _is_virtual_posix(op, path, base_cwd):
        p = str(path).strip()
        if p.startswith("@"):
            p = p[1:]
        if p == "~" or p.startswith("~/"):
            p = expand_path(p).replace("\\", "/")
        return posixpath.normpath(p if p.startswith("/") else posixpath.join(base_cwd.replace("\\", "/"), p))
    return resolve_to_cwd(path, base_cwd)


def _op_join(op: Any, root: str, rel: str) -> str:
    return posixpath.join(root, rel.replace("\\", "/")) if _is_virtual_posix(op, root) else os.path.join(root, rel)


def _op_dirname(op: Any, path: str) -> str:
    return posixpath.dirname(path) if _is_virtual_posix(op, path) else os.path.dirname(path)


def _op_basename(op: Any, path: str) -> str:
    return posixpath.basename(path) if _is_virtual_posix(op, path) else os.path.basename(path)


def create_tools_with_operations(
    cwd: str,
    ops: Optional[OperationsBundle] = None,
    settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
    env_getter: Optional[Callable[[], Dict[str, str]]] = None,
) -> Dict[str, ToolDef]:
    """Build Pi's 7 core tools wired through pluggable `OperationsBundle` adapters."""
    bundle = ops or OperationsBundle.local(cwd)

    def read_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path = params["path"]
        offset = params.get("offset")
        limit = params.get("limit")
        abs_path = _resolve_op_path(bundle.read, path, getattr(ctx, "cwd", None) or cwd)
        try:
            bundle.read.access(abs_path)
        except OSError:
            raise ToolError(f"ENOENT: no such file or directory, access '{abs_path}'") from None
        if bundle.read.is_directory(abs_path):
            raise ToolError(f"EISDIR: illegal operation on a directory, read '{abs_path}'")
        mime = bundle.read.detect_image_mime_type(abs_path)
        raw_bytes = bundle.read.read_file(abs_path)
        if mime:
            from ..images import process_image
            sess = getattr(ctx, "session", None)
            auto = True
            try:
                auto = sess.settings.get("images.autoResize", True) is not False if sess is not None else True
            except Exception:
                pass
            processed = process_image(raw_bytes, mime, auto)
            if not processed["ok"]:
                return text_result(f"Read image file [{mime}]\n{processed['message']}")
            note = f"Read image file [{processed['mimeType']}]"
            if processed["hints"]:
                note += "\n" + "\n".join(processed["hints"])
            return {"content": [{"type": "text", "text": note}, {"type": "image", "data": processed["data"],
                                                                  "mimeType": processed["mimeType"]}], "details": None}
        text = raw_bytes.decode("utf-8", "replace")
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
        if tr["truncated"]:
            end_disp = start_disp + tr["outputLines"] - 1
            out = tr["content"] + f"\n\n[Showing lines {start_disp}-{end_disp} of {total}. Use offset={end_disp + 1} to continue.]"
            details = {"truncation": tr}
        elif limit is not None and end < total:
            out = f"{tr['content']}\n\n[{total - end} more lines in file. Use offset={end + 1} to continue.]"
        else:
            out = tr["content"]
        return {"content": [{"type": "text", "text": out}], "details": details}

    def bash_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        command = params["command"]
        timeout = params.get("timeout")
        st = settings_getter() if settings_getter else {}
        acc: List[str] = []

        def on_data(chunk: Union[bytes, str]) -> None:
            t = chunk.decode("utf-8", "replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            acc.append(t)
            if on_update:
                on_update({"content": [{"type": "text", "text": truncate_tail("".join(acc))["content"]}], "details": None})

        res = bundle.bash.exec(
            command,
            getattr(ctx, "cwd", None) or cwd,
            timeout=timeout,
            signal=signal,
            on_data=on_data,
            shell_path=st.get("shellPath"),
            prefix=st.get("shellCommandPrefix"),
            env=env_getter() if env_getter else None,
        )
        if "truncation" not in res:
            res = dict(res, truncation=truncate_tail(res.get("output", "")), truncated=False, fullOutputPath=None)
        text = format_bash_output(res)
        if text == "(no output)":
            text = ""
        if res.get("cancelled"):
            raise ToolError(f"{text}\n\nCommand aborted" if text else "Command aborted")
        if res.get("timedOut"):
            raise ToolError(f"{text}\n\nCommand timed out after {timeout} seconds" if text else f"Command timed out after {timeout} seconds")
        details = {"truncation": res["truncation"] if res.get("truncated") else None,
                   "fullOutputPath": res.get("fullOutputPath"), "exitCode": res.get("exitCode")}
        if res.get("exitCode") not in (0, None):
            msg = f"{text}\n\nCommand exited with code {res['exitCode']}" if text else f"Command exited with code {res['exitCode']}"
            return {"content": [{"type": "text", "text": msg}], "details": details, "isError": True}
        return {"content": [{"type": "text", "text": text or "(no output)"}], "details": details}

    def write_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path, content = params["path"], params.get("content", "")
        abs_path = _resolve_op_path(bundle.write, path, getattr(ctx, "cwd", None) or cwd)
        with file_mutation_lock(abs_path):
            d = _op_dirname(bundle.write, abs_path)
            if d:
                bundle.write.mkdir(d)
            check_abort(signal)
            bundle.write.write_file(abs_path, content)
        return text_result(f"Successfully wrote to {path}")

    def edit_exec(_id, params, signal=None, on_update=None, ctx=None):
        params = prepare_edit_arguments(params)
        path = params["path"]
        edits = params.get("edits") or []
        if not isinstance(edits, list) or not edits:
            raise ToolError("Edit tool input is invalid. edits must contain at least one replacement.")
        abs_path = _resolve_op_path(bundle.edit, path, getattr(ctx, "cwd", None) or cwd)
        with file_mutation_lock(abs_path):
            check_abort(signal)
            try:
                bundle.edit.access(abs_path)
            except OSError:
                raise ToolError(f"Could not edit file: {path}. Error code: ENOENT.") from None
            raw = bundle.edit.read_file(abs_path).decode("utf-8")
            bom = "\ufeff" if raw.startswith("\ufeff") else ""
            text = raw[len(bom):]
            crlf = "\r\n" in text
            base, new, first_line = apply_edits(text.replace("\r\n", "\n"), edits, path)
            diff = unified_diff(path, base, new)
            check_abort(signal)
            bundle.edit.write_file(abs_path, bom + (new.replace("\n", "\r\n") if crlf else new))
        return {"content": [{"type": "text", "text": f"Successfully replaced {len(edits)} block(s) in {path}."}],
                "details": {"diff": diff, "firstChangedLine": first_line}}

    def grep_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        pattern = params["pattern"]
        base = getattr(ctx, "cwd", None) or cwd
        search_path = _resolve_op_path(bundle.grep, params.get("path") or ".", base)
        limit = max(1, int(params.get("limit") or 100))
        context = max(0, int(params.get("context") or 0))
        is_dir = bundle.grep.is_directory(search_path)
        flags = re.IGNORECASE if params.get("ignoreCase") else 0
        try:
            rx = re.compile(re.escape(pattern) if params.get("literal") else pattern, flags)
        except re.error as e:
            raise ToolError(f"regex parse error: {e}") from None
        glob_rx = glob_to_regex(params["glob"].lstrip("./")) if params.get("glob") else None
        files = [_op_basename(bundle.grep, search_path)] if not is_dir else bundle.grep.walk_files(search_path, signal)
        root = _op_dirname(bundle.grep, search_path) if not is_dir else search_path
        rows: List[str] = []
        matches = 0
        for rel in files:
            check_abort(signal)
            if glob_rx and not (glob_rx.match(rel) or glob_rx.match(_op_basename(bundle.grep, rel))):
                continue
            try:
                lines = _as_text(bundle.grep.read_file(_op_join(bundle.grep, root, rel))).split("\n")
            except (UnicodeDecodeError, OSError):
                continue
            last_emitted = -1
            for i, line in enumerate(lines):
                if rx.search(line):
                    if matches >= limit:
                        break
                    matches += 1
                    for j in range(max(last_emitted + 1, i - context), i):
                        rows.append(f"{rel}-{j + 1}- {truncate_line(lines[j])[0]}")
                    rows.append(f"{rel}:{i + 1}: {truncate_line(line)[0]}")
                    last_emitted = i
                    for j in range(i + 1, min(len(lines), i + 1 + context)):
                        if not rx.search(lines[j]):
                            rows.append(f"{rel}-{j + 1}- {truncate_line(lines[j])[0]}")
                            last_emitted = j
            if matches >= limit:
                break
        if not rows:
            return text_result("No matches found")
        return text_result(truncate_head("\n".join(rows), max_lines=10 ** 9)["content"])

    def find_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        pattern = params["pattern"]
        base = getattr(ctx, "cwd", None) or cwd
        search_path = _resolve_op_path(bundle.find, params.get("path") or ".", base)
        if not bundle.find.exists(search_path):
            raise ToolError(f"Path not found: {search_path}")
        limit = max(1, int(params.get("limit") or 1000))
        results = bundle.find.glob(pattern, search_path, limit=limit)
        if not results:
            return text_result("No files found matching pattern")
        return text_result(truncate_head("\n".join(results), max_lines=10 ** 9)["content"])

    def ls_exec(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        path = params.get("path") or "."
        limit = max(1, int(params.get("limit") or 500))
        abs_path = _resolve_op_path(bundle.ls, path, getattr(ctx, "cwd", None) or cwd)
        if not bundle.ls.exists(abs_path):
            raise ToolError(f"Path not found: {abs_path}")
        if not bundle.ls.stat(abs_path).get("is_dir"):
            raise ToolError(f"Not a directory: {abs_path}")
        names = sorted(bundle.ls.readdir(abs_path), key=lambda s: s.lower())
        if not names:
            return text_result("(empty directory)")
        entries = [nm + ("/" if bundle.ls.stat(_op_join(bundle.ls, abs_path, nm)).get("is_dir") else "") for nm in names[:limit]]
        return text_result(truncate_head("\n".join(entries), max_lines=10 ** 9)["content"])

    return {
        "read": ToolDef("read", "read", "Read the contents of a file.",
                        {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "number"}, "limit": {"type": "number"}}, "required": ["path"]},
                        read_exec, prompt_snippet="Read file contents", read_only=True),
        "bash": ToolDef("bash", "bash", "Execute a shell command.",
                        {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "number"}}, "required": ["command"]},
                        bash_exec, prompt_snippet="Execute bash commands"),
        "edit": ToolDef("edit", "edit", "Edit a single file using exact text replacement.",
                        {"type": "object", "properties": {"path": {"type": "string"}, "edits": {"type": "array"}}, "required": ["path", "edits"]},
                        edit_exec, prompt_snippet="Make precise file edits", prepare_arguments=prepare_edit_arguments),
        "write": ToolDef("write", "write", "Write content to a file.",
                         {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]},
                         write_exec, prompt_snippet="Create or overwrite files"),
        "grep": ToolDef("grep", "grep", "Search file contents for a pattern.",
                        {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}, "glob": {"type": "string"},
                                                          "ignoreCase": {"type": "boolean"}, "literal": {"type": "boolean"}, "context": {"type": "number"}, "limit": {"type": "number"}},
                         "required": ["pattern"]},
                        grep_exec, prompt_snippet="Search file contents", read_only=True),
        "find": ToolDef("find", "find", "Search for files by glob pattern.",
                        {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}, "limit": {"type": "number"}}, "required": ["pattern"]},
                        find_exec, prompt_snippet="Find files by glob pattern", read_only=True),
        "ls": ToolDef("ls", "ls", "List directory contents.",
                      {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "number"}}},
                      ls_exec, prompt_snippet="List directory contents", read_only=True),
    }
