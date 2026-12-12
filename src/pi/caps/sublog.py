"""Best-effort live JSONL log of task subagents: <omni_home>/subagent-logs/<date>/<ts>_<id>.jsonl (read by tools/omni_watch.py)."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from typing import Any, Dict


def _blocks(msg: Dict[str, Any]) -> Dict[str, Any]:
    text, think, calls = [], [], []
    for b in msg.get("content") or []:
        t = b.get("type")
        if t == "text":
            text.append(b.get("text", ""))
        elif t == "thinking":
            think.append(b.get("thinking") or b.get("text") or "")
        elif t == "toolCall":
            calls.append({"name": b.get("name"), "args": json.dumps(b.get("arguments"), ensure_ascii=False, default=str)[:4000]})
    return {"text": "".join(text), "thinking": "".join(think), "tools": calls}


class SubLog:
    def __init__(self, model: str, description: str, prompt: str, cwd: str, parent_session: str = "") -> None:
        self.f = None
        self.t0 = time.time()
        self.last_prog = 0.0
        self.id = uuid.uuid4().hex[:8]
        try:
            from ...paths import user_data_dir
            d = user_data_dir() / "subagent-logs" / datetime.now().strftime("%Y-%m-%d")
            d.mkdir(parents=True, exist_ok=True)
            self.f = open(d / f"{datetime.now().strftime('%H%M%S')}_{self.id}.jsonl", "a", encoding="utf-8")
            self.write({"type": "start", "id": self.id, "model": model, "description": (description or prompt)[:120],
                        "prompt": prompt[:4000], "cwd": cwd, "parent_session": parent_session})
        except Exception:
            self.f = None

    def write(self, obj: Dict[str, Any]) -> None:
        if not self.f:
            return
        try:
            obj["ts"] = time.time()
            self.f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            self.f.flush()
        except Exception:
            pass

    def event(self, ev: Dict[str, Any]) -> None:
        try:
            t = ev.get("type")
            if t == "tool_execution_start":
                self.write({"type": "tool_start", "name": ev.get("toolName"), "args": json.dumps(ev.get("args"), ensure_ascii=False, default=str)[:4000]})
            elif t == "tool_execution_end":
                r = ev.get("result") or {}
                out = "".join(b.get("text", "") for b in (r.get("content") or []) if isinstance(b, dict))[:8000]
                self.write({"type": "tool_end", "name": ev.get("toolName"), "is_error": bool(ev.get("isError") or r.get("isError")), "out": out})
            elif t == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
                self.write({"type": "message", **_blocks(ev["message"])})
            elif t == "message_update" and time.time() - self.last_prog >= 3:
                self.last_prog = time.time()
                b = _blocks(ev.get("message") or {})
                self.write({"type": "progress", "text": b["text"][-3000:], "thinking": b["thinking"][-3000:]})
        except Exception:
            pass

    def end(self, status: str, error: str = "", usage: Any = None) -> None:
        self.write({"type": "end", "status": status, "error": str(error)[:500], "usage": usage,
                    "duration": round(time.time() - self.t0, 1)})
        try:
            if self.f:
                self.f.close()
        except Exception:
            pass
