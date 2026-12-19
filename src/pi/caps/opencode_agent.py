"""`opencode`: OpenCode as a subagent - the `opencode_task` tool hands one self-contained job to the OpenCode CLI
(`opencode acp`) and returns its answer and what it did.

Any model can use it, Claude Code included (list `opencode_task` in claudeCli.omniTools): a cheap or free OpenCode
model takes a well-specified side job (a batch of data files, a doc page, a quick script, a second opinion) while the
main model keeps going. The job runs in its own fresh OpenCode session in this session's folder (or a subfolder),
with OpenCode's own tools; its progress shows live in the tool's output.

settings.json `opencodeCli`:
    "taskModel": "opencode/big-pickle"   default model for opencode_task (any id from `opencode models`)
    "taskPermissions": "allow"           allow | deny | ask (ask in Omni's window when there is one)
    "taskTimeoutMinutes": 30
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

DEFAULT_MODEL = "opencode/big-pickle"
PROGRESS_LINES = 8


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        from ..ai.acp_client import find_agent, run_task
        prompt = str(p.get("prompt") or "").strip()
        if not prompt:
            raise ToolError("prompt is required: the whole job, with everything OpenCode needs to know")
        settings = dict(session.settings.get("opencodeCli") or {})
        if not settings.get("command") and find_agent("opencode-cli", settings.get("path")) is None:
            raise ToolError("The opencode program was not found. Install it with `npm i -g @opencode/cli`.")
        model = str(p.get("model") or settings.get("taskModel") or DEFAULT_MODEL).strip()
        if model.startswith("opencode-cli/"):
            model = model[len("opencode-cli/"):]
        cwd = session.cwd
        if p.get("folder"):
            cwd = os.path.abspath(os.path.join(session.cwd, str(p["folder"])))
            if not os.path.isdir(cwd):
                raise ToolError(f"folder not found: {p['folder']}")
        if p.get("mode") in ("build", "plan"):
            settings["mode"] = p["mode"]
        try:
            timeout = float(settings.get("taskTimeoutMinutes", 30)) * 60
        except (TypeError, ValueError):
            timeout = 1800.0
        approver = session._acp_approve if getattr(session.ui, "has_ui", False) else None
        lines: List[str] = []
        state = {"thinking": "", "last": 0.0}
        lock = threading.Lock()

        def progress(ev: Dict[str, Any]) -> None:   # the last activity lines, live in the tool's output
            if on_update is None or ev.get("type") != "thinking_delta":
                return
            with lock:
                state["thinking"] += ev.get("delta") or ""
                now = time.time()
                if now - state["last"] < 0.5:
                    return
                state["last"] = now
                shown = [ln for ln in state["thinking"].splitlines() if ln.strip()][-PROGRESS_LINES:]
            on_update({"content": [{"type": "text", "text": f"OpenCode ({model}) working…\n" + "\n".join(shown)}],
                       "details": {"model": model}})

        started = time.time()
        try:
            res = run_task("opencode-cli", model, prompt, cwd, settings=settings, signal=signal, approver=approver,
                           reasoning=str(p.get("effort") or ""), on_event=progress, timeout=timeout)
        except Exception as e:
            raise ToolError(f"OpenCode task failed: {e}")
        activity = [ln for ln in res["thinking"].splitlines() if ln.lstrip().startswith(("▸", "✓", "✗", "☰", "┊", "↳", "⚠"))]
        body = res["text"] or "(OpenCode gave no final answer)"
        out = f"{body}\n\n— OpenCode ({model}), {time.time() - started:.0f}s: {res['summary']}"
        if activity:
            out += "\nWhat it did:\n" + "\n".join(activity[-40:])
        lines.append(out)
        return text_result(out, {"model": model, "summary": res["summary"], "folder": cwd})

    return {"opencode_task": ToolDef(
        name="opencode_task", label="OpenCode task",
        description=("Hand one self-contained job to OpenCode (a separate coding agent, often on a free model) and get its "
                     "answer and a list of what it did. It works in this project folder with its own read/edit/shell "
                     "tools and has none of this conversation: put every detail it needs in `prompt` (files, goal, "
                     "constraints, how to check). Good for well-specified side jobs - data or content files, a script, "
                     "docs, a second opinion, research in the code; not for small edits you can make directly. Check its "
                     "changes before relying on them."),
        parameters={"type": "object", "properties": {
            "prompt": {"type": "string", "description": "the whole job, with all context OpenCode needs"},
            "model": {"type": "string", "description": "OpenCode model id (from `opencode models`), default the configured taskModel"},
            "folder": {"type": "string", "description": "subfolder to work in (default: the project folder)"},
            "mode": {"type": "string", "enum": ["build", "plan"], "description": "plan = read-only analysis"},
            "effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh"]}},
            "required": ["prompt"]},
        execute=execute, prompt_snippet="Delegate a self-contained job to OpenCode (a separate coding agent)",
        prompt_guidelines=["Use opencode_task for well-specified side jobs that can run on their own; give it the full "
                           "context, then review what it changed."])}


CAPABILITIES = [Capability("opencode", "OpenCode subagent",
                           "opencode_task: hand self-contained jobs to the OpenCode CLI (free models available).",
                           "OpenCode (opencode acp)", tools=_tools)]
