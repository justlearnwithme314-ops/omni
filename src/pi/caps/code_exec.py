"""`code-exec`: run a snippet of code and get its output (Hermes `execute_code`, Oh My Pi `eval`).

For calculations, data wrangling and quick checks, a short script is cheaper and more reliable than a chain of
shell commands or reasoning in prose. The snippet runs as a separate process in the project folder (Python with the
interpreter Omni runs on, JavaScript with Node), with a timeout and capped output. Pass `session_id` to keep a
persistent stateful REPL worker across calls (`reset: true` clears state). Plan mode blocks it like any other
tool that can change things.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from typing import Any, Dict, Optional, Tuple

from ..tools.base import ToolDef, ToolError, check_abort, text_result
from ..tools.shell import _kill_tree
from . import Capability

MAX_OUTPUT = 20_000
LANGS = {"python": ".py", "javascript": ".mjs"}

_PY_WORKER = r"""
import ast, contextlib, io, json, sys, traceback

_in = sys.stdin
_out = sys.stdout
_ns = {"__name__": "__main__"}

for _raw in _in:
    _raw = _raw.strip()
    if not _raw:
        continue
    _req = json.loads(_raw)
    _rid = _req.get("id")
    _code = _req.get("code", "")
    _buf_out = io.StringIO()
    _buf_err = io.StringIO()
    _ok = True
    try:
        _tree = ast.parse(_code, "<snippet.py>", "exec")
        with contextlib.redirect_stdout(_buf_out), contextlib.redirect_stderr(_buf_err):
            if _tree.body and isinstance(_tree.body[-1], ast.Expr):
                _head = ast.Module(body=_tree.body[:-1], type_ignores=[])
                if _head.body:
                    exec(compile(_head, "<snippet.py>", "exec"), _ns, _ns)
                _val = eval(compile(ast.Expression(_tree.body[-1].value), "<snippet.py>", "eval"), _ns, _ns)
                if _val is not None:
                    print(repr(_val))
            else:
                exec(compile(_tree, "<snippet.py>", "exec"), _ns, _ns)
    except BaseException:
        _ok = False
        traceback.print_exc(file=_buf_err)
    _resp = {"id": _rid, "stdout": _buf_out.getvalue(), "stderr": _buf_err.getvalue(), "ok": _ok}
    _out.write(json.dumps(_resp, ensure_ascii=False) + "\n")
    _out.flush()
"""

_JS_WORKER = r"""
const readline = require("readline");
const util = require("util");
const vm = require("vm");
const { createRequire } = require("module");
const path = require("path");

let outBuf = "";
let errBuf = "";
const appendOut = (...a) => { outBuf += a.map(v => typeof v === "string" ? v : util.inspect(v)).join(" ") + "\n"; };
const appendErr = (...a) => { errBuf += a.map(v => typeof v === "string" ? v : util.inspect(v)).join(" ") + "\n"; };

const ctxObj = {
  console: { log: appendOut, info: appendOut, warn: appendErr, error: appendErr, dir: (v) => appendOut(util.inspect(v)) },
  Buffer,
  URL,
  URLSearchParams,
  TextEncoder,
  TextDecoder,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  process,
  require: createRequire(path.join(process.cwd(), "package.json")),
};
if (typeof fetch !== "undefined") ctxObj.fetch = fetch;
const context = vm.createContext(ctxObj);

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  outBuf = "";
  errBuf = "";
  let ok = true;
  try {
    const val = vm.runInContext(req.code || "", context, { filename: "<snippet.mjs>" });
    if (!outBuf && val !== undefined) {
      outBuf = (typeof val === "string" ? val : util.inspect(val)) + "\n";
    }
  } catch (e) {
    ok = false;
    errBuf += (e && e.stack ? e.stack : String(e)) + "\n";
  }
  process.stdout.write(JSON.stringify({ id: req.id, stdout: outBuf, stderr: errBuf, ok }) + "\n");
});
"""


class _ReplWorker:
    def __init__(self, lang: str, cwd: str):
        self.lang = lang
        self.cwd = cwd
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        if lang == "python":
            cmd = [sys.executable, "-X", "utf8", "-u", "-c", _PY_WORKER]
        else:
            node = shutil.which("node")
            if not node:
                raise ToolError("Node.js is not installed; use language=python")
            cmd = [node, "-e", _JS_WORKER]
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **kwargs,
        )
        self._lock = threading.Lock()
        self._responses: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._closed = False
        threading.Thread(target=self._read_loop, daemon=True, name=f"omni-repl-{lang}").start()
        threading.Thread(target=self._drain_err, daemon=True, name=f"omni-repl-{lang}-err").start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._responses.put(json.loads(line))
                except ValueError:
                    continue
        except Exception:
            pass
        self._responses.put(None)

    def _drain_err(self) -> None:
        assert self.proc.stderr is not None
        try:
            for _ in self.proc.stderr:
                pass
        except Exception:
            pass

    @property
    def alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def run(self, code: str, timeout: float) -> Dict[str, Any]:
        with self._lock:
            if not self.alive:
                raise ToolError("Persistent REPL worker stopped unexpectedly")
            rid = uuid.uuid4().hex[:8]
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps({"id": rid, "code": code}, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            try:
                resp = self._responses.get(timeout=timeout)
            except queue.Empty:
                self.close()
                return {"timedOut": True}
            if resp is None:
                self.close()
                raise ToolError("Persistent REPL worker exited")
            return resp

    def close(self) -> None:
        self._closed = True
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        try:
            if self.proc.poll() is None:
                _kill_tree(self.proc)
                self.proc.wait(timeout=2)
        except Exception:
            pass


def _workers(session: Any) -> Dict[Tuple[str, str], _ReplWorker]:
    reg = getattr(session, "_code_exec_workers", None)
    if reg is None:
        reg = session._code_exec_workers = {}
    return reg


def _unload(session: Any) -> None:
    for worker in list((getattr(session, "_code_exec_workers", None) or {}).values()):
        try:
            worker.close()
        except Exception:
            pass
    session._code_exec_workers = {}


def _format_output(out: str, err: str, lang: str, exit_code: int, extra_details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    text = out + (("\n[stderr]\n" + err) if err.strip() else "")
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT // 2] + f"\n[... {len(text) - MAX_OUTPUT} characters omitted ...]\n" + text[-MAX_OUTPUT // 2:]
    text = text.rstrip() or "(no output; print the values you need)"
    details = {"exitCode": exit_code, "language": lang, **(extra_details or {})}
    if exit_code != 0:
        return text_result(f"{text}\n\nExited with code {exit_code}", details, True)
    return text_result(text, details)


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        lang = str(p.get("language") or "python").lower()
        lang = {"py": "python", "js": "javascript", "node": "javascript"}.get(lang, lang)
        if lang not in LANGS:
            raise ToolError("language must be python or javascript")
        session_id = str(p.get("session_id") or "").strip()
        reset = bool(p.get("reset", False))
        code = str(p.get("code") or "")
        timeout = max(1.0, min(float(p.get("timeout") or 60), 600))

        if session_id:
            reg = _workers(session)
            key = (lang, session_id)
            if reset:
                old = reg.pop(key, None)
                if old is not None:
                    old.close()
                if not code.strip():
                    return text_result(f"Reset {lang} REPL session '{session_id}'.",
                                       {"session_id": session_id, "language": lang, "reset": True})
            if not code.strip():
                raise ToolError("code is required")
            worker = reg.get(key)
            if worker is None or not worker.alive:
                worker = _ReplWorker(lang, getattr(ctx, "cwd", None) or session.cwd)
                reg[key] = worker
            resp = worker.run(code, timeout)
            if resp.get("timedOut"):
                reg.pop(key, None)
                return text_result(f"Timed out after {timeout:.0f} seconds.",
                                   {"timedOut": True, "session_id": session_id, "language": lang}, True)
            code_rc = 0 if resp.get("ok") else 1
            return _format_output(
                resp.get("stdout", ""),
                resp.get("stderr", ""),
                lang,
                code_rc,
                {"session_id": session_id, "persistent": True},
            )

        if not code.strip():
            raise ToolError("code is required")
        if lang == "python":
            cmd = [sys.executable, "-X", "utf8"]
        else:
            node = shutil.which("node")
            if not node:
                raise ToolError("Node.js is not installed; use language=python")
            cmd = [node]
        fd, path = tempfile.mkstemp(suffix=LANGS[lang], prefix="omni-exec-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(code)
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            try:
                r = subprocess.run(cmd + [path], cwd=session.cwd, capture_output=True, text=True, timeout=timeout, env=env,
                                   encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                return text_result(f"Timed out after {timeout:.0f} seconds.", {"timedOut": True}, True)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        out = (r.stdout or "")
        err = (r.stderr or "").replace(path, f"<snippet{LANGS[lang]}>")
        return _format_output(out, err, lang, r.returncode)

    return {"execute_code": ToolDef(
        name="execute_code", label="Run code",
        description="Run a Python (default) or JavaScript snippet in the project folder and return what it prints. "
                    "Use it for calculations, parsing and transforming data, and quick experiments; print the results "
                    "you need. Pass `session_id` for a persistent stateful REPL across calls (`reset: true` clears it).",
        parameters={"type": "object", "properties": {
            "code": {"type": "string"},
            "language": {"type": "string", "enum": ["python", "javascript", "js", "py"]},
            "timeout": {"type": "number", "description": "seconds, default 60"},
            "session_id": {"type": "string", "description": "optional persistent REPL session id"},
            "reset": {"type": "boolean", "description": "reset the persistent REPL session before executing"}},
            "required": ["code"]},
        execute=execute, prompt_snippet="Run Python or JavaScript snippets")}


CAPABILITIES = [Capability("code-exec", "Code execution", "execute_code: run a Python or JavaScript snippet (one-shot or stateful REPL) "
                           "and read its output.", "Hermes execute_code, Oh My Pi eval", tools=_tools, unload=_unload)]
