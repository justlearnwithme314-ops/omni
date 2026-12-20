"""Interactive /agents browser: agent picker + live, scrollable transcript (thinking, text, tool calls, results).

Data comes from tools/omni_watch.py (Omni task logs + Claude CLI transcripts). Rendering/keys are driven by app.py hooks:
open_agents(), tick() each loop pass, key() for dialog keys, render() inside overlay_dialog.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Tuple

from .text import BOLD, DIM, ITALIC, RESET, fg, bg, pad, truncate, wrap

REFRESH = 1.5
RESULT_MAX = 500
DIFF_FOLDED = 12


def load_watch() -> Any:
    from ..commands import load_watch_module
    return load_watch_module()


def new_state(cwd: str) -> Dict[str, Any]:
    return dict(mode="list", cwd=cwd, recs=[], sel=0, filter="", last=0.0, busy=False, loaded=False, rec=None, items=[],
                scroll=0, expand=False, cur_id=None, error="")


def _label(r: Dict[str, Any]) -> str:
    w = load_watch()
    return (f"{r['status']:<8} {r['source']:<11} {r['id'][:8]:<9} {r['model'][:20]:<21} {w.one(r['desc'], 40):<41} "
            f"{r['steps']:>3}st {w.fmt_idle(r['idle']):>4}")


def visible(st: Dict[str, Any]) -> List[Dict[str, Any]]:
    q = st["filter"].lower()
    if not q:
        return st["recs"]
    return [r for r in st["recs"] if q in (_label(r) + " " + r["desc"]).lower()]


def tick(app: Any, d: Any) -> None:
    st = d.agents
    now = time.time()
    if st["busy"] or now - st["last"] < REFRESH:
        return
    st["busy"] = True

    def work() -> None:
        try:
            w = load_watch()
            recs = w.collect(st["cwd"], False, time.time())
            st["recs"] = recs
            if st["mode"] == "view" and st["cur_id"]:
                r = next((x for x in recs if x["id"] == st["cur_id"]), None)
                if r:
                    st["rec"] = r
                    st["items"] = w.entries(r)
            st["error"] = ""
        except Exception as e:  # never kill the UI over a log read
            st["error"] = f"{type(e).__name__}: {e}"
        st["loaded"] = True
        st["last"] = time.time()
        st["busy"] = False
        app.dirty = True

    threading.Thread(target=work, daemon=True, name="agents-refresh").start()


def key(app: Any, d: Any, k: Any) -> None:
    st = d.agents
    n = k.name
    if st["mode"] == "list":
        vis = visible(st)
        if n in ("escape", "ctrl+c"):
            app.dialogs.remove(d)
        elif n == "enter" and vis:
            r = vis[min(st["sel"], len(vis) - 1)]
            st.update(mode="view", cur_id=r["id"], rec=r, items=[], scroll=0, last=0.0)
            try:
                st["items"] = load_watch().entries(r)
            except Exception:
                pass
        elif n in ("up", "ctrl+p", "wheelup"):
            st["sel"] = (st["sel"] - 1) % max(1, len(vis))
        elif n in ("down", "ctrl+n", "wheeldown", "tab"):
            st["sel"] = (st["sel"] + 1) % max(1, len(vis))
        elif n == "backspace":
            st["filter"], st["sel"] = st["filter"][:-1], 0
        elif k.text and len(n) == 1:
            st["filter"] += k.text
            st["sel"] = 0
        return
    if n in ("escape", "q", "left", "ctrl+c"):
        st.update(mode="list", last=0.0)
    elif n in ("up", "k", "wheelup"):
        st["scroll"] += 3 if n == "wheelup" else 1
    elif n in ("down", "j", "wheeldown"):
        st["scroll"] = max(0, st["scroll"] - (3 if n == "wheeldown" else 1))
    elif n == "pageup":
        st["scroll"] += 15
    elif n == "pagedown":
        st["scroll"] = max(0, st["scroll"] - 15)
    elif n in ("end", "G", "f"):
        st["scroll"] = 0
    elif n == "home" or n == "g":
        st["scroll"] = 10 ** 6
    elif n == "e":
        st["expand"] = not st["expand"]


def _colors(p: Dict[str, str], status: str) -> str:
    return fg(p["success"] if status == "RUNNING" else p["error"] if status == "error" else p["warning"] if status == "STUCK?" else p.get("accent", p["success"]) if status == "WAITING" else p["muted"])


def body_lines(items: List[Tuple[str, str]], p: Dict[str, str], inner: int, expand: bool) -> List[str]:
    out: List[str] = []
    sty = {"user": (fg(p["accentAlt"]) + BOLD, "USER "), "think": (DIM + ITALIC + fg(p["muted"]), "THINK"),
           "pthink": (DIM + ITALIC + fg(p["muted"]), "THINK"), "text": (fg(p["text"]), "SAY  "),
           "ptext": (fg(p["text"]), "SAY  "), "tool": (fg(p["warning"]), "TOOL "), "result": (fg(p["dim"]), "  -> "),
           "err": (fg(p["error"]), " ERR "), "end": (fg(p["accent"]) + BOLD, "END  ")}
    for kind, text in items:
        if kind == "diff":                                # an edit: its file and +/- line counts, then the changed lines
            head, _, body = text.partition("\n")
            out.append(fg(p["dim"]) + "DIFF " + RESET + " " + fg(p["accent"]) + head + RESET)
            rows = body.split("\n") if body else []
            shown = rows if expand else rows[:DIFF_FOLDED]
            for row in shown:
                col = p["success"] if row.startswith("+") else p["error"] if row.startswith("-") else p["dim"]
                out.append("      " + fg(col) + truncate(row.expandtabs(4), max(10, inner - 7)) + RESET)
            if len(rows) > len(shown):
                out.append("      " + fg(p["dim"]) + f"... {len(rows) - len(shown)} more changed lines (press e to expand)" + RESET)
            continue
        sc, lab = sty.get(kind, (fg(p["text"]), "     "))
        if kind in ("result", "err") and not expand and len(text) > RESULT_MAX:
            text = text[:RESULT_MAX] + f" ... (+{len(text) - RESULT_MAX} chars, press e to expand)"
        if kind == "user" and not expand and len(text) > 1200:
            text = text[:1200] + f" ... (+{len(text) - 1200} chars, press e)"
        first = True
        for ln in text.split("\n"):
            for seg in wrap(ln.expandtabs(4), max(10, inner - 7)) or [""]:
                pre = (fg(p["dim"]) + lab + RESET + " ") if first else "      "
                out.append(pre + sc + seg + RESET)
                first = False
        if kind in ("ptext", "pthink"):
            out[-1] += fg(p["dim"]) + " ▍" + RESET
    return out


def render(app: Any, d: Any, W: int, H: int) -> Tuple[List[str], str, str, int]:
    """-> (content lines, hint, title, box_w)"""
    p = app.pal
    st = d.agents
    box_w = max(40, W - 4)
    inner = box_w - 4
    lines: List[str] = []
    if st["mode"] == "list":
        vis = visible(st)
        lines.append(fg(p["muted"]) + "filter: " + RESET + fg(p["text"]) + st["filter"] + RESET + fg(p["accent"]) + "_" + RESET)
        lines.append(fg(p["dim"]) + f"{'STATUS':<8} {'SOURCE':<11} {'ID':<9} {'MODEL':<21} {'DESCRIPTION':<41} STEPS IDLE" + RESET)
        n = max(3, H - 12)
        st["sel"] = min(st["sel"], max(0, len(vis) - 1))
        start = max(0, min(st["sel"] - n // 2, len(vis) - n))
        for j, r in enumerate(vis[start:start + n]):
            sel = start + j == st["sel"]
            txt = truncate(_label(r), inner - 2)
            if sel:
                lines.append(bg(p["selectedBg"]) + fg(p["accent"]) + BOLD + "› " + txt + RESET)
            else:
                lines.append(fg(p["text"]) + "  " + txt + RESET)
        if not vis:
            lines.append(fg(p["dim"]) + ("  loading..." if not st["loaded"] else "  no agents found") + RESET)
        if st["error"]:
            lines.append(fg(p["error"]) + st["error"] + RESET)
        return lines, "↑↓ move · type to filter · enter open · esc close · auto-refresh", "Agents", box_w
    r = st["rec"] or {}
    status = r.get("status", "?")
    w = load_watch()
    lines.append(_colors(p, status) + BOLD + status + RESET + fg(p["text"]) +
                 f"  {r.get('source', '')} {str(r.get('id', ''))[:8]}  {r.get('model', '')}  steps {r.get('steps', 0)}  "
                 f"idle {w.fmt_idle(r.get('idle', 0))}" + RESET)
    lines.append(fg(p["muted"]) + truncate(str(r.get("desc", "")), inner) + RESET)
    lines.append(fg(p["borderMuted"]) + "─" * inner + RESET)
    body = body_lines(st["items"], p, inner, st["expand"])
    n = max(3, H - 14)
    maxs = max(0, len(body) - n)
    st["scroll"] = min(st["scroll"], maxs)
    end = len(body) - st["scroll"]
    lines += body[max(0, end - n):end] or [fg(p["dim"]) + "  (no events yet)" + RESET]
    tail = "following" if st["scroll"] == 0 else f"scrolled -{st['scroll']} (end/f = follow)"
    hint = f"↑↓/PgUp/PgDn scroll · e expand results ({'on' if st['expand'] else 'off'}) · {tail} · esc/q back"
    return lines, hint, "Agent", box_w
