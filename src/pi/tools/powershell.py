"""PowerShell execution tool (`powershell`) matching Pi/OMP's streaming, abort, truncation and temp-file spill."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .base import ToolDef, ToolError, check_abort
from .shell import IS_WINDOWS, _kill_tree, format_bash_output
from .truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, truncate_tail

MAX_LINES = DEFAULT_MAX_LINES
MAX_BYTES = DEFAULT_MAX_BYTES


def find_powershell(shell_path: Optional[str] = None) -> Optional[List[str]]:
    """Return argv prefix `[exe, -NoProfile, -NonInteractive, -Command]`, or None if unavailable."""
    custom = shell_path or os.environ.get("OMNI_POWERSHELL")
    if custom:
        parts = [t.strip('"') for t in shlex.split(custom, posix=os.name != "nt") if t.strip('"')]
        if not parts:
            return None
        low = [p.lower() for p in parts]
        if "-command" not in low and "-c" not in low:
            parts = parts + ["-NoProfile", "-NonInteractive", "-Command"]
        return parts
    candidates = [shutil.which("pwsh"), shutil.which("powershell.exe"), shutil.which("powershell")]
    if IS_WINDOWS:
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidates.append(os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"))
    for c in candidates:
        if c and os.path.isfile(c):
            return [c, "-NoProfile", "-NonInteractive", "-Command"]
    return None


def run_powershell(
    command: str,
    cwd: str,
    timeout: Optional[float] = None,
    signal: Any = None,
    on_output: Optional[Callable[[str], None]] = None,
    shell_path: Optional[str] = None,
    prefix: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Run a PowerShell command, streaming combined output with tail truncation and temp-file spill."""
    argv = find_powershell(shell_path)
    if argv is None:
        raise ToolError(
            "PowerShell (`pwsh` or `powershell.exe`) was not found on PATH. "
            "Install PowerShell or set OMNI_POWERSHELL."
        )
    if prefix:
        command = f"{prefix}\n{command}"
    full_env = dict(os.environ)
    full_env.update(env or {})
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            argv + [command],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=full_env,
            **kwargs,
        )
    except OSError as e:
        raise ToolError(f"Failed to start PowerShell ({argv[0]}): {e}") from None

    chunks: List[str] = []
    size = 0
    spill: Optional[Any] = None
    spill_path: Optional[str] = None
    state = {"cancelled": False, "timedOut": False}

    def abort() -> None:
        state["cancelled"] = True
        _kill_tree(proc)

    remove = signal.add_listener(abort) if signal is not None and hasattr(signal, "add_listener") else (lambda: None)
    timer = None
    if timeout:
        def on_timeout() -> None:
            state["timedOut"] = True
            _kill_tree(proc)

        timer = threading.Timer(float(timeout), on_timeout)
        timer.daemon = True
        timer.start()

    try:
        assert proc.stdout is not None
        while True:
            data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not data:
                break
            text = data.decode("utf-8", "replace").replace("\r\n", "\n")
            chunks.append(text)
            size += len(data)
            if size > MAX_BYTES * 4 and spill is None:
                spill_path = os.path.join(tempfile.gettempdir(), f"pi-powershell-{uuid.uuid4().hex[:8]}.log")
                spill = open(spill_path, "w", encoding="utf-8")
                spill.write("".join(chunks))
            elif spill is not None:
                spill.write(text)
            if spill is not None and len(chunks) > 64:
                chunks = ["".join(chunks)[-MAX_BYTES * 2:]]
            if on_output:
                on_output(text)
        proc.wait()
    finally:
        remove()
        if timer:
            timer.cancel()
        if proc.stdout:
            proc.stdout.close()
        if spill is not None:
            spill.close()

    output = "".join(chunks)
    tr = truncate_tail(output, max_lines=MAX_LINES, max_bytes=MAX_BYTES)
    if tr["truncated"] and spill_path is None:
        spill_path = os.path.join(tempfile.gettempdir(), f"pi-powershell-{uuid.uuid4().hex[:8]}.log")
        with open(spill_path, "w", encoding="utf-8") as f:
            f.write(output)
    return {
        "output": output,
        "truncation": tr,
        "exitCode": proc.returncode,
        "cancelled": state["cancelled"],
        "timedOut": state["timedOut"],
        "truncated": tr["truncated"] or (spill_path is not None),
        "fullOutputPath": spill_path,
    }


format_powershell_output = format_bash_output


def powershell_tool(
    cwd: str,
    settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
    env_getter: Optional[Callable[[], Dict[str, str]]] = None,
) -> ToolDef:
    """Create the `powershell` ToolDef bound to `cwd`."""

    def execute(_id, params, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        command = str(params.get("command") or "")
        if not command.strip():
            raise ToolError("command is required")
        timeout = params.get("timeout")
        st = settings_getter() if settings_getter else {}
        started = time.time()
        acc: List[str] = []

        def on_output(t: str) -> None:
            acc.append(t)
            if on_update:
                tail = truncate_tail("".join(acc), max_lines=MAX_LINES, max_bytes=MAX_BYTES)
                on_update({"content": [{"type": "text", "text": tail["content"]}], "details": None})

        res = run_powershell(
            command,
            getattr(ctx, "cwd", None) or cwd,
            timeout=timeout,
            signal=signal,
            on_output=on_output,
            shell_path=st.get("powershellPath"),
            prefix=st.get("powershellCommandPrefix"),
            env=env_getter() if env_getter else None,
        )
        text = format_powershell_output(res)
        if text == "(no output)":
            text = ""

        def status(t: str, s: str) -> str:
            return f"{t}\n\n{s}" if t else s

        details = {
            "truncation": res["truncation"] if res["truncated"] else None,
            "fullOutputPath": res["fullOutputPath"],
            "exitCode": res["exitCode"],
            "wallTimeSeconds": round(time.time() - started, 1),
        }
        if res["cancelled"]:
            raise ToolError(status(text, "Command aborted"))
        if res["timedOut"]:
            raise ToolError(status(text, f"Command timed out after {timeout} seconds"))
        if res["exitCode"] not in (0, None):
            return {
                "content": [{"type": "text", "text": status(text, f"Command exited with code {res['exitCode']}")}],
                "details": details,
                "isError": True,
            }
        return {"content": [{"type": "text", "text": text or "(no output)"}], "details": details}

    return ToolDef(
        name="powershell",
        label="powershell",
        description=(
            f"Execute a PowerShell command (`pwsh` / `powershell.exe`) in the current working directory. "
            f"Returns stdout and stderr. Output is truncated to last {MAX_LINES} lines or {MAX_BYTES // 1024}KB "
            f"(whichever is hit first). If truncated, full output is saved to a temp file. Optionally provide a timeout in seconds."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "PowerShell command to execute"},
                "timeout": {"type": "number", "description": "Timeout in seconds (optional, no default timeout)"},
            },
            "required": ["command"],
        },
        execute=execute,
        prompt_snippet="Execute PowerShell commands on Windows or cross-platform pwsh",
    )


make_powershell = powershell_tool
