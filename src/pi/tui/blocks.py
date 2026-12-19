"""Transcript blocks: each renders itself to ANSI lines for a given width (cached until it changes)."""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

from .markdown import highlight, render_markdown
from .text import BOLD, DIM, ITALIC, NOBOLD, NOITALIC, RESET, bg, fg, gradient, pad, strip, truncate, width, wrap, wrap_text
from .theme import BRAND_GRADIENT

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
COLLAPSED_LINES = 8


def spinner_frame() -> str:
    return SPINNER[int(time.time() * 10) % len(SPINNER)]


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def panel(lines: List[str], cols: int, pal: Dict[str, str], border: str, title: str = "", right: str = "",
          bgc: Optional[str] = None, rounded: bool = True) -> List[str]:
    """A bordered card. `title`/`right` are already-styled strings placed on the top border."""
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if rounded else ("┌", "┐", "└", "┘")
    b = fg(border)
    fill = bg(bgc) if bgc else ""
    inner = cols - 4
    top_mid = cols - 2
    t = f" {title} " if title and width(title) else ""
    r = f" {right} " if right and width(right) else ""
    gap = max(0, top_mid - width(t) - width(r) - 1)
    out = [b + tl + "─" + RESET + t + b + "─" * gap + RESET + r + b + tr + RESET]
    for l in lines:
        out.append(b + "│" + RESET + fill + " " + pad(l + (fill if fill else ""), inner) + fill + " " + RESET + b + "│" + RESET)
    out.append(b + bl + "─" * (cols - 2) + br + RESET)
    return out


class Block:
    kind = "block"

    def __init__(self) -> None:
        self.version = 0
        self._cache_key = None
        self._cache: List[str] = []
        self.entry_id: Optional[str] = None

    def touch(self) -> None:
        self.version += 1

    def lines(self, cols: int, ctx: "RenderCtx") -> List[str]:
        key = (cols, self.version, ctx.expanded, ctx.show_thinking, ctx.pal_name, self.animated() and int(time.time() * 10))
        if key != self._cache_key:
            self._cache = self.render(cols, ctx)
            self._cache_key = key
        return self._cache

    def animated(self) -> bool:
        return False

    def render(self, cols: int, ctx: "RenderCtx") -> List[str]:
        return []


class RenderCtx:
    def __init__(self, pal: Dict[str, str], pal_name: str, expanded: bool, show_thinking: bool,
                 ext_render: Optional[Callable[[Dict[str, Any]], Optional[List[str]]]] = None, cwd: str = "",
                 md_transform: Optional[Callable[..., str]] = None, images: Any = None, image_protocol: Optional[str] = None):
        self.pal, self.pal_name, self.expanded, self.show_thinking, self.ext_render, self.cwd = pal, pal_name, expanded, show_thinking, ext_render, cwd
        self.md_transform = md_transform     # extension markdown transformers (display only)
        self.images = images                 # inline_images.ImageStore
        self.image_protocol = image_protocol

    def md(self, text: str, message_type: str, streaming: bool = False, cols: int = 80, entry_id: Optional[str] = None) -> str:
        if not self.md_transform:
            return text
        try:
            return self.md_transform(text, message_type, streaming, cols, entry_id)
        except Exception:
            return text

    def image_lines(self, data: str, mime: str, cols: int) -> List[str]:
        from .inline_images import block_lines
        if self.images is None:
            return [fg(self.pal["muted"]) + f"[image {mime}]" + RESET]
        return block_lines(self.images, self.image_protocol, data, mime, cols, fg(self.pal["muted"]))


# ---------------------------------------------------------------------------------------------- welcome
LOGO = [
    "  ██████╗ ███╗   ███╗███╗   ██╗██╗",
    " ██╔═══██╗████╗ ████║████╗  ██║██║",
    " ██║   ██║██╔████╔██║██╔██╗ ██║██║",
    " ██║   ██║██║╚██╔╝██║██║╚██╗██║██║",
    " ╚██████╔╝██║ ╚═╝ ██║██║ ╚████║██║",
    "  ╚═════╝ ╚═╝     ╚═╝╚═╝  ╚═══╝╚═╝",
]


class WelcomeBlock(Block):
    kind = "welcome"

    def __init__(self, info: Dict[str, Any]):
        super().__init__()
        self.info = info

    def render(self, cols, ctx):
        p = ctx.pal
        out = [""]
        if cols >= 44:
            for l in LOGO:
                out.append("  " + gradient(l, BRAND_GRADIENT))
        else:
            out.append("  " + gradient("◆ omni", BRAND_GRADIENT))
        out.append("  " + fg(p["accent"]) + BOLD + f"{self.info.get('profile', 'pi')} profile" + RESET + fg(p["muted"]) + ITALIC
                   + f" · {self.info.get('subtitle') or 'a minimal coding agent harness'}" + RESET)
        out.append("")
        rows = []
        lab = lambda s: fg(p["dim"]) + s.ljust(13) + RESET  # noqa: E731
        val = lambda s: fg(p["text"]) + s + RESET  # noqa: E731
        rows.append(lab("model") + val(self.info.get("model", "(none)")))
        rows.append(lab("profile") + fg(p["accent"]) + self.info.get("profile", "pi") + RESET + fg(p["dim"]) + "   /profile to switch" + RESET)
        rows.append(lab("cwd") + val(self.info.get("cwd", "")))
        for key in ("context", "skills", "prompts", "extensions", "tools", "omni tools"):
            items = self.info.get(key) or []
            if items:
                rows.append(lab(key) + fg(p["accent"]) + str(len(items)) + RESET + fg(p["muted"]) + "  " + ", ".join(items)[: max(10, cols - 30)] + RESET)
        for d in self.info.get("diagnostics", [])[:6]:
            rows.append(fg(p["warning"]) + "⚠ " + RESET + fg(p["muted"]) + d + RESET)
        card_w = min(cols - 2, 96)
        out += ["  " + l for l in panel(rows, card_w - 2, p, p["border"], title=fg(p["accent"]) + BOLD + "session" + RESET)]
        hints = [("enter", "send"), ("shift+enter", "newline"), ("esc", "interrupt"), ("/", "commands"), ("@", "files"), ("/profile", "switch"),
                 ("!", "shell"), ("ctrl+l", "model"), ("shift+tab", "thinking"), ("ctrl+o", "expand")]
        hl = "  " + "  ".join(fg(p["accent"]) + k + RESET + fg(p["dim"]) + " " + v + RESET for k, v in hints)
        out.extend("  " + l for l in wrap(hl.strip(), cols - 4))
        out.append("")
        return out


# ------------------------------------------------------------------------------------------------- user
class UserBlock(Block):
    kind = "user"

    def __init__(self, text: str, images: Any = 0):
        super().__init__()
        self.text = text
        self.image_blocks: List[Dict[str, Any]] = images if isinstance(images, list) else []
        self.images = len(self.image_blocks) if isinstance(images, list) else int(images or 0)

    def render(self, cols, ctx):
        p = ctx.pal
        b = bg(p["userMessageBg"])
        bar = fg(p["accent"]) + b + "▌" + RESET
        body = wrap_text(ctx.md(self.text.strip(), "user", False, cols - 4, self.entry_id) or "(empty)", cols - 4)
        out = [""]
        for i, l in enumerate(body):
            out.append(bar + b + " " + fg(p["userMessageText"]) + pad(l, cols - 3) + b + " " + RESET)
        if self.image_blocks and ctx.image_protocol:
            for im in self.image_blocks:
                out.extend("  " + l for l in ctx.image_lines(im.get("data", ""), im.get("mimeType", "image/png"), cols - 4))
        elif self.images:
            out.append(bar + b + " " + fg(p["muted"]) + pad(f"[{self.images} image(s) attached]", cols - 3) + " " + RESET)
        return out


# -------------------------------------------------------------------------------------------- assistant
PLAN_ITEM = re.compile(r"^[✓▸☐–] \d+\. ")
EDIT_COUNTS = re.compile(r"· \+(\d+)(?: −(\d+))?$")


FILE_COUNTS = re.compile(r"(\d+ files? )\+(\d+) −(\d+)")


def _counts_mid(text: str, p: Dict[str, str]) -> str:
    """The turn summary, dim, with its `2 files +12 −3` in green and red."""
    dim = fg(p["dim"])
    text = FILE_COUNTS.sub(lambda m: m.group(1) + fg(p["toolDiffAdded"]) + f"+{m.group(2)}" + " " +
                           fg(p["toolDiffRemoved"]) + f"−{m.group(3)}" + dim, text)
    return dim + text + RESET


def _counts(text: str, col: str, p: Dict[str, str]) -> str:
    """An edit's `· +3 −1` at the end of its result line: additions green, removals red."""
    m = EDIT_COUNTS.search(text)
    if not m:
        return text
    out = text[:m.start()] + "· " + fg(p["toolDiffAdded"]) + BOLD + f"+{m.group(1)}" + NOBOLD
    if m.group(2):
        out += " " + fg(p["toolDiffRemoved"]) + BOLD + f"−{m.group(2)}" + NOBOLD
    return out + fg(col)


class AssistantBlock(Block):
    kind = "assistant"

    def __init__(self, message: Dict[str, Any]):
        super().__init__()
        self.message = message
        self.streaming = False
        self._parts: Dict[int, Any] = {}   # content index -> (key, lines, tail): only the growing part is re-rendered
        self.stable = 0                    # while streaming: how many leading lines can no longer change
        self.offset: Optional[tuple] = None   # (parts, chars): show only what came after this point (after a steer)
        self._tail = 0                     # visual rows of the last rendered line of the last part

    def animated(self):
        return self.streaming and not any(b.get("thinking", "").strip() or b.get("text")
                                          for _, b in self._view())   # only the "thinking…" spinner moves

    @staticmethod
    def _activity_line(line: str, p: Dict[str, str]) -> str:
        """A thinking line, styled by what it is: a tool call (and its ✓/✗ result), a plan line, a subagent's words, a
        note from Omni - or the model's own reasoning."""
        body = line.lstrip(" ")
        lead = line[:len(line) - len(body)]
        sub = body.startswith("↳ ")
        if sub:
            body = body[2:]
            lead += fg(p["dim"]) + "↳ " + RESET
            rest = body.lstrip(" ")
            lead, body = lead + body[:len(body) - len(rest)], rest
        if body.startswith("┊"):                  # a line of an edit's diff: "┊- 12 old" / "┊+ 12 new" / "┊  11 context"
            sign = body[1:2]
            num, _, text = body[2:].lstrip(" ").partition(" ") if body[2:].lstrip(" ")[:1].isdigit() else ("", "", body[2:].lstrip(" "))
            pad_no = body[2:][:len(body[2:]) - len(body[2:].lstrip(" "))] + num
            col = {"-": p["toolDiffRemoved"], "+": p["toolDiffAdded"]}.get(sign, p["toolDiffContext"])
            if sign == "…":
                return lead + fg(p["borderMuted"]) + "┊" + RESET + fg(p["dim"]) + body[1:] + RESET
            return (lead + fg(p["borderMuted"]) + "┊" + RESET + fg(col) + BOLD + (sign if sign in "-+" else " ") + NOBOLD +
                    RESET + fg(p["dim"]) + pad_no + " " + RESET + fg(col) + text + RESET)
        if lead and PLAN_ITEM.match(body):        # a step of the plan: "   ▸ 2. Add the loader"
            col = {"✓": p["success"], "▸": p["accent"]}.get(body[0], p["muted"])
            return lead + fg(col) + body[:2] + RESET + fg(p["accentAlt"] if body[0] == "▸" else p["muted"]) + body[2:] + RESET
        if body.startswith("▸ "):
            res = ""
            for mark, col in (("  ✓ ", p["success"]), ("  ✗ ", p["error"])):
                if mark in body:
                    body, _, tail = body.partition(mark)
                    res = fg(col) + mark + _counts(tail, col, p) + RESET
                    break
            name, sep, rest = body[2:].partition(": ")
            return (lead + fg(p["accent"]) + "▸ " + RESET + fg(p["toolTitle"]) + BOLD + name + NOBOLD +
                    (fg(p["text"]) + sep + rest if sep else "") + RESET + res)
        if body.startswith(("✓ ", "✗ ")):
            col = p["success"] if body[0] == "✓" else p["error"]
            return lead + fg(col) + _counts(body, col, p) + RESET
        if body.startswith(("↻ ", "⚑ ", "⚠ ")):        # an API retry, something for you to do, a plan limit
            return lead + fg(p["warning"]) + body + RESET
        if body.startswith("⧗ "):                        # a background task
            return lead + fg(p["accentAlt"]) + "⧗ " + RESET + fg(p["muted"]) + body[2:] + RESET
        if body.startswith(("✓ background", "✗ background")):
            return lead + fg(p["success"] if body[0] == "✓" else p["error"]) + body + RESET
        if body.startswith(("☰ ", "✉ ", "↪ ", "⟲ ")):
            return lead + fg(p["accentAlt"]) + body + RESET
        if sub:
            return lead + fg(p["dim"]) + ITALIC + body + RESET
        return lead + fg(p["thinkingText"]) + ITALIC + body + RESET

    def _part(self, i: int, b: Dict[str, Any], cols: int, ctx: "RenderCtx", growing: bool) -> List[str]:
        p = ctx.pal
        t = b.get("type")
        body = b.get("thinking", "") if t == "thinking" else b.get("text", "") if t == "text" else ""
        if not (body.strip() if t == "thinking" else body):
            self._tail = 0
            return []
        key = (t, body, cols, ctx.show_thinking, ctx.pal_name, growing)
        hit = self._parts.get(i)
        if hit is not None and hit[0] == key and not ctx.md_transform:
            self._tail = hit[2]
            return hit[1]
        out: List[str] = []
        tail = 0
        if t == "thinking":
            out.append(fg(p["thinkingText"]) + ITALIC + ("✻ thinking" if ctx.show_thinking else "✻ thinking (ctrl+t to show)") + RESET)
            if ctx.show_thinking:
                text = ctx.md(body.strip("\n").rstrip(), "assistant-thinking", self.streaming, cols - 2, self.entry_id)
                for logical in text.split("\n"):
                    rows = wrap(self._activity_line(logical.expandtabs(4), p), cols - 2)
                    tail = len(rows)
                    out.extend(fg(p["borderMuted"]) + "│ " + RESET + r for r in rows)
        else:
            out.extend(render_markdown(ctx.md(body, "assistant", self.streaming, cols, self.entry_id), cols, p))
        self._parts[i] = (key, out, tail)
        self._tail = tail
        return out

    def _view(self) -> List[tuple]:
        """(content index, part) to show: everything, or only what came after `offset` (a steer split the answer)."""
        content = self.message.get("content") or []
        if not self.offset:
            return list(enumerate(content))
        n, chars = self.offset
        out = []
        for i in range(max(0, n - 1), len(content)):
            b = content[i]
            if i == n - 1:
                field = "thinking" if b.get("type") == "thinking" else "text"
                b = dict(b, **{field: str(b.get(field) or "")[chars:]})
            out.append((i, b))
        return out

    def render(self, cols, ctx):
        p = ctx.pal
        m = self.message
        out: List[str] = [""]
        view = self._view()
        stable = 1
        for k, (i, b) in enumerate(view):
            last = k == len(view) - 1
            lines = self._part(i, b, cols, ctx, self.streaming and last)
            out.extend(lines)
            if not last:
                stable = len(out)                  # a finished part: the stream only ever adds to the last one
            elif b.get("type") == "thinking" and lines:
                stable = len(out) - max(1, self._tail)   # thinking lines: only the last one can still change
        # (an extension's markdown transform may draw streaming text differently, so nothing counts as final then)
        self.stable = stable if self.streaming and not ctx.md_transform else 0
        if self.streaming and len(out) == 1:
            out.append(fg(p["accent"]) + spinner_frame() + RESET + fg(p["muted"]) + " thinking…" + RESET)
        sr = m.get("stopReason")
        if sr == "error":
            msg = m.get("errorMessage") or "Unknown error"
            out += panel(wrap_text(msg, cols - 6), cols, p, p["error"], title=fg(p["error"]) + BOLD + "✗ error" + RESET)
        elif sr == "aborted":
            out.append(fg(p["warning"]) + "⏹ interrupted" + RESET)
        elif sr == "length":
            out.append(fg(p["warning"]) + "⚠ response hit the output token limit" + RESET)
        if m.get("turnSummary") and not self.streaming and len(out) > 1:   # what the turn did, in one line
            rows = wrap_text(_counts_mid(str(m["turnSummary"]), p), cols - 2)
            out += [fg(p["dim"]) + ("■ " if k == 0 else "  ") + line for k, line in enumerate(rows)]
        if len(out) == 1:
            return []
        return out


# ------------------------------------------------------------------------------------------------- tool
def _short(path: str, cwd: str) -> str:
    try:
        if cwd and os.path.isabs(path) and os.path.commonpath([os.path.abspath(path), cwd]) == cwd:
            return os.path.relpath(path, cwd)
    except ValueError:
        pass
    return path


def tool_summary(name: str, args: Dict[str, Any], cwd: str) -> str:
    a = args or {}
    if name == "bash":
        return "$ " + str(a.get("command", "")).replace("\n", " ⏎ ")
    if name == "read":
        rng = ""
        if a.get("offset") or a.get("limit"):
            start = int(a.get("offset") or 1)
            rng = f":{start}" + (f"-{start + int(a['limit']) - 1}" if a.get("limit") else "")
        return _short(str(a.get("path", "")), cwd) + rng
    if name == "edit" and isinstance(a.get("input"), str):  # hashline patch: show the files it names
        import re as _re
        heads = _re.findall(r"^\[(.+?)(?:#\w+)?\]\s*$", a["input"], _re.M)
        ops = len(_re.findall(r"^(?:PUT|CUT|REM|MV)\b", a["input"], _re.M))
        return ", ".join(_short(h, cwd) for h in heads[:3]) + f"  ({ops} op{'s' if ops != 1 else ''})"
    if name in ("write", "edit"):
        extra = f"  ({len(a.get('edits') or [])} edit{'s' if len(a.get('edits') or []) != 1 else ''})" if name == "edit" else (
            f"  ({str(a.get('content', '')).count(chr(10)) + 1} lines)" if name == "write" else "")
        return _short(str(a.get("path", "")), cwd) + extra
    if name == "grep":
        return f"/{a.get('pattern', '')}/" + (f" in {a['path']}" if a.get("path") else "") + (f"  {a['glob']}" if a.get("glob") else "")
    if name == "find":
        return str(a.get("pattern", "")) + (f" in {a['path']}" if a.get("path") else "")
    if name == "ls":
        return str(a.get("path") or ".")
    s = json.dumps(a, ensure_ascii=False)
    return s if len(s) < 200 else s[:197] + "…"


TOOL_ICONS = {"bash": "❯", "read": "◉", "write": "✎", "edit": "✎", "grep": "⌕", "find": "⌕", "ls": "▤"}


class ToolBlock(Block):
    kind = "tool"

    def __init__(self, call_id: str, name: str, args: Dict[str, Any], has_renderer: bool = False):
        super().__init__()
        self.call_id, self.name, self.args = call_id, name, args or {}
        self.result: Optional[Dict[str, Any]] = None
        self.partial: Optional[Dict[str, Any]] = None
        self.status = "pending"  # pending | done | error
        self.started = time.time()
        self.ended: Optional[float] = None
        self.has_renderer = has_renderer
        self.expanded_local = False

    def animated(self):
        return self.status == "pending"

    def render(self, cols, ctx):
        p = ctx.pal
        expanded = ctx.expanded or self.expanded_local
        if self.has_renderer and ctx.ext_render:
            call = ctx.ext_render({"kind": "toolCall", "name": self.name, "args": self.args, "toolCallId": self.call_id, "width": cols - 4})
            res = None
            if self.result or self.partial:
                res = ctx.ext_render({"kind": "toolResult", "name": self.name, "args": self.args, "toolCallId": self.call_id,
                                      "result": self.result or self.partial, "isPartial": self.result is None, "expanded": expanded,
                                      "width": cols - 4})
            if call is not None or res is not None:
                body = (call or []) + (res or [])
                return [""] + self._card(body, cols, ctx, show_summary=call is None)
        result = self.result or self.partial
        body: List[str] = []
        img_rows: List[str] = []
        if result:
            if self.name == "edit" and self.result and (self.result.get("details") or {}).get("diff"):
                body = self._diff(self.result["details"]["diff"], p)
            else:
                txt = text_of(result.get("content"))
                imgs = sum(1 for b in result.get("content") or [] if b.get("type") == "image")
                if self.name == "write" and self.status == "done" and not txt.startswith("Successfully"):
                    pass
                raw = txt.rstrip("\n").split("\n") if txt else []
                colour = fg(p["error"]) if self.status == "error" else fg(p["toolOutput"])
                body = [colour + l + RESET for l in raw]
                if imgs and ctx.image_protocol:
                    for im in (b for b in result.get("content") or [] if b.get("type") == "image"):
                        img_rows.extend(ctx.image_lines(im.get("data", ""), im.get("mimeType", "image/png"), cols - 6))
                elif imgs:
                    body.append(fg(p["muted"]) + f"[{imgs} image attachment(s)]" + RESET)
        elif self.name == "write" and self.args.get("content"):
            lang = os.path.splitext(str(self.args.get("path", "")))[1].lstrip(".")
            body = [highlight(l, lang, p) for l in str(self.args["content"]).split("\n")]
        wrapped: List[str] = []
        for l in body:
            wrapped.extend(wrap(l.expandtabs(4), cols - 4))
        limit = COLLAPSED_LINES if not expanded else 10 ** 9
        if len(wrapped) > limit:
            hidden = len(wrapped) - limit
            if self.name == "bash" and self.status != "pending":  # bash: show the tail, like Pi
                wrapped = [fg(p["dim"]) + f"… {hidden} earlier lines (ctrl+o to expand)" + RESET] + wrapped[-limit:]
            else:
                wrapped = wrapped[:limit] + [fg(p["dim"]) + f"… {hidden} more lines (ctrl+o to expand)" + RESET]
        return [""] + self._card(wrapped + img_rows, cols, ctx)

    def _card(self, body: List[str], cols: int, ctx: RenderCtx, show_summary: bool = True) -> List[str]:
        p = ctx.pal
        if self.status == "pending":
            icon, col = fg(p["accent"]) + spinner_frame() + RESET, p["borderAccent"]
        elif self.status == "error":
            icon, col = fg(p["error"]) + "✗" + RESET, p["error"]
        else:
            icon, col = fg(p["success"]) + "✓" + RESET, p["border"]
        title = icon + " " + fg(p["toolTitle"]) + BOLD + self.name + RESET
        summary = tool_summary(self.name, self.args, ctx.cwd) if show_summary else ""
        dur = (self.ended or time.time()) - self.started
        right = fg(p["dim"]) + (f"{dur:.1f}s" if dur >= 0.1 else "") + RESET
        lines = []
        if summary:
            colour = fg(p["bashMode"]) if self.name == "bash" else fg(p["text"])
            for i, l in enumerate(wrap(summary, cols - 4)):
                lines.append(colour + (BOLD if i == 0 and self.name == "bash" else "") + l + RESET)
        if body:
            if lines:
                lines.append(fg(p["borderMuted"]) + "┄" * (cols - 4) + RESET)
            lines.extend(body)
        bgc = p["toolErrorBg"] if self.status == "error" else p["toolPendingBg"] if self.status == "pending" else None
        return panel(lines, cols, p, col, title=title, right=right, bgc=bgc)

    @staticmethod
    def _diff(diff: str, p: Dict[str, str]) -> List[str]:
        out = []
        for l in diff.split("\n"):
            if l.startswith(("---", "+++")):
                continue
            if l.startswith("@@"):
                out.append(fg(p["accentAlt"]) + l + RESET)
            elif l.startswith("+"):
                out.append(fg(p["toolDiffAdded"]) + bg("#14301f" if p["text"] != "#1f2335" else "#e6f4ea") + l + RESET)
            elif l.startswith("-"):
                out.append(fg(p["toolDiffRemoved"]) + bg("#33161c" if p["text"] != "#1f2335" else "#fbeaea") + l + RESET)
            elif l:
                out.append(fg(p["toolDiffContext"]) + l + RESET)
        return out


# ------------------------------------------------------------------------------------------------- misc
class BashBlock(Block):
    kind = "bash"

    def __init__(self, command: str, exclude: bool = False):
        super().__init__()
        self.command, self.exclude = command, exclude
        self.output = ""
        self.exit_code: Optional[int] = None
        self.running = True

    def animated(self):
        return self.running

    def render(self, cols, ctx):
        p = ctx.pal
        lines = wrap_text(self.output.rstrip("\n"), cols - 4) if self.output else []
        if not ctx.expanded and len(lines) > COLLAPSED_LINES * 2:
            lines = [fg(p["dim"]) + f"… {len(lines) - COLLAPSED_LINES * 2} earlier lines" + RESET] + lines[-COLLAPSED_LINES * 2:]
        icon = fg(p["accent"]) + spinner_frame() + RESET if self.running else (
            fg(p["success"]) + "✓" + RESET if self.exit_code == 0 else fg(p["error"]) + f"✗ {self.exit_code}" + RESET)
        title = fg(p["bashMode"]) + BOLD + ("!!" if self.exclude else "!") + " " + self.command + RESET
        right = icon + (fg(p["dim"]) + "  not sent to model" + RESET if self.exclude else "")
        return [""] + panel([fg(p["toolOutput"]) + l + RESET for l in lines] or [fg(p["dim"]) + "(no output)" + RESET],
                            cols, p, p["bashMode"] if self.running else p["border"], title=title, right=right)


class CustomBlock(Block):
    kind = "custom"

    def __init__(self, message: Dict[str, Any]):
        super().__init__()
        self.message = message

    def render(self, cols, ctx):
        p = ctx.pal
        m = self.message
        if ctx.ext_render:
            lines = ctx.ext_render({"kind": "message", "customType": m.get("customType"), "message": m, "expanded": ctx.expanded, "width": cols})
            if lines is not None:
                return [""] + lines
        body = wrap_text(ctx.md(text_of(m.get("content")) or "", "custom", False, cols - 4, self.entry_id), cols - 4)
        if not ctx.expanded and len(body) > COLLAPSED_LINES:
            body = body[:COLLAPSED_LINES] + [fg(p["dim"]) + "… (ctrl+o to expand)" + RESET]
        title = fg(p["customMessageLabel"]) + BOLD + f"◈ {m.get('customType', 'extension')}" + RESET
        return [""] + panel([fg(p["customMessageText"]) + l + RESET for l in body], cols, p, p["customMessageLabel"], title=title,
                            bgc=p["customMessageBg"])


class NoticeBlock(Block):
    kind = "notice"

    def __init__(self, text: str, level: str = "info"):
        super().__init__()
        self.text, self.level = text, level

    def render(self, cols, ctx):
        p = ctx.pal
        icon, colour = {"error": ("✗", p["error"]), "warning": ("⚠", p["warning"]), "success": ("✓", p["success"])}.get(
            self.level, ("•", p["muted"]))
        lines = wrap_text(self.text, cols - 3)
        return [""] + [fg(colour) + (icon + " " if i == 0 else "  ") + RESET + fg(p["muted"] if self.level == "info" else colour) + l + RESET
                       for i, l in enumerate(lines)]


class RunSummaryBlock(Block):
    """`■ 45s · 6 tools: 3 bash, 2 read · 2 files edited`: what a finished run did, in one dim line."""
    kind = "run-summary"

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def render(self, cols, ctx):
        rows = wrap_text(_counts_mid(self.text, ctx.pal), cols - 2)
        return [fg(ctx.pal["dim"]) + ("■ " if k == 0 else "  ") + line for k, line in enumerate(rows)]


class SummaryBlock(Block):
    kind = "summary"

    def __init__(self, title: str, summary: str):
        super().__init__()
        self.title, self.summary = title, summary

    def render(self, cols, ctx):
        p = ctx.pal
        head = fg(p["accentAlt"]) + "◇ " + BOLD + self.title + RESET
        if not ctx.expanded:
            return ["", head + fg(p["dim"]) + "  (ctrl+o to view summary)" + RESET]
        return [""] + panel(render_markdown(ctx.md(self.summary, "summary", False, cols - 4, self.entry_id), cols - 4, p), cols, p,
                            p["accentAlt"], title=head)


class LinesBlock(Block):
    """Pre-rendered lines (extension custom output, command output)."""
    kind = "lines"

    def __init__(self, lines: List[str], title: str = ""):
        super().__init__()
        self.raw, self.title = lines, title

    def render(self, cols, ctx):
        p = ctx.pal
        if self.title:
            return [""] + panel([truncate(l, cols - 4) for l in self.raw], cols, p, p["border"],
                                title=fg(p["accent"]) + BOLD + self.title + RESET)
        return [""] + [truncate(l, cols) for l in self.raw]
