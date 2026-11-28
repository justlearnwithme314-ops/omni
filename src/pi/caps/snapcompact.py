"""`snapcompact`: deterministic, zero-LLM compaction that archives discarded history verbatim (Oh My Pi's snapcompact).

Instead of calling an LLM to summarize discarded turns, snapcompact serializes the discarded transcript into a
compact scoped format (`¶user:`, `¶think:`, `¶ai:`, `¶call:` with paired `<out>…</out>` tool results, head+tail
truncation, inline base64 data-URL elision, and cumulative grouped `FILES` tracking), normalizes it, and lays out
the rolling archive with verbatim plain text at both chronological edges (`textHead` / `textTail`) and bitmap PNG
frames in the middle when the archive exceeds two edge pages.

The archive persists inside the compaction entry's `details["preserveData"]["snapcompact"]`, and the capability's
`context` hook reconstructs the history blocks on every request (dropping frames to plain text on text-only models
or when `images.blockImages` is set, and scrubbing `¶think:` sections for readers whose classifier flags quoted
reasoning).

Optional profile configuration::

    "snapcompact": {
        "max_frames": 80,
        "frame_size": 1568,
        "variant": "auto",
        "include_thinking": true,
        "max_frame_data_bytes": 3000000
    }
"""
from __future__ import annotations

import base64
import json
import math
import re
import struct
import unicodedata
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..session import COMPACTION_SUMMARY_PREFIX, COMPACTION_SUMMARY_SUFFIX, SessionManager, convert_to_llm
from . import Capability

# ============================================================================
# Constants
# ============================================================================

FRAME_SIZE = 2576
MAX_FRAMES_DEFAULT = 80
HQ_EDGE_FRAMES = 3
FRAME_TOKEN_ESTIMATE = 5024
FRAME_DATA_BYTES_ESTIMATE = 170_000
DEFAULT_FRAME_DATA_BYTES_BUDGET = 3_000_000
DEFAULT_PROVIDER_IMAGE_BUDGET = 5
PRESERVE_KEY = "snapcompact"

TOOL_RESULT_MAX_CHARS = 2000
TOOL_ARG_MAX_CHARS = 500
TOOL_CALL_MAX_CHARS = 2000
TRUNCATE_HEAD_RATIO = 0.6

DIM_ON = "\u000e"
DIM_OFF = "\u000f"
NEWLINE_GLYPH = "\u2588"

TEXT_EDGE_PAGES = 1
FILE_OPERATION_SUMMARY_LIMIT = 20
DOC_GUTTER = 3

PREVIOUS_SUMMARY_HEAD = "[Summary of earlier history]"
FILES_SECTION_HEAD = "FILES\n===================\n"
HISTORY_SECTION_HEAD = "HISTORY\n==================="
THINK_LABEL = "¶think:"
BLOB_REFERENCE_PREFIX = "blob:sha256:"

PROVIDER_COMPACTION_PRESERVE_KEYS = ("openaiRemoteCompaction", "anthropicCompaction")

# ============================================================================
# Shapes & Provider Selection
# ============================================================================


@dataclass(frozen=True)
class Shape:
    font: str
    cell_width: int
    cell_height: int
    variant: str = "bw"          # "bw" | "sent"
    line_repeat: int = 1
    frame_size: int = 1568
    stretch: Optional[bool] = None
    stopword_dim: bool = False
    columns: Optional[int] = None
    frame_token_estimate: int = FRAME_TOKEN_ESTIMATE
    image_detail: Optional[str] = None


@dataclass(frozen=True)
class Geometry:
    cols: int
    rows: int
    capacity: int


SHAPE_VARIANTS: Dict[str, Shape] = {
    "8x8r-bw": Shape("8x8", 8, 8, "bw", 2, 1568),
    "8x8r-sent": Shape("8x8", 8, 8, "sent", 2, 1568),
    "8x8u-bw": Shape("8x8", 8, 8, "bw", 1, 1568),
    "8x8u-sent": Shape("8x8", 8, 8, "sent", 1, 1568),
    "6x6u-bw": Shape("8x8", 6, 6, "bw", 1, 1568),
    "6x6u-sent": Shape("8x8", 6, 6, "sent", 1, 1568),
    "5x8-bw": Shape("5x8", 5, 8, "bw", 1, 2576),
    "5x8-sent": Shape("5x8", 5, 8, "sent", 1, 2576),
    "6x12-dim": Shape("6x12", 6, 12, "bw", 1, 1568, stopword_dim=True),
    "8x13-bw": Shape("8x13", 8, 13, "bw", 1, 1568),
    "8on16-bw": Shape("8x13", 8, 16, "bw", 1, 1568, stretch=False),
    "8on22-bw": Shape("8x13", 8, 22, "bw", 1, 1568, stretch=False),
    "11on16-bw": Shape("8x13", 11, 16, "bw", 1, 1568, stretch=False),
    "silver16-bw": Shape("silver", 16, 16, "bw", 1, 1568),
    "doc-8on16-bw": Shape("8x13", 8, 16, "bw", 1, 1568, stretch=False, columns=2),
    "doc-8on16-sent": Shape("8x13", 8, 16, "sent", 1, 1568, stretch=False, columns=2),
    "doc-8on16-sent-dim": Shape("8x13", 8, 16, "sent", 1, 1568, stretch=False, stopword_dim=True, columns=2),
}

FAMILY_VARIANT: Dict[str, str] = {
    "anthropic": "11on16-bw",
    "google": "8on22-bw",
    "openai": "8on22-bw",
    "unknown": "8on22-bw",
}

FAMILY_VARIANT_LOW: Dict[str, str] = {
    "anthropic": "8on16-bw",
    "google": "8on16-bw",
    "openai": "8on16-bw",
    "unknown": "8on16-bw",
}

_OPUS_REV_RE = re.compile(r"claude.*opus[-_ ]*(\d+)[._-](\d+)", re.I)


def api_family(api: Optional[str]) -> str:
    if api in ("anthropic-messages", "bedrock-converse-stream"):
        return "anthropic"
    if api in ("openai-completions", "openai-responses", "openai-codex-responses", "azure-openai-responses"):
        return "openai"
    if api in ("google-generative-ai", "google-gemini-cli", "google-vertex", "google-antigravity"):
        return "google"
    return "unknown"


def ideal_shape_variant(model_id: str) -> Optional[Tuple[str, Optional[int]]]:
    low = model_id.lower()
    if "claude" in low:
        if "fable" in low or "mythos" in low:
            return ("11on16-bw", 1932)
        m = _OPUS_REV_RE.search(low)
        if m and (int(m.group(1)), int(m.group(2))) >= (4, 7):
            return ("11on16-bw", 1932)
        return ("11on16-bw", None)
    if "gemini" in low:
        return ("8on22-bw", 2048)
    if "gpt" in low or "codex" in low:
        return ("8on22-bw", None)
    if "kimi" in low:
        return ("8on22-bw", None)
    if "glm" in low:
        return ("8on16-bw", None)
    return None


def resolve_shape(model: Optional[Dict[str, Any]] = None, variant: Optional[str] = None) -> Shape:
    api = (model or {}).get("api")
    mid = (model or {}).get("id") or ""
    detail = "original" if api_family(api) == "openai" else None
    if variant and variant != "auto" and variant in SHAPE_VARIANTS:
        base = SHAPE_VARIANTS[variant]
        return Shape(
            font=base.font, cell_width=base.cell_width, cell_height=base.cell_height,
            variant=base.variant, line_repeat=base.line_repeat, frame_size=base.frame_size,
            stretch=base.stretch, stopword_dim=base.stopword_dim, columns=base.columns,
            frame_token_estimate=base.frame_token_estimate, image_detail=detail,
        )
    ideal = ideal_shape_variant(mid) if mid else None
    vname = ideal[0] if ideal else FAMILY_VARIANT[api_family(api)]
    base = SHAPE_VARIANTS[vname]
    fsize = ideal[1] if (ideal and ideal[1]) else base.frame_size
    return Shape(
        font=base.font, cell_width=base.cell_width, cell_height=base.cell_height,
        variant=base.variant, line_repeat=base.line_repeat, frame_size=fsize,
        stretch=base.stretch, stopword_dim=base.stopword_dim, columns=base.columns,
        frame_token_estimate=base.frame_token_estimate, image_detail=detail,
    )


def geometry(shape: Shape, size: Optional[int] = None) -> Geometry:
    px = shape.frame_size if size is None else size
    grid_cols = max(1, px // shape.cell_width)
    rows = max(1, px // shape.cell_height // shape.line_repeat)
    if shape.columns == 2:
        cols = max(1, (grid_cols - DOC_GUTTER) // 2)
        return Geometry(cols=cols, rows=rows, capacity=2 * cols * rows)
    return Geometry(cols=grid_cols, rows=rows, capacity=grid_cols * rows)


def dense_companion(high: Shape, api: Optional[str]) -> Shape:
    if high.columns == 2 or high.font == "silver":
        return high
    base = SHAPE_VARIANTS[FAMILY_VARIANT_LOW[api_family(api)]]
    low = Shape(
        font=base.font, cell_width=base.cell_width, cell_height=base.cell_height,
        variant=base.variant, line_repeat=base.line_repeat, frame_size=high.frame_size,
        stretch=base.stretch, stopword_dim=base.stopword_dim, columns=base.columns,
        frame_token_estimate=high.frame_token_estimate, image_detail=high.image_detail,
    )
    return low if geometry(low).capacity > geometry(high).capacity else high


def reader_includes_thinking(model: Optional[Dict[str, Any]]) -> bool:
    """Claude models flag replayed reasoning text; omit `¶think:` sections for them."""
    if not model:
        return True
    mid = str(model.get("id") or "").lower()
    if "claude" in mid:
        return False
    return api_family(model.get("api")) != "anthropic"


# ============================================================================
# File Operations & Grouped Path Tree
# ============================================================================

_URL_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
_FILE_OP_TAGS_RE = (
    re.compile(r"<files>[\s\S]*?</files>\s*"),
    re.compile(r"<read-files>[\s\S]*?</read-files>\s*"),
    re.compile(r"<modified-files>[\s\S]*?</modified-files>\s*"),
)


@dataclass
class FileOperations:
    read: Set[str]
    written: Set[str]
    edited: Set[str]


def create_file_ops() -> FileOperations:
    return FileOperations(read=set(), written=set(), edited=set())


def is_url_scheme_path(path: str) -> bool:
    return bool(_URL_SCHEME_RE.search(path))


def compute_file_lists(file_ops: FileOperations) -> Dict[str, List[str]]:
    modified = {f for f in (file_ops.edited | file_ops.written) if not is_url_scheme_path(f)}
    read_files = sorted(f for f in file_ops.read if not is_url_scheme_path(f) and f not in modified)
    modified_files = sorted(modified)
    return {"readFiles": read_files, "modifiedFiles": modified_files}


def _build_path_tree(paths: Sequence[str]) -> Dict[str, Any]:
    root: Dict[str, Any] = {"files": [], "subdirs": {}, "order": []}
    for raw in paths:
        norm = raw.replace("\\", "/")
        is_dir = norm.endswith("/")
        clean = norm.rstrip("/")
        parts = [p for p in clean.split("/") if p]
        if not parts:
            continue
        node = root
        dir_parts = parts if is_dir else parts[:-1]
        for seg in dir_parts:
            if seg not in node["subdirs"]:
                node["subdirs"][seg] = {"files": [], "subdirs": {}, "order": []}
                node["order"].append(seg)
            node = node["subdirs"][seg]
        if not is_dir:
            node["files"].append((parts[-1], raw))
    return root


def _walk_path_tree(node: Dict[str, Any], depth: int = 0) -> Iterable[Tuple[str, int, str, str]]:
    for name, key in node["files"]:
        yield ("file", depth, name, key)
    for seg in node["order"]:
        sub = node["subdirs"][seg]
        parts = [seg]
        while not sub["files"] and len(sub["order"]) == 1:
            only = sub["order"][0]
            parts.append(only)
            sub = sub["subdirs"][only]
        yield ("dir", depth, "/".join(parts), "")
        yield from _walk_path_tree(sub, depth + 1)


def format_grouped_paths(paths: Sequence[str], annotate: Optional[Callable[[str], str]] = None) -> str:
    """Render paths as a prefix-folded directory tree (`# dir/sub/` + bare file names)."""
    if not paths:
        return ""
    tree = _build_path_tree(paths)
    lines: List[str] = []
    for kind, depth, name, key in _walk_path_tree(tree):
        if kind == "dir":
            lines.append(f"{'#' * (depth + 1)} {name}/")
        else:
            lines.append(f"{name}{annotate(key)}" if annotate else name)
    return "\n".join(lines)


def format_file_list(read_files: Sequence[str], modified_files: Sequence[str],
                     read_set: Optional[Set[str]] = None) -> str:
    if not read_files and not modified_files:
        return ""
    mode: Dict[str, str] = {}
    for f in read_files:
        mode[f] = "Read"
    for f in modified_files:
        mode[f] = "RW" if (read_set is not None and f in read_set) else "Write"
    all_paths = sorted(mode.keys())
    shown = all_paths[:FILE_OPERATION_SUMMARY_LIMIT]
    files = format_grouped_paths(shown, lambda p: f" ({mode[p]})")
    if len(all_paths) > FILE_OPERATION_SUMMARY_LIMIT:
        files += f"\n[…{len(all_paths) - FILE_OPERATION_SUMMARY_LIMIT} files elided…]"
    return files


def format_file_operations(read_files: Sequence[str], modified_files: Sequence[str],
                           read_set: Optional[Set[str]] = None) -> str:
    files = format_file_list(read_files, modified_files, read_set)
    return f"<files>\n{files}\n</files>" if files else ""


def strip_file_operation_tags(summary: str) -> str:
    out = summary
    for rx in _FILE_OP_TAGS_RE:
        out = rx.sub("", out)
    return out.rstrip()


def upsert_file_operations(summary: str, read_files: Sequence[str], modified_files: Sequence[str],
                           read_set: Optional[Set[str]] = None) -> str:
    base = strip_file_operation_tags(summary)
    ops = format_file_operations(read_files, modified_files, read_set)
    if not ops:
        return base
    if not base:
        return ops
    return f"{base}\n\n{ops}"


def extract_file_ops(entries: Sequence[Dict[str, Any]], previous_details: Optional[Dict[str, Any]] = None) -> FileOperations:
    ops = create_file_ops()
    if isinstance(previous_details, dict):
        for p in previous_details.get("readFiles") or []:
            if isinstance(p, str) and p:
                ops.read.add(p)
        for p in previous_details.get("readSet") or []:
            if isinstance(p, str) and p:
                ops.read.add(p)
        for p in previous_details.get("modifiedFiles") or []:
            if isinstance(p, str) and p:
                ops.edited.add(p)
    for e in entries:
        m = e.get("message") if e.get("type") == "message" else None
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "toolCall":
                continue
            args = b.get("arguments") or {}
            path = args.get("path") or args.get("file_path") or args.get("filePath")
            if not isinstance(path, str) or not path:
                continue
            name = b.get("name")
            if name == "read":
                ops.read.add(path)
            elif name == "write":
                ops.written.add(path)
            elif name == "edit":
                ops.edited.add(path)
    return ops


# ============================================================================
# Truncation, Data-URL Elision & Message Serialization
# ============================================================================

_ELIDED_MARKER = r"\[(?:…|\.{3})\d+ch elided(?:…|\.{3})\]"
_MEDIA_TYPE_TOKEN = r"[\w!#$%&'*+.^|~-]+"
_DATA_URL_ATOM = re.compile(
    rf"data:([A-Za-z][\w.+-]*/[\w.+-]+(?:;{_MEDIA_TYPE_TOKEN}={_MEDIA_TYPE_TOKEN})*);base64,"
    rf"([A-Za-z0-9+/=]*(?:\s*{_ELIDED_MARKER}\s*[A-Za-z0-9+/=]*)?)"
    r"(\s*\))?",
    re.I,
)
_ELIDED_MARKER_RE = re.compile(rf"\s*{_ELIDED_MARKER}\s*")
_CANONICAL_BASE64 = re.compile(r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$")
_DAMAGED_PAYLOAD_MIN_CHARS = 40
_DIM_MARKERS_RE = re.compile(r"[\u000e\u000f]")


def strip_dim_markers(text: str) -> str:
    return _DIM_MARKERS_RE.sub("", text)


def to_plain_text(text: str) -> str:
    return strip_dim_markers(text).replace(NEWLINE_GLYPH, "\n")


def truncate_for_summary(text: str, max_chars: int, head_ratio: float = TRUNCATE_HEAD_RATIO) -> str:
    """Keep head and tail of `text`, eliding the middle beyond `max_chars`."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    ratio = min(max(head_ratio, 0.0), 1.0)
    head_chars = int(math.floor(max_chars * ratio + 0.5))
    tail_chars = max_chars - head_chars
    elided = len(text) - max_chars
    tail = text[-tail_chars:] if tail_chars > 0 else ""
    return f"{text[:head_chars]} […{elided}ch elided…] {tail}"


def _adjacent_markdown_opener_start(text: str, data_index: int, cursor: int) -> Optional[int]:
    i = data_index
    while i > cursor and text[i - 1].isspace():
        i -= 1
    if i - 2 < cursor or text[i - 1] != "(" or text[i - 2] != "]":
        return None
    opener = -1
    for j in range(i - 3, cursor - 1, -1):
        c = text[j]
        if c == "]" or c == "\n":
            break
        if c == "[":
            opener = j
    if opener < 0:
        return None
    return opener - 1 if (opener > cursor and text[opener - 1] == "!") else opener


def elide_data_urls(text: str, context: str = "source") -> str:
    """Replace inline base64 data URLs (and balanced Markdown wrappers) with deterministic placeholders."""
    if ";base64," not in text.lower():
        return text
    out: List[str] = []
    cursor = 0
    matched_any = False
    for match in _DATA_URL_ATOM.finditer(text):
        matched_any = True
        url_start, url_end = match.start(), match.end()
        mime = match.group(1) or ""
        payload = match.group(2) or ""
        closer = match.group(3)
        marker = _ELIDED_MARKER_RE.search(payload)
        is_atom = (
            context == "archive"
            or marker is not None
            or bool(_CANONICAL_BASE64.match(payload))
            or len(payload) >= _DAMAGED_PAYLOAD_MIN_CHARS
        )
        if not is_atom:
            out.append(text[cursor:url_end])
            cursor = url_end
            continue
        if marker is not None:
            digits = re.search(r"\d+", marker.group(0))
            b64_chars = len(payload) - len(marker.group(0)) + (int(digits.group(0)) if digits else 0)
        else:
            b64_chars = len(payload)
        placeholder = f"[data URL omitted: {mime}, {b64_chars} base64 chars]"
        found_opener = _adjacent_markdown_opener_start(text, url_start, cursor)
        opener_start = found_opener if (found_opener is not None and found_opener >= cursor) else None
        emit_start = opener_start if opener_start is not None else url_start
        out.append(text[cursor:emit_start])
        if opener_start is not None and closer is not None:
            out.append(placeholder)
        else:
            opener = text[opener_start:url_start] if opener_start is not None else ""
            out.append(opener)
            out.append(placeholder)
            if closer:
                out.append(closer)
        cursor = url_end
    if not matched_any:
        return text
    out.append(text[cursor:])
    return "".join(out)


def serialize_conversation(
    messages: Sequence[Dict[str, Any]],
    *,
    tool_result_max_chars: int = TOOL_RESULT_MAX_CHARS,
    tool_arg_max_chars: int = TOOL_ARG_MAX_CHARS,
    tool_call_max_chars: int = TOOL_CALL_MAX_CHARS,
    head_ratio: float = TRUNCATE_HEAD_RATIO,
    dim_tool_results: bool = True,
    include_thinking: bool = True,
) -> str:
    """Serialize LLM messages into snapcompact's scoped transcript (`¶user:`, `¶think:`, `¶ai:`, `¶call:`)."""
    parts: List[str] = []
    last_prefix: Optional[str] = None

    def push_part(prefix: str, content: str) -> None:
        nonlocal last_prefix
        if parts and last_prefix == prefix:
            sep = "" if (parts[-1].endswith("\n") or content.startswith("\n")) else "\n"
            parts[-1] += sep + content
        else:
            parts.append(prefix + content)
            last_prefix = prefix

    useless_call_ids: Set[str] = set()
    result_text_by_call_id: Dict[str, str] = {}
    for msg in messages:
        if msg.get("role") != "toolResult":
            continue
        cid = msg.get("toolCallId") or ""
        if msg.get("useless") is True and msg.get("isError") is not True:
            useless_call_ids.add(cid)
            continue
        blocks = msg.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if text:
            result_text_by_call_id[cid] = text

    def render_result_block(raw_text: str) -> str:
        body = truncate_for_summary(elide_data_urls(strip_dim_markers(raw_text)), tool_result_max_chars, head_ratio)
        inner = f"{DIM_ON}{body}{DIM_OFF}" if dim_tool_results else body
        return f"<out>\n{inner}\n</out>"

    merged_call_ids: Set[str] = set()

    for msg in messages:
        role = msg.get("role")
        if role == "user":
            raw = msg.get("content")
            if isinstance(raw, str):
                content = raw
            elif isinstance(raw, list):
                content = "".join(b.get("text", "") for b in raw if isinstance(b, dict) and b.get("type") == "text")
            else:
                content = ""
            if content:
                push_part("¶user:", strip_dim_markers(content))
        elif role == "assistant":
            pending_thinking: List[str] = []
            pending_text: List[str] = []

            def flush_assistant() -> None:
                if pending_thinking:
                    push_part("¶think:", "\n".join(pending_thinking))
                if pending_text:
                    push_part("¶ai:", "\n".join(pending_text))
                pending_thinking.clear()
                pending_text.clear()

            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    txt = strip_dim_markers(block.get("text") or "")
                    if txt.strip():
                        pending_text.append(txt)
                elif btype == "thinking":
                    if not include_thinking:
                        continue
                    th = strip_dim_markers(block.get("thinking") or "")
                    if th.strip():
                        pending_thinking.append(th)
                elif btype == "toolCall":
                    cid = block.get("id") or ""
                    if cid in useless_call_ids:
                        continue
                    flush_assistant()
                    raw_args = block.get("arguments")
                    args: Dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
                    b_intent = block.get("intent")
                    a_intent = args.get("intent")
                    raw_intent = b_intent if isinstance(b_intent, str) else (a_intent if isinstance(a_intent, str) else "")
                    intent = re.sub(r"\s+", " ", strip_dim_markers(raw_intent)).strip()
                    arg_pairs: List[str] = []
                    for k, v in args.items():
                        if k == "intent":
                            continue
                        val_str = json.dumps(v, ensure_ascii=False)
                        val_str = truncate_for_summary(elide_data_urls(val_str), tool_arg_max_chars, head_ratio)
                        arg_pairs.append(f"{k}={val_str}")
                    args_str = truncate_for_summary(", ".join(arg_pairs), tool_call_max_chars, head_ratio)
                    first_line = f"{block.get('name', '')}({args_str})"
                    if intent:
                        first_line += f"//{intent}"
                    lines = [first_line]
                    if cid in result_text_by_call_id:
                        merged_call_ids.add(cid)
                        lines.append(render_result_block(result_text_by_call_id[cid]))
                    push_part("¶call:", "\n".join(lines))
            flush_assistant()
        elif role == "toolResult":
            cid = msg.get("toolCallId") or ""
            if cid in useless_call_ids or cid in merged_call_ids:
                continue
            if cid in result_text_by_call_id:
                push_part("¶call:", "\n" + render_result_block(result_text_by_call_id[cid]))

    return "\n\n".join(parts)


# ============================================================================
# Text Normalization & Stopword Dimming
# ============================================================================

_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_LINE_BREAK_CHARS = frozenset("\n\r\u2028\u2029")
_EDGE_RUNS_RE = re.compile(r"^[ \u2588]+|[ \u2588]+$")

CHAR_FOLD: Dict[str, str] = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"',
    "\u2032": "'", "\u2033": '"', "\u2035": "'", "\u2036": '"',
    "\u2039": "<", "\u203a": ">",
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-",
    "\u2212": "-", "\u2044": "/",
    "\u2024": ".", "\u2025": "..", "\u2026": "...", "\u22ef": "...",
    "\u2022": "*", "\u2023": "*", "\u2043": "-", "\u2219": "*",
    "\u25cf": "*", "\u25a0": "*", "\u25aa": "*",
    "\u2190": "<-", "\u2191": "^", "\u2192": "->", "\u2193": "v", "\u2194": "<->",
    "\u21d0": "<=", "\u21d2": "=>", "\u21d4": "<=>",
    "\u2713": "v", "\u2714": "v", "\u2717": "x", "\u2718": "x",
}

EMOJI_FOLD: Dict[str, str] = {
    "\u2705": "[OK]", "\u2611": "[OK]", "\u2714": "[OK]",
    "\u274c": "[FAIL]", "\u274e": "[FAIL]", "\u2716": "[FAIL]",
    "\u26a0": "[WARN]", "\U0001f6a8": "[ALERT]", "\u2139": "[INFO]",
    "\U0001f41b": "[BUG]", "\U0001f4a5": "[CRASH]", "\U0001f525": "[HOT]",
    "\U0001f512": "[LOCK]", "\U0001f513": "[UNLOCK]",
    "\U0001f4c1": "[DIR]", "\U0001f4c2": "[DIR]",
    "\U0001f4c4": "[FILE]", "\U0001f4dd": "[NOTE]",
    "\U0001f9ea": "[TEST]", "\u23f3": "[WAIT]", "\u231b": "[WAIT]",
    "\U0001f680": "[RUN]",
}

STOPWORDS: Set[str] = set(
    "the a an and or of to in on at as is are was were be been by for with that this it its from had has have not but "
    "he she his her they their them which also who whom when where while will would could should there then than "
    "into over under about after before between during each such these those some most more other only same so".split()
)
_ALPHA_RUN_RE = re.compile(r"[a-zA-Z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff]+")
_DIM_SPLIT_RE = re.compile(r"([\u000e\u000f])")


def _is_ascii_or_latin1(cp: int) -> bool:
    return (0x20 <= cp < 0x7F) or (0xA0 <= cp <= 0xFF)


def _is_pictograph(ch: str) -> bool:
    cp = ord(ch)
    if cp in (0xFE0E, 0xFE0F, 0x200D):
        return True
    if 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2300 <= cp <= 0x23FF:
        return unicodedata.category(ch) == "So"
    return False


def _fold_to_ascii(ch: str) -> Optional[str]:
    decomposed = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.category(c).startswith("M"))
    if decomposed == ch or not decomposed:
        return None
    out: List[str] = []
    for part in decomposed:
        if _is_ascii_or_latin1(ord(part)):
            out.append(part)
        elif part in CHAR_FOLD:
            out.append(CHAR_FOLD[part])
        else:
            return None
    return "".join(out)


def _collapse_whitespace(text: str) -> str:
    if "\x1b" in text:
        text = _ANSI_RE.sub("", text)
    out: List[str] = []
    run_has_break = False
    run_has_space = False
    in_run = False
    for ch in text:
        is_cf = unicodedata.category(ch) == "Cf"
        if ch.isspace() or is_cf:
            in_run = True
            if ch in _LINE_BREAK_CHARS:
                run_has_break = True
            elif not is_cf:
                run_has_space = True
        else:
            if in_run:
                if run_has_break:
                    out.append(NEWLINE_GLYPH)
                elif run_has_space:
                    out.append(" ")
                in_run = run_has_break = run_has_space = False
            out.append(ch)
    if in_run:
        if run_has_break:
            out.append(NEWLINE_GLYPH)
        elif run_has_space:
            out.append(" ")
    return _EDGE_RUNS_RE.sub("", "".join(out))


def normalize(text: str) -> str:
    """Strip ANSI, collapse whitespace runs (line breaks -> `NEWLINE_GLYPH`), fold symbols & status emoji."""
    collapsed = _collapse_whitespace(text)
    out: List[str] = []
    for ch in collapsed:
        cp = ord(ch)
        if _is_ascii_or_latin1(cp) or ch in (DIM_ON, DIM_OFF, NEWLINE_GLYPH):
            out.append(ch)
            continue
        if ch in EMOJI_FOLD:
            out.append(EMOJI_FOLD[ch])
            continue
        if ch in CHAR_FOLD:
            out.append(CHAR_FOLD[ch])
            continue
        if 0x2500 <= cp <= 0x257F:
            out.append("|" if cp in (0x2502, 0x2503) else ("-" if cp in (0x2500, 0x2501) else "+"))
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Mn", "Me", "Cs") or _is_pictograph(ch):
            continue
        folded = _fold_to_ascii(ch)
        if folded is not None:
            out.append(folded)
        else:
            out.append(ch)
    return _EDGE_RUNS_RE.sub("", re.sub(r" +", " ", "".join(out)))


def dim_stopwords(text: str) -> str:
    """Wrap stopwords outside existing dim spans in `DIM_ON` / `DIM_OFF`."""
    parts = _DIM_SPLIT_RE.split(text)
    dim = False
    out: List[str] = []
    for part in parts:
        if part == DIM_ON:
            dim = True
            out.append(part)
        elif part == DIM_OFF:
            dim = False
            out.append(part)
        elif dim:
            out.append(part)
        else:
            out.append(_ALPHA_RUN_RE.sub(lambda m: f"{DIM_ON}{m.group(0)}{DIM_OFF}" if m.group(0).lower() in STOPWORDS else m.group(0), part))
    return "".join(out)


# ============================================================================
# Cell Pagination & Archive Layout
# ============================================================================


def is_wide_code_point(cp: int) -> bool:
    return (
        0x1100 <= cp <= 0x115F or 0x2E80 <= cp <= 0x2EFF or 0x2F00 <= cp <= 0x2FDF
        or 0x3000 <= cp <= 0x303E or 0x3041 <= cp <= 0x33FF or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF or 0xA000 <= cp <= 0xA4CF or 0xAC00 <= cp <= 0xD7A3
        or 0xF900 <= cp <= 0xFAFF or 0xFE30 <= cp <= 0xFE4F or 0xFF00 <= cp <= 0xFF60
        or 0xFFE0 <= cp <= 0xFFE6 or 0x20000 <= cp <= 0x2FFFD or 0x30000 <= cp <= 0x3FFFD
    )


def _char_cells(ch: str, wide_cells: bool) -> int:
    if ch in (DIM_ON, DIM_OFF):
        return 0
    return 2 if (wide_cells and is_wide_code_point(ord(ch))) else 1


def _uses_wide_cells(shape: Shape) -> bool:
    return shape.font != "silver"


def _cell_length(text: str, wide_cells: bool) -> int:
    return sum(_char_cells(ch, wide_cells) for ch in text)


def _slice_cells(text: str, width: int, wide_cells: bool) -> str:
    cells = 0
    out: List[str] = []
    placed = False
    for ch in text:
        w = _char_cells(ch, wide_cells)
        if placed and cells + w > width:
            break
        out.append(ch)
        cells += w
        if w > 0:
            placed = True
    return "".join(out)


def paginate_cells(text: str, capacity: int, cols: int, wide_cells: bool) -> List[str]:
    pages: List[str] = []
    start = 0
    cell = 0
    has_cell = False
    for i, ch in enumerate(text):
        w = _char_cells(ch, wide_cells)
        if w == 0:
            continue
        at = cell
        if w == 2 and cols >= 2 and at % cols == cols - 1:
            at += 1
        if has_cell and at + w > capacity:
            pages.append(text[start:i])
            start = i
            at = 0
        cell = at + w
        has_cell = True
    if has_cell:
        pages.append(text[start:])
    return pages


def wrap(text: str, width: int, wide_cells: bool = False) -> List[str]:
    lines: List[str] = []
    cur = ""
    cur_cells = 0
    for token in text.split():
        word = token
        word_cells = _cell_length(word, wide_cells)
        while word_cells > width:
            if cur:
                lines.append(cur)
                cur = ""
                cur_cells = 0
            head = _slice_cells(word, width, wide_cells)
            lines.append(head)
            word = word[len(head):]
            word_cells = _cell_length(word, wide_cells)
        if not cur:
            cur = word
            cur_cells = word_cells
        elif cur_cells + 1 + word_cells <= width:
            cur += " " + word
            cur_cells += 1 + word_cells
        else:
            lines.append(cur)
            cur = word
            cur_cells = word_cells
    if cur:
        lines.append(cur)
    return lines


def _doc_pages(normalized: str, geo: Geometry, wide_cells: bool) -> List[str]:
    lines = wrap(normalized, geo.cols, wide_cells)
    per_page = 2 * geo.rows
    return ["\n".join(lines[i:i + per_page]) for i in range(0, len(lines), per_page)]


@dataclass
class _PlanFrame:
    text: str
    shape: Shape


@dataclass
class _ArchiveLayout:
    frames: List[_PlanFrame]
    text_head: str
    text_tail: str
    kept_text: str
    truncated_chars: int


def plan_archive(text: str, high: Shape, low: Shape, max_frames: int) -> _ArchiveLayout:
    """Lay out archive text: verbatim `textHead` + imaged middle (foveated when overflowing) + verbatim `textTail`."""
    geo_hi = geometry(high)
    edge_cap = TEXT_EDGE_PAGES * geo_hi.capacity
    if len(text) <= 2 * edge_cap:
        return _ArchiveLayout(frames=[], text_head=text, text_tail="", kept_text=text, truncated_chars=0)
    if max_frames < 1:
        text_head = text[:edge_cap]
        text_tail = text[len(text) - edge_cap:]
        return _ArchiveLayout(
            frames=[], text_head=text_head, text_tail=text_tail,
            kept_text=text_head + text_tail, truncated_chars=len(text) - len(text_head) - len(text_tail),
        )

    text_head = text[:edge_cap]
    text_tail = text[len(text) - edge_cap:]
    image_text = text[edge_cap:len(text) - edge_cap]
    if not image_text:
        return _ArchiveLayout(frames=[], text_head=text, text_tail="", kept_text=text, truncated_chars=0)

    if high.columns == 2:
        pages = _doc_pages(image_text, geo_hi, _uses_wide_cells(high))
        kept = pages
        truncated_chars = 0
        if len(pages) > max_frames:
            dropped = pages[1:len(pages) - (max_frames - 1)]
            truncated_chars = sum(len(p) for p in dropped)
            kept = pages[:1] + pages[len(pages) - (max_frames - 1):]
        flat = " ".join(p.replace("\n", " ") for p in kept)
        return _ArchiveLayout(
            frames=[_PlanFrame(p, high) for p in kept],
            text_head=text_head, text_tail=text_tail,
            kept_text=text_head + flat + text_tail, truncated_chars=truncated_chars,
        )

    hi_pages = paginate_cells(image_text, geo_hi.capacity, geo_hi.cols, _uses_wide_cells(high))
    if len(hi_pages) <= max_frames:
        return _ArchiveLayout(
            frames=[_PlanFrame(p, high) for p in hi_pages],
            text_head=text_head, text_tail=text_tail,
            kept_text=text_head + image_text + text_tail, truncated_chars=0,
        )

    geo_lo = geometry(low)
    image_edge_frames = min(HQ_EDGE_FRAMES, (max_frames - 1) // 2)
    head_pages = hi_pages[:image_edge_frames]
    tail_pages = hi_pages[len(hi_pages) - image_edge_frames:] if image_edge_frames > 0 else []
    image_head = "".join(head_pages)
    image_tail = "".join(tail_pages)
    middle_source = image_text[len(image_head):len(image_text) - len(image_tail)]
    middle_pages = paginate_cells(middle_source, geo_lo.capacity, geo_lo.cols, _uses_wide_cells(low))
    middle_budget = max_frames - 2 * image_edge_frames
    truncated_chars = 0
    middle_text = middle_source
    if len(middle_pages) > middle_budget:
        dropped = "".join(middle_pages[:len(middle_pages) - middle_budget])
        truncated_chars = len(dropped)
        middle_text = middle_source[len(dropped):]
        middle_pages = middle_pages[len(middle_pages) - middle_budget:]
    return _ArchiveLayout(
        frames=[_PlanFrame(p, high) for p in head_pages]
        + [_PlanFrame(p, low) for p in middle_pages]
        + [_PlanFrame(p, high) for p in tail_pages],
        text_head=text_head, text_tail=text_tail,
        kept_text=text_head + image_head + middle_text + image_tail + text_tail,
        truncated_chars=truncated_chars,
    )


# ============================================================================
# Pure-Stdlib Bitmap PNG Frame Renderer
# ============================================================================

# Indexed palette matching Oh My Pi's native renderer:
# 0 = white bg, 1..6 = six sentence hues, 7 = black ink, 8 = pale-yellow repeat band, 9 = dim gray ink
_PALETTE: Tuple[Tuple[int, int, int], ...] = (
    (255, 255, 255),
    (109, 2, 2),
    (109, 53, 2),
    (24, 109, 2),
    (2, 109, 109),
    (2, 32, 109),
    (75, 2, 109),
    (0, 0, 0),
    (255, 247, 194),
    (128, 128, 128),
)
_PLTE_DATA = b"".join(bytes(rgb) for rgb in _PALETTE)
_INK_COLORS = 6
_INK_BLACK = 7
_BG_REPEAT = 8
_INK_DIM = 9

# Compact 5x7 ASCII bitmap font (7 rows per glyph, 5 MSB-left bits per row; 0x20..0x7E + pilcrow 0xB6).
_FONT_5X7: Dict[int, Tuple[int, ...]] = {
    0x20: (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    0x21: (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),
    0x22: (0x0A, 0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00),
    0x23: (0x0A, 0x0A, 0x1F, 0x0A, 0x1F, 0x0A, 0x0A),
    0x24: (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),
    0x25: (0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03),
    0x26: (0x0C, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0D),
    0x27: (0x04, 0x04, 0x08, 0x00, 0x00, 0x00, 0x00),
    0x28: (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    0x29: (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    0x2A: (0x00, 0x04, 0x15, 0x0E, 0x15, 0x04, 0x00),
    0x2B: (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    0x2C: (0x00, 0x00, 0x00, 0x00, 0x04, 0x04, 0x08),
    0x2D: (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    0x2E: (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    0x2F: (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),
    0x30: (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    0x31: (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    0x32: (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    0x33: (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    0x34: (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    0x35: (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    0x36: (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    0x37: (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    0x38: (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    0x39: (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    0x3A: (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    0x3B: (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x04, 0x08),
    0x3C: (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),
    0x3D: (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    0x3E: (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),
    0x3F: (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),
    0x40: (0x0E, 0x11, 0x01, 0x0D, 0x15, 0x15, 0x0E),
    0x41: (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    0x42: (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    0x43: (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    0x44: (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    0x45: (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    0x46: (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    0x47: (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    0x48: (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    0x49: (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    0x4A: (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    0x4B: (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    0x4C: (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    0x4D: (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    0x4E: (0x11, 0x11, 0x19, 0x15, 0x13, 0x11, 0x11),
    0x4F: (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    0x50: (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    0x51: (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    0x52: (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    0x53: (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    0x54: (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    0x55: (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    0x56: (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    0x57: (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    0x58: (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    0x59: (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    0x5A: (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    0x5B: (0x0E, 0x08, 0x08, 0x08, 0x08, 0x08, 0x0E),
    0x5C: (0x10, 0x10, 0x08, 0x04, 0x02, 0x01, 0x01),
    0x5D: (0x0E, 0x02, 0x02, 0x02, 0x02, 0x02, 0x0E),
    0x5E: (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),
    0x5F: (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    0x60: (0x08, 0x04, 0x02, 0x00, 0x00, 0x00, 0x00),
    0x61: (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),
    0x62: (0x10, 0x10, 0x16, 0x19, 0x11, 0x11, 0x1E),
    0x63: (0x00, 0x00, 0x0E, 0x10, 0x10, 0x11, 0x0E),
    0x64: (0x01, 0x01, 0x0D, 0x13, 0x11, 0x11, 0x0F),
    0x65: (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),
    0x66: (0x06, 0x09, 0x08, 0x1C, 0x08, 0x08, 0x08),
    0x67: (0x00, 0x0F, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    0x68: (0x10, 0x10, 0x16, 0x19, 0x11, 0x11, 0x11),
    0x69: (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),
    0x6A: (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),
    0x6B: (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    0x6C: (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    0x6D: (0x00, 0x00, 0x1A, 0x15, 0x15, 0x11, 0x11),
    0x6E: (0x00, 0x00, 0x16, 0x19, 0x11, 0x11, 0x11),
    0x6F: (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),
    0x70: (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),
    0x71: (0x00, 0x00, 0x0D, 0x13, 0x0F, 0x01, 0x01),
    0x72: (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),
    0x73: (0x00, 0x00, 0x0E, 0x10, 0x0E, 0x01, 0x1E),
    0x74: (0x08, 0x08, 0x1C, 0x08, 0x08, 0x09, 0x06),
    0x75: (0x00, 0x00, 0x11, 0x11, 0x11, 0x13, 0x0D),
    0x76: (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),
    0x77: (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),
    0x78: (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),
    0x79: (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    0x7A: (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),
    0x7B: (0x02, 0x04, 0x04, 0x08, 0x04, 0x04, 0x02),
    0x7C: (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    0x7D: (0x08, 0x04, 0x04, 0x02, 0x04, 0x04, 0x08),
    0x7E: (0x00, 0x00, 0x08, 0x15, 0x02, 0x00, 0x00),
    0xB6: (0x0F, 0x15, 0x15, 0x0D, 0x05, 0x05, 0x05),  # ¶
}

_GLYPH_CACHE: Dict[Tuple[int, int, int], Tuple[bytes, ...]] = {}


def _glyph_rows(cp: int, ink: int, bg: int) -> Tuple[bytes, ...]:
    key = (cp, ink, bg)
    cached = _GLYPH_CACHE.get(key)
    if cached is not None:
        return cached
    bits = _FONT_5X7.get(cp) or _FONT_5X7[0x3F]
    rows = tuple(
        bytes(ink if (row_mask & (1 << (4 - x))) else bg for x in range(5))
        for row_mask in bits
    )
    _GLYPH_CACHE[key] = rows
    return rows


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _encode_indexed_png(width: int, height: int, rows: Sequence[bytearray]) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    raw = bytearray()
    for row in rows:
        raw.append(0)  # PNG filter type 0 (None)
        raw.extend(row)
    idat = zlib.compress(bytes(raw), level=1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"PLTE", _PLTE_DATA)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _rendered_chars(text: str, shape: Shape, geo: Geometry) -> int:
    if shape.columns == 2:
        visible = len(text) - len(_DIM_MARKERS_RE.findall(text)) - text.count("\n")
        return min(visible, geo.capacity)
    wide = _uses_wide_cells(shape)
    cell = 0
    count = 0
    for ch in text:
        w = _char_cells(ch, wide)
        if w == 0:
            continue
        at = cell
        if w == 2 and geo.cols >= 2 and at % geo.cols == geo.cols - 1:
            at += 1
        if at + w > geo.capacity:
            break
        cell = at + w
        count += 1
    return count


def render_frame(text: str, shape: Shape, size: Optional[int] = None) -> Dict[str, Any]:
    """Rasterize one page of normalized text to a base64 PNG frame."""
    width = shape.frame_size if size is None else size
    geo = geometry(shape, width)
    chars = _rendered_chars(text, shape, geo)
    cw, ch_px = shape.cell_width, shape.cell_height
    rep = shape.line_repeat
    wide = _uses_wide_cells(shape)

    # Place (col, row, cp, ink) entries in grid coordinates.
    placed: List[Tuple[int, int, int, int]] = []
    max_row = 0
    dim = False
    sent_idx = 0
    sent_pending = False

    def current_ink() -> int:
        if dim:
            return _INK_DIM
        if shape.variant == "sent":
            return 1 + (sent_idx % _INK_COLORS)
        return _INK_BLACK

    if shape.columns == 2:
        col_gap = geo.cols + DOC_GUTTER
        for li, line in enumerate(text.split("\n")):
            if li >= 2 * geo.rows:
                break
            r = li if li < geo.rows else (li - geo.rows)
            col_off = 0 if li < geo.rows else col_gap
            c = 0
            for ch in line:
                if ch == DIM_ON:
                    dim = True
                    continue
                if ch == DIM_OFF:
                    dim = False
                    continue
                w = _char_cells(ch, wide)
                if c + w > geo.cols:
                    break
                if sent_pending and not ch.isspace():
                    sent_idx += 1
                    sent_pending = False
                placed.append((col_off + c, r, ord(ch), _INK_BLACK if ch == NEWLINE_GLYPH else current_ink()))
                if ch in ".!?":
                    sent_pending = True
                if r > max_row:
                    max_row = r
                c += w
    else:
        cell = 0
        for ch in text:
            if ch == DIM_ON:
                dim = True
                continue
            if ch == DIM_OFF:
                dim = False
                continue
            w = _char_cells(ch, wide)
            if w == 2 and geo.cols >= 2 and cell % geo.cols == geo.cols - 1:
                cell += 1
            if cell + w > geo.capacity:
                break
            r, c = divmod(cell, geo.cols)
            if sent_pending and not ch.isspace() and ch != NEWLINE_GLYPH:
                sent_idx += 1
                sent_pending = False
            placed.append((c, r, ord(ch), _INK_BLACK if ch == NEWLINE_GLYPH else current_ink()))
            if ch in ".!?":
                sent_pending = True
            if r > max_row:
                max_row = r
            cell += w

    used_rows = (max_row + 1) if placed else 1
    height = max(64, min(width, used_rows * ch_px * rep))
    canvas = [bytearray(width) for _ in range(height)]

    # Pre-fill pale highlight band for repeated copies (line_repeat > 1).
    if rep > 1:
        band = bytes([_BG_REPEAT]) * width
        for r in range(used_rows):
            for copy_i in range(1, rep):
                y0 = (r * rep + copy_i) * ch_px
                for dy in range(ch_px):
                    if y0 + dy < height:
                        canvas[y0 + dy][:] = band

    gw = min(5, cw)
    gh = min(7, ch_px)
    y_pad = max(0, (ch_px - gh) // 2)
    full_block_row = bytes([_INK_BLACK]) * cw

    for c, r, cp, ink in placed:
        x0 = c * cw
        if x0 + gw > width:
            continue
        for copy_i in range(rep):
            y0 = (r * rep + copy_i) * ch_px
            if y0 >= height:
                continue
            if cp == 0x2588:
                end_x = min(width, x0 + cw)
                seg = full_block_row[:end_x - x0]
                for dy in range(ch_px):
                    if y0 + dy < height:
                        canvas[y0 + dy][x0:end_x] = seg
            elif cp != 0x20:
                bg = _BG_REPEAT if copy_i > 0 else 0
                grows = _glyph_rows(cp, ink, bg)
                for dy in range(gh):
                    yy = y0 + y_pad + dy
                    if yy < height:
                        canvas[yy][x0:x0 + gw] = grows[dy][:gw]

    png_bytes = _encode_indexed_png(width, height, canvas)
    frame: Dict[str, Any] = {
        "data": base64.b64encode(png_bytes).decode("ascii"),
        "mimeType": "image/png",
        "cols": geo.cols,
        "rows": geo.rows,
        "chars": chars,
        "font": shape.font,
        "variant": shape.variant,
        "lineRepeat": shape.line_repeat,
    }
    if shape.columns == 2:
        frame["columns"] = 2
    if shape.stopword_dim:
        frame["stopwordDim"] = True
    if shape.image_detail:
        frame["detail"] = shape.image_detail
    return frame


# ============================================================================
# Summary Template, Thinking Scrubbing & Context Views
# ============================================================================

_SECTION_START_RE = re.compile(rf"(?:^|(?<=[\n{NEWLINE_GLYPH}]))(?=¶(?:user|think|ai|call):)")
_TRAILING_BREAKS_RE = re.compile(rf"[\n{NEWLINE_GLYPH}]+$")
_LEGEND_REASONING_RE = re.compile(
    r"`¶user:`, `¶think:`, (`¶ai:`, (?:and )?`¶call:`:? (?:open )?user, )assistant reasoning, "
)


def _split_sections(text: str) -> List[str]:
    starts = [m.start() for m in _SECTION_START_RE.finditer(text)]
    if not starts:
        return [text]
    out: List[str] = []
    if starts[0] > 0:
        out.append(text[:starts[0]])
    for i, pos in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        out.append(text[pos:end])
    return out


def render_summary(
    *,
    frame_count: int = 0,
    doc_columns: bool = False,
    cols: Any = 0,
    rows: int = 0,
    sentence_ink: bool = False,
    stopword_dimmed: bool = False,
    line_repeated: bool = False,
    truncated_chars: int = 0,
    included_previous_summary: bool = False,
    files: Optional[str] = None,
    include_thinking: bool = True,
) -> str:
    """Render Oh My Pi's `snapcompact-summary.md` template."""
    lines = [
        "Resume prior conversation. Earlier turns archived under HISTORY below, oldest→newest. Read HISTORY fully; continue the live conversation following it.",
        "",
        "Archived transcript scopes:",
        "- `¶user:`, `¶think:`, `¶ai:`, `¶call:`: user, assistant reasoning, assistant reply, tool call."
        if include_thinking
        else "- `¶user:`, `¶ai:`, `¶call:`: user, assistant reply, tool call.",
        "- Unprefixed following lines: current scope. Consecutive same-kind blocks omit repeated prefix.",
        "- Tool call: `¶call:name(args)//intent`; trailing `//intent` optional. `<out>…</out>`: tool output.",
        "",
        "Reading HISTORY:",
        "- Plain text: verbatim transcript; rely on it exactly.",
    ]
    if frame_count:
        lines.append(
            "- Some middle sections: images, not text. Each image: one page of that transcript, in reading order between marked delimiters. Solid black cell: newline; runs of spaces collapse to one."
        )
        if doc_columns:
            lines.append(
                f"  - Frame: two side-by-side columns, each {cols} characters wide, up to {rows} rows tall; read left top→bottom, then right."
            )
        else:
            lines.append(
                f"  - Frame: one grid {cols} characters wide, up to {rows} rows tall; read left→right, top→bottom. No word wrap; words may break across rows."
            )
        if sentence_ink:
            lines.append("  - Ink: six colors, one per sentence.")
        if stopword_dimmed:
            lines.append("  - Function words: dim gray; content words: full ink.")
        if line_repeated:
            lines.append("  - Each line printed twice (white, then pale-yellow band); copies identical.")
    if included_previous_summary:
        lines.append("- HISTORY opens with a condensed digest of still-older context predating archived turns.")
    if truncated_chars:
        lines.append(f"- About {truncated_chars} characters of older middle history dropped to fit archive budget.")
    lines.append(
        "- If an exact earlier detail matters and a section is unclear, re-derive from workspace (re-read files, re-run commands), rather than guess."
    )
    lines.append("")
    if files:
        lines.append("FILES")
        lines.append("===================")
        lines.append(files)
    lines.append("HISTORY")
    lines.append("===================")
    return "\n".join(lines)


def strip_thinking_sections(text: str) -> str:
    """Drop every `¶think:` section outside dimmed `<out>` bodies."""
    pieces = _split_sections(text)
    sections: List[str] = []
    dim_open = False
    for piece in pieces:
        if dim_open and sections:
            sections[-1] += piece
        else:
            sections.append(piece)
        on = piece.rfind(DIM_ON)
        off = piece.rfind(DIM_OFF)
        if on != off:
            dim_open = on > off
    kept = [s for s in sections if not s.startswith(THINK_LABEL)]
    if len(kept) == len(sections):
        return text
    stripped = "".join(kept)
    if sections and sections[-1].startswith(THINK_LABEL):
        stripped = _TRAILING_BREAKS_RE.sub("", stripped)
    return stripped


def text_without_thinking(text: str) -> str:
    return _LEGEND_REASONING_RE.sub(r"`¶user:`, \1", strip_thinking_sections(text))


def summary_includes_thinking(summary: str) -> bool:
    return THINK_LABEL in summary


def archive_includes_thinking(summary: str, archive: Dict[str, Any]) -> bool:
    if summary_includes_thinking(summary):
        return True
    candidates = [archive.get("text") or archive.get("textHead")]
    if archive.get("text") is None:
        candidates.append(archive.get("textTail"))
    return any(isinstance(t, str) and THINK_LABEL in t and strip_thinking_sections(t) != t for t in candidates)


def _unscoped_tail_length(archive: Dict[str, Any]) -> int:
    tail = archive.get("textTail") or ""
    m = _SECTION_START_RE.search(tail)
    return len(tail) if m is None else m.start()


def _source_for_reader_without_thinking(archive: Dict[str, Any]) -> str:
    if archive.get("text"):
        return str(archive["text"])
    parts = [p for p in (archive.get("textHead"), (archive.get("textTail") or "")[_unscoped_tail_length(archive):]) if p]
    return NEWLINE_GLYPH.join(parts)


def view_summary(summary: str, rendered: str, drop_thinking: bool) -> str:
    if summary.rstrip().endswith(HISTORY_SECTION_HEAD):
        return rendered
    own = (text_without_thinking(summary) if drop_thinking else summary).strip()
    return f"{own}\n\n{rendered}" if own else rendered


def _summary_file_section(summary: str) -> Optional[str]:
    start = summary.find(FILES_SECTION_HEAD)
    end = summary.rfind(HISTORY_SECTION_HEAD)
    if start < 0 or end < start:
        return None
    files = _TRAILING_BREAKS_RE.sub("", summary[start + len(FILES_SECTION_HEAD):end])
    return files or None


def _keep_ends(archive: Dict[str, Any], max_chars: int) -> Dict[str, Any]:
    total = int(archive.get("totalChars") or 0)
    if total <= max_chars:
        return archive
    head = archive.get("textHead") or ""
    tail = archive.get("textTail") or ""
    if not tail:
        head_chars = math.ceil(max_chars / 2)
        tail_chars = max_chars - head_chars
        tail = head[len(head) - tail_chars:] if tail_chars > 0 else ""
        head = head[:head_chars]
    else:
        head_chars = min(len(head), max(math.ceil(max_chars / 2), max_chars - len(tail)))
        tail_chars = min(len(tail), max_chars - head_chars)
        head = head[:head_chars]
        tail = tail[len(tail) - tail_chars:] if tail_chars > 0 else ""
    out = {k: v for k, v in archive.items() if k not in ("textHead", "textTail")}
    out["totalChars"] = len(head) + len(tail)
    out["truncatedChars"] = int(archive.get("truncatedChars") or 0) + total - len(head) - len(tail)
    if head:
        out["textHead"] = head
    if tail:
        out["textTail"] = tail
    return out


def view_without_thinking(summary: str, archive: Dict[str, Any],
                          details: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
    """Fail-closed view excluding assistant reasoning (`¶think:`) and image frames."""
    if not archive_includes_thinking(summary, archive):
        return summary, archive
    source = _source_for_reader_without_thinking(archive)
    text = text_without_thinking(source)
    head_chars = len(archive.get("textHead") or "")
    tail_chars = len(archive.get("textTail") or "")
    fits = head_chars + tail_chars >= len(text)
    text_head = text if fits else text[:head_chars]
    text_tail = "" if (fits or tail_chars == 0) else text[len(text) - tail_chars:]
    truncated_chars = int(archive.get("truncatedChars") or 0) + (0 if fits else len(text) - head_chars - tail_chars)
    files = (
        format_file_list(details.get("readFiles") or [], details.get("modifiedFiles") or [],
                         set(details.get("readSet") or []) if isinstance(details.get("readSet"), list) else None)
        if isinstance(details, dict) else (_summary_file_section(summary) or "")
    )
    rendered = (
        "No prior history."
        if not text_head and not files
        else render_summary(
            frame_count=0, truncated_chars=truncated_chars,
            included_previous_summary=text.startswith(PREVIOUS_SUMMARY_HEAD),
            files=files or None, include_thinking=False,
        )
    )
    new_archive: Dict[str, Any] = {
        "frames": [], "totalChars": len(text_head) + len(text_tail), "truncatedChars": truncated_chars,
    }
    if text:
        new_archive["text"] = text
    if text_head:
        new_archive["textHead"] = text_head
    if text_tail:
        new_archive["textTail"] = text_tail
    return view_summary(summary, rendered, True), new_archive


def view_without_frames(summary: str, archive: Dict[str, Any], *,
                        include_thinking: bool = True, max_chars: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
    """Plain-text view for models without image input (or when images are blocked)."""
    exclude_thinking = not include_thinking
    drop_thinking = exclude_thinking and archive_includes_thinking(summary, archive)
    tail = "" if archive.get("text") else (archive.get("textTail") or "")
    m_tail = _SECTION_START_RE.search(tail) if (exclude_thinking and tail) else None
    tail_start = (-1 if m_tail is None else m_tail.start()) if (exclude_thinking and tail) else 0
    fits = max_chars is None or int(archive.get("totalChars") or 0) <= max_chars
    if not archive.get("frames") and not drop_thinking and fits and tail_start == 0:
        return summary, archive

    scrub = text_without_thinking if drop_thinking else (lambda s: s)
    if archive.get("text"):
        text = scrub(str(archive["text"]))
        text_archive: Dict[str, Any] = {
            "frames": [], "totalChars": len(text), "truncatedChars": int(archive.get("truncatedChars") or 0),
            "text": text, "textHead": text,
        }
    else:
        kept_tail = "" if tail_start < 0 else tail[tail_start:]
        text_head = scrub(archive.get("textHead") or "")
        text_tail = scrub(kept_tail)
        framed_chars = sum(int(f.get("chars") or 0) for f in (archive.get("frames") or []))
        text_archive = {
            "frames": [], "totalChars": len(text_head) + len(text_tail),
            "truncatedChars": int(archive.get("truncatedChars") or 0) + framed_chars + len(tail) - len(kept_tail),
        }
        if text_head:
            text_archive["textHead"] = text_head
        if text_tail:
            text_archive["textTail"] = text_tail

    if max_chars is not None:
        text_archive = _keep_ends(text_archive, max(0, int(max_chars)))
    source = text_archive.get("text") or text_archive.get("textHead") or ""
    rendered = render_summary(
        frame_count=0, truncated_chars=int(text_archive.get("truncatedChars") or 0),
        included_previous_summary=source.startswith(PREVIOUS_SUMMARY_HEAD),
        files=_summary_file_section(summary),
        include_thinking=summary_includes_thinking(summary) and not drop_thinking,
    )
    return view_summary(summary, rendered, drop_thinking), text_archive


# ============================================================================
# Persisted Archive Helpers & History Block Reconstruction
# ============================================================================


def _validate_archive(candidate: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(candidate, dict):
        return None
    raw_frames = candidate.get("frames")
    frames = [
        f for f in (raw_frames if isinstance(raw_frames, list) else [])
        if isinstance(f, dict) and isinstance(f.get("data"), str) and f["data"]
        and isinstance(f.get("mimeType"), str)
        and isinstance(f.get("cols"), (int, float))
        and isinstance(f.get("rows"), (int, float))
        and isinstance(f.get("chars"), (int, float))
    ]
    text = candidate.get("text") if isinstance(candidate.get("text"), str) and candidate["text"] else None
    text_head = candidate.get("textHead") if isinstance(candidate.get("textHead"), str) and candidate["textHead"] else None
    text_tail = candidate.get("textTail") if isinstance(candidate.get("textTail"), str) and candidate["textTail"] else None
    if not frames and text is None and text_head is None and text_tail is None:
        return None
    out: Dict[str, Any] = {
        "frames": frames,
        "totalChars": int(candidate.get("totalChars") or 0),
        "truncatedChars": int(candidate.get("truncatedChars") or 0),
    }
    if text is not None:
        out["text"] = text
    if text_head is not None:
        out["textHead"] = text_head
    if text_tail is not None:
        out["textTail"] = text_tail
    return out


def get_preserved_archive(preserve_data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(preserve_data, dict):
        return None
    return _validate_archive(preserve_data.get(PRESERVE_KEY))


def strip_provider_compaction_preserve_data(preserve_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(preserve_data, dict):
        return {}
    return {k: v for k, v in preserve_data.items() if k not in PROVIDER_COMPACTION_PRESERVE_KEYS}


def _format_bytes(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    if n >= 1_000:
        return f"{n / 1_000:.1f} KB"
    return f"{n} B"


def _omitted_frame_notice(count: int, omitted_bytes: int) -> str:
    note = f" {_format_bytes(omitted_bytes)} of base64 exceeded the per-request snapcompact payload budget." if omitted_bytes > 0 else ""
    plural = "" if count == 1 else "s"
    return (
        "-------------- snapcompact image middle omitted\n"
        f"{count:,} archived image frame{plural} could not be included.{note} "
        "The compacted summary and visible text edges remain available.\n"
        "--------------"
    )


def _unavailable_frame_notice(count: int) -> str:
    plural = "" if count == 1 else "s"
    return f"-------------- {count:,} archived image frame{plural} unavailable here --------------"


def history_blocks(archive: Dict[str, Any], max_frame_data_bytes: Optional[int] = None) -> List[Dict[str, Any]]:
    """Build ordered LLM content blocks for an archive: `textHead` -> PNG frames -> `textTail`."""
    raw_frames = archive.get("frames") or []
    # Price newest-first so the most recent frames survive a byte-budget clamp.
    used_bytes = 0
    slots_rev: List[Tuple[str, Any]] = []
    for frame in reversed(raw_frames):
        data = frame.get("data") or ""
        if data.startswith(BLOB_REFERENCE_PREFIX):
            slots_rev.append(("unavailable", None))
            continue
        b = len(data)
        if max_frame_data_bytes is not None and used_bytes + b > max_frame_data_bytes:
            slots_rev.append(("budget", b))
            continue
        used_bytes += b
        slots_rev.append(("frame", frame))
    slots = list(reversed(slots_rev))

    middle: List[Dict[str, Any]] = []
    gap_kind: Optional[str] = None
    gap_count = 0
    gap_bytes = 0

    def flush_gap() -> None:
        nonlocal gap_kind, gap_count, gap_bytes
        if not gap_kind:
            return
        text = _unavailable_frame_notice(gap_count) if gap_kind == "unavailable" else _omitted_frame_notice(gap_count, gap_bytes)
        middle.append({"type": "text", "text": text})
        gap_kind = None
        gap_count = 0
        gap_bytes = 0

    for kind, val in slots:
        if kind == "frame":
            flush_gap()
            blk: Dict[str, Any] = {"type": "image", "data": val["data"], "mimeType": val["mimeType"]}
            if val.get("detail"):
                blk["detail"] = val["detail"]
            middle.append(blk)
        else:
            if gap_kind and gap_kind != kind:
                flush_gap()
            gap_kind = kind
            gap_count += 1
            if kind == "budget":
                gap_bytes += int(val or 0)
    flush_gap()

    has_images = any(b.get("type") == "image" for b in middle)
    has_omitted = any(b.get("type") == "text" for b in middle)
    blocks: List[Dict[str, Any]] = []
    if archive.get("textHead"):
        suffix = "\n-------------- imaged middle below\n" if has_images else ""
        blocks.append({"type": "text", "text": elide_data_urls(to_plain_text(archive["textHead"]), "archive") + suffix})
    blocks.extend(middle)
    if archive.get("textTail"):
        if has_images:
            prefix = "-------------- imaged middle above\n"
        elif int(archive.get("truncatedChars") or 0) > 0 or has_omitted:
            prefix = "\n-------------- middle history omitted above\n"
        else:
            prefix = ""
        tail = prefix + elide_data_urls(to_plain_text(archive["textTail"]), "archive")
        if blocks and blocks[-1].get("type") == "text":
            blocks[-1]["text"] += tail
        else:
            blocks.append({"type": "text", "text": tail})
    return blocks


# ============================================================================
# Compaction Entry Point
# ============================================================================


def compact(
    messages: Sequence[Dict[str, Any]],
    *,
    first_kept_entry_id: str,
    tokens_before: int,
    file_ops: FileOperations,
    previous_summary: Optional[str] = None,
    previous_preserve_data: Optional[Dict[str, Any]] = None,
    model: Optional[Dict[str, Any]] = None,
    shape: Optional[Shape] = None,
    variant: Optional[str] = None,
    frame_size: Optional[int] = None,
    max_frames: Optional[int] = None,
    include_thinking: Optional[bool] = None,
    dim_tool_results: bool = True,
) -> Dict[str, Any]:
    """Run deterministic local snapcompact compaction over LLM messages."""
    if not first_kept_entry_id:
        raise ValueError("First kept entry has no ID")

    inc_thinking = reader_includes_thinking(model) if include_thinking is None else bool(include_thinking)
    exclude_thinking = not inc_thinking
    serialized = serialize_conversation(messages, dim_tool_results=dim_tool_results, include_thinking=inc_thinking)

    prev_archive = get_preserved_archive(previous_preserve_data)
    if prev_archive is not None:
        if exclude_thinking:
            prev_raw = _source_for_reader_without_thinking(prev_archive)
        else:
            prev_raw = prev_archive.get("text") or NEWLINE_GLYPH.join(
                p for p in (prev_archive.get("textHead"), prev_archive.get("textTail")) if p
            )
    else:
        prev_raw = ""
    prev_healed = elide_data_urls(prev_raw, "archive")
    prev_text = text_without_thinking(prev_healed) if (exclude_thinking and prev_healed) else prev_healed
    has_prev_text = bool(prev_text)
    included_prev_summary = (not has_prev_text) and bool(previous_summary)

    base_shape = shape or resolve_shape(model, variant)
    fsize = frame_size if (frame_size and frame_size > 0) else base_shape.frame_size
    high = base_shape if fsize == base_shape.frame_size else Shape(
        font=base_shape.font, cell_width=base_shape.cell_width, cell_height=base_shape.cell_height,
        variant=base_shape.variant, line_repeat=base_shape.line_repeat, frame_size=fsize,
        stretch=base_shape.stretch, stopword_dim=base_shape.stopword_dim, columns=base_shape.columns,
        frame_token_estimate=base_shape.frame_token_estimate, image_detail=base_shape.image_detail,
    )
    low = dense_companion(high, (model or {}).get("api"))
    geo = geometry(high)
    cap_frames = max(0, min(MAX_FRAMES_DEFAULT if max_frames is None else int(max_frames), MAX_FRAMES_DEFAULT))

    archive_text = normalize(serialized)
    if included_prev_summary and previous_summary:
        lead = text_without_thinking(previous_summary) if exclude_thinking else previous_summary
        head = f"{PREVIOUS_SUMMARY_HEAD} {normalize(lead)}"
        archive_text = f"{head} [Recent conversation] {archive_text}" if archive_text else head

    truncated_chars = int(prev_archive.get("truncatedChars") or 0) if prev_archive else 0
    if prev_archive and prev_archive.get("text") is None:
        truncated_chars += sum(int(f.get("chars") or 0) for f in (prev_archive.get("frames") or []))
        if exclude_thinking:
            truncated_chars += _unscoped_tail_length(prev_archive)

    if has_prev_text:
        archive_text = f"{prev_text}{NEWLINE_GLYPH}{archive_text}" if archive_text else prev_text

    archive_text = elide_data_urls(archive_text, "source")

    layout = plan_archive(archive_text, high, low, cap_frames)
    truncated_chars += layout.truncated_chars

    dim_open = layout.text_head.rfind(DIM_ON) > layout.text_head.rfind(DIM_OFF)
    frames: List[Dict[str, Any]] = []
    for planned in layout.frames:
        page_text = (DIM_ON + planned.text) if dim_open else planned.text
        dim_open = page_text.rfind(DIM_ON) > page_text.rfind(DIM_OFF)
        if planned.shape.stopword_dim:
            page_text = dim_stopwords(page_text)
        frames.append(render_frame(page_text, planned.shape))

    text_head = layout.text_head
    text_tail = ((DIM_ON if dim_open else "") + layout.text_tail) if layout.text_tail else ""
    text_chars = len(text_head) + len(text_tail)
    total_chars = sum(int(f["chars"]) for f in frames) + text_chars

    frame_cols: List[int] = []
    for f in frames:
        if f["cols"] not in frame_cols:
            frame_cols.append(int(f["cols"]))
    summary_cols: Any = " or ".join(str(c) for c in frame_cols) if frame_cols else geo.cols

    file_lists = compute_file_lists(file_ops)
    files_str = format_file_list(file_lists["readFiles"], file_lists["modifiedFiles"], file_ops.read)

    if not frames and not text_head and not text_tail and not files_str:
        summary = "No prior history."
    else:
        summary = render_summary(
            frame_count=len(frames),
            doc_columns=high.columns == 2,
            cols=summary_cols,
            rows=geo.rows,
            sentence_ink=high.variant == "sent",
            stopword_dimmed=high.stopword_dim,
            line_repeated=high.line_repeat > 1,
            truncated_chars=truncated_chars,
            included_previous_summary=included_prev_summary,
            files=files_str or None,
            include_thinking=inc_thinking,
        )

    base_preserve = strip_provider_compaction_preserve_data(previous_preserve_data)
    if layout.kept_text and layout.text_tail:
        persisted_text = layout.kept_text[:len(layout.kept_text) - len(layout.text_tail)] + text_tail
    else:
        persisted_text = layout.kept_text

    archive: Dict[str, Any] = {
        "frames": frames,
        "totalChars": total_chars,
        "truncatedChars": truncated_chars,
    }
    if persisted_text:
        archive["text"] = persisted_text
    if text_head:
        archive["textHead"] = text_head
    if text_tail:
        archive["textTail"] = text_tail

    text_note = f" (+{text_chars:,} chars as text)" if text_chars > 0 else ""
    plural = "" if len(frames) == 1 else "s"
    return {
        "summary": summary,
        "shortSummary": f"Archived {total_chars:,} chars of history onto {len(frames)} snapcompact frame{plural}{text_note}",
        "firstKeptEntryId": first_kept_entry_id,
        "tokensBefore": tokens_before,
        "details": file_lists,
        "preserveData": {**base_preserve, PRESERVE_KEY: archive},
    }


# ============================================================================
# Omni Capability Hooks
# ============================================================================


def _opts(session: Any) -> Dict[str, Any]:
    o = session.profile.get("snapcompact")
    return o if isinstance(o, dict) else {}


def _on_compact(session: Any, preparation: Dict[str, Any], custom_instructions: Optional[str] = None) -> Optional[Dict[str, Any]]:
    entries = preparation.get("entries") or []
    first_kept = preparation.get("firstKeptEntryId") or ""
    tokens_before = int(preparation.get("tokensBefore") or 0)
    prev = preparation.get("previousCompaction")
    prev_details = prev.get("details") if isinstance(prev, dict) and isinstance(prev.get("details"), dict) else None
    prev_preserve = prev_details.get("preserveData") if isinstance(prev_details, dict) else None
    prev_summary = prev.get("summary") if isinstance(prev, dict) else None

    llm_msgs = convert_to_llm([m for e in entries for m in SessionManager.entry_to_messages(e)])
    file_ops = extract_file_ops(entries, prev_details)
    o = _opts(session)

    res = compact(
        llm_msgs,
        first_kept_entry_id=first_kept,
        tokens_before=tokens_before,
        file_ops=file_ops,
        previous_summary=prev_summary,
        previous_preserve_data=prev_preserve,
        model=session.model,
        variant=o.get("variant"),
        frame_size=int(o["frame_size"]) if o.get("frame_size") else None,
        max_frames=int(o["max_frames"]) if o.get("max_frames") is not None else None,
        include_thinking=o.get("include_thinking") if "include_thinking" in o else None,
        dim_tool_results=bool(o.get("dim_tool_results", True)),
    )
    details: Dict[str, Any] = {
        **res["details"],
        "readSet": sorted(file_ops.read),
        "shortSummary": res["shortSummary"],
        "preserveData": res["preserveData"],
    }
    return {"compaction": {"summary": res["summary"], "firstKeptEntryId": res["firstKeptEntryId"], "details": details}}


def _context(session: Any, messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """Re-attach persisted snapcompact history (text edges + PNG frames) to the compaction summary message."""
    ctx = session.sessions.build_context()
    compaction = next((e for e in ctx["entries"] if e.get("type") == "compaction"), None)
    if compaction is None:
        return None
    details = compaction.get("details") if isinstance(compaction.get("details"), dict) else None
    archive = get_preserved_archive(details.get("preserveData") if details else None)
    if archive is None:
        return None

    target_idx: Optional[int] = None
    for i, m in enumerate(messages):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            if str(content[0].get("text") or "").startswith(COMPACTION_SUMMARY_PREFIX):
                target_idx = i
                break
        elif isinstance(content, str) and content.startswith(COMPACTION_SUMMARY_PREFIX):
            target_idx = i
            break
    if target_idx is None:
        return None

    o = _opts(session)
    model = session.model or {}
    allow_images = ("image" in (model.get("input") or [])) and not bool(session.settings.get("images.blockImages", False))
    allow_thinking = bool(o["include_thinking"]) if "include_thinking" in o else reader_includes_thinking(model)
    summary = str(compaction.get("summary") or "")

    if not allow_images:
        max_chars = int(o["max_text_chars"]) if o.get("max_text_chars") is not None else None
        v_summary, v_archive = view_without_frames(summary, archive, include_thinking=allow_thinking, max_chars=max_chars)
    elif not allow_thinking and archive_includes_thinking(summary, archive):
        v_summary, v_archive = view_without_thinking(summary, archive, details)
    else:
        v_summary, v_archive = summary, archive

    max_bytes = int(o.get("max_frame_data_bytes") or DEFAULT_FRAME_DATA_BYTES_BUDGET)
    h_blocks = history_blocks(v_archive, max_frame_data_bytes=max_bytes)

    content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": COMPACTION_SUMMARY_PREFIX + v_summary + "\n"}]
    for blk in h_blocks:
        if blk.get("type") == "text" and content_blocks and content_blocks[-1].get("type") == "text":
            content_blocks[-1] = {"type": "text", "text": content_blocks[-1]["text"] + blk["text"]}
        else:
            content_blocks.append(blk)
    if content_blocks and content_blocks[-1].get("type") == "text":
        content_blocks[-1] = {"type": "text", "text": content_blocks[-1]["text"] + COMPACTION_SUMMARY_SUFFIX}
    else:
        content_blocks.append({"type": "text", "text": COMPACTION_SUMMARY_SUFFIX})

    out = list(messages)
    out[target_idx] = dict(messages[target_idx], content=content_blocks)
    return out


CAPABILITIES = [
    Capability(
        "snapcompact",
        "Snapcompact",
        "Deterministic, zero-LLM compaction that archives discarded turns verbatim with grouped file tracking, "
        "scoped transcripts, and bitmap PNG frames for long middles.",
        "Oh My Pi snapcompact",
        on_compact=_on_compact,
        context=_context,
    )
]
