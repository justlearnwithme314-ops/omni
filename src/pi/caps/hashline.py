"""`hashline`: line-addressed edits (Oh My Pi's hashline edit mode).

With this on, `read` shows each file as `[path#TAG]` plus numbered lines, and `edit` takes a patch that names lines
by number instead of repeating the text to replace:

    [src/app.py#3F2A]
    PUT 12.=14:
    +    return compute(x)
    PUT >20:
    +
    +def helper():
    +    pass

`TAG` is a 4-hex snapshot of the file. An edit whose tag no longer matches is refused, so a stale view can never
corrupt a file. The model writes only the new lines (no old text to reproduce), which makes edits cheaper and
immune to whitespace-matching failures.

Supported ops: `PUT N.=M:` replace, `PUT N*:` replace syntax block, `PUT <N:` / `PUT >N:` insert before / after,
`PUT >N*:` insert after syntax block, `PUT >$:` append, `CUT N.=M [@reg]` / `CUT N* [@reg]` delete (and capture),
`PUT <N @reg` / `PUT >N @reg` / `PUT >N* @reg` / `PUT N.=M @reg` / `PUT N* @reg` paste, `REM` delete the file,
`MV dest` rename. Block ops (`N*`) detect multi-line blocks by indentation (Python, YAML) or bracket matching (brace
languages, skipping strings and comments), including leading decorators / attributes / doc comments.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, file_mutation_lock, resolve_to_cwd, text_result
from . import Capability

_HEADER = re.compile(r"^\[(?P<path>.+?)(?:#(?P<tag>[0-9A-Za-z]{3,8}))?\]\s*$")
_NOTE = re.compile(r"\n\n\[[^\n]*\]\Z")
_RANGE = r"(\d+)(?:\.=(\d+))?"
CONTEXT = 2  # unchanged lines shown around each change in the result

_INDENT_EXTS = {".py", ".pyi", ".pyw", ".yaml", ".yml"}
_BRACE_EXTS = {
    ".js", ".jsx", ".mjs", ".cjs",
    ".ts", ".tsx", ".mts", ".cts",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".java", ".go", ".rs", ".cs",
    ".json", ".jsonc",
    ".css", ".scss", ".less",
}
_MD_EXTS = {".md", ".markdown"}
_JS_EXTS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
_C_LIKE_EXTS = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"}
_CSS_EXTS = {".css", ".scss", ".less"}
_PY_COMPOUND_RE = re.compile(
    r"^(?:async\s+(?:def|for|with)|def|class|if|elif|else|for|while|with|try|except|finally|match|case)\b"
)
_PY_DECORATABLE_RE = re.compile(r"^(?:async\s+def|def|class)\b")
_JS_REGEX_PREV = {"", "=", "(", "[", "{", ",", ";", ":", "!", "?", "&", "|", "^", "+", "-", "*", "%", "~", "<", ">", "kw"}
_JS_REGEX_KW = {"return", "case", "in", "of", "typeof", "void", "delete", "throw", "new", "else", "do"}
_RS_CHAR_RE = re.compile(r"^'(?:\\(?:x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f_]+\}|.)|[^'\\])'")
_RS_RAW_STR_RE = re.compile(r'^r(#*)"')
_MD_HEADING_RE = re.compile(r"^(#{1,6})(?:\s|$)")
_MD_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")


def _indent_of(line: str) -> int:
    n = 0
    for ch in line:
        if ch == " ":
            n += 1
        elif ch == "\t":
            n += 4 - (n % 4)
        else:
            break
    return n


# ---------------------------------------------------------------------------------------- blocks
def _py_scan_line(
    line: str, triple: Optional[str], depth: int
) -> Tuple[Optional[str], int, int, str]:
    """Scan one Python line, returning (triple_state, new_depth, min_rel_depth, code_without_comment)."""
    start_depth = depth
    min_rel = 0
    i, n = 0, len(line)
    code_end = n
    while i < n:
        if triple is not None:
            if line[i] == "\\":
                i += 2
                continue
            if line.startswith(triple, i):
                triple = None
                i += 3
                continue
            i += 1
            continue
        ch = line[i]
        if ch == "#":
            code_end = i
            break
        if line[i:i + 3] in ('"""', "'''"):
            triple = line[i:i + 3]
            i += 3
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            rel = depth - start_depth
            if rel < min_rel:
                min_rel = rel
        i += 1
    return triple, depth, min_rel, line[:code_end]


def _py_scan_suite(lines: List[str], start_idx: int, base_indent: int) -> Optional[int]:
    """Scan an indented Python suite starting at `start_idx`, returning 0-based last content line or None."""
    triple: Optional[str] = None
    depth = 0
    last_content: Optional[int] = None
    j = start_idx
    total = len(lines)
    while j < total:
        ln = lines[j]
        if triple is not None or depth > 0:
            triple, depth, _, _ = _py_scan_line(ln, triple, depth)
            last_content = j
            j += 1
            continue
        if not ln.strip():
            j += 1
            continue
        if _indent_of(ln) > base_indent:
            triple, depth, _, _ = _py_scan_line(ln, None, 0)
            last_content = j
            j += 1
            continue
        break
    return last_content


def _py_continuation_keywords(opener_stripped: str) -> Tuple[str, ...]:
    if re.match(r"^if\b", opener_stripped):
        return ("elif", "else")
    if re.match(r"^try\b", opener_stripped):
        return ("except", "else", "finally")
    if re.match(r"^(?:async\s+for|for|while)\b", opener_stripped):
        return ("else",)
    return ()


def _py_resolve_header_and_suite(lines: List[str], cur: int, base_indent: int) -> Tuple[Optional[int], str]:
    """Resolve a Python construct starting at 0-based `cur`, returning (0-based end_idx, reason)."""
    total = len(lines)
    stripped = lines[cur].strip()
    triple, rel_depth, min_rel, code = _py_scan_line(lines[cur], None, 0)
    if min_rel < 0:
        return None, "a closing or continuation line"
    j = cur
    while triple is not None or rel_depth > 0 or code.rstrip().endswith("\\"):
        j += 1
        if j >= total:
            return None, "an unclosed multi-line construct"
        triple, rel_depth, _, code = _py_scan_line(lines[j], triple, rel_depth)
    hdr_end = j
    hdr_code = code.rstrip()
    if hdr_code.endswith(":") and _PY_COMPOUND_RE.match(stripped):
        end_idx = _py_scan_suite(lines, hdr_end + 1, base_indent)
        if end_idx is None:
            return None, "a single-line statement, not a multi-line block opener"
        cont_kws = _py_continuation_keywords(stripped)
        if cont_kws:
            cont_re = re.compile(r"^(?:" + "|".join(cont_kws) + r")\b")
            while True:
                k = end_idx + 1
                while k < total and not lines[k].strip():
                    k += 1
                if k >= total or _indent_of(lines[k]) != base_indent:
                    break
                ks = lines[k].strip()
                if not cont_re.match(ks):
                    break
                ctriple, cdepth, _, ccode = _py_scan_line(lines[k], None, 0)
                cj = k
                while ctriple is not None or cdepth > 0 or ccode.rstrip().endswith("\\"):
                    cj += 1
                    if cj >= total:
                        return None, "an unclosed multi-line construct"
                    ctriple, cdepth, _, ccode = _py_scan_line(lines[cj], ctriple, cdepth)
                if not ccode.rstrip().endswith(":"):
                    break
                c_end = _py_scan_suite(lines, cj + 1, base_indent)
                if c_end is None:
                    break
                end_idx = c_end
        return end_idx, ""
    if hdr_end > cur:
        return hdr_end, ""
    return None, "a single-line statement, not a multi-line block opener"


def _find_python_block(lines: List[str], idx: int) -> Tuple[Optional[Tuple[int, int]], str]:
    total = len(lines)
    # Forward-scan 0..idx-1 to know triple-string state, backslash continuation, and preceding statement start.
    triple: Optional[str] = None
    depth = 0
    prev_backslash = False
    last_stmt_start: Optional[int] = None
    for i in range(idx):
        ln = lines[i]
        s = ln.strip()
        at_stmt_boundary = triple is None and depth == 0 and not prev_backslash
        if at_stmt_boundary:
            if not s or s.startswith("#"):
                last_stmt_start = None
            else:
                last_stmt_start = i
        triple, depth, _, code = _py_scan_line(ln, triple, depth)
        prev_backslash = triple is None and code.rstrip().endswith("\\")

    if triple is not None:
        return None, "inside a multi-line string"
    if prev_backslash:
        return None, "a line continuation, not a block opener"

    line = lines[idx]
    stripped = line.strip()
    if stripped.startswith("#"):
        return None, "a standalone comment"
    if stripped[0] in "})]":
        return None, "a closing delimiter"

    base_indent = _indent_of(line)
    if stripped.startswith("@"):
        if (
            last_stmt_start is not None
            and _indent_of(lines[last_stmt_start]) == base_indent
            and lines[last_stmt_start].strip().startswith("@")
        ):
            return None, "not the first decorator of the block"
        cur = idx
        while cur < total:
            cs = lines[cur].strip()
            if not cs or _indent_of(lines[cur]) != base_indent or not cs.startswith("@"):
                break
            dtriple, ddepth, _, dcode = _py_scan_line(lines[cur], None, 0)
            while dtriple is not None or ddepth > 0 or dcode.rstrip().endswith("\\"):
                cur += 1
                if cur >= total:
                    return None, "an unclosed decorator"
                dtriple, ddepth, _, dcode = _py_scan_line(lines[cur], dtriple, ddepth)
            cur += 1
        if cur >= total or not lines[cur].strip() or _indent_of(lines[cur]) != base_indent:
            return None, "a decorator not directly followed by a definition"
        if not _PY_DECORATABLE_RE.match(lines[cur].strip()):
            return None, "a decorator not directly followed by a `def` or `class`"
        end_idx, reason = _py_resolve_header_and_suite(lines, cur, base_indent)
        if end_idx is None:
            # Decorated single-line `def f(): pass` / `class X: pass` still spans multiple lines (idx..cur).
            dtriple, ddepth, dmin, _ = _py_scan_line(lines[cur], None, 0)
            if dtriple is None and ddepth == 0 and dmin == 0 and cur > idx:
                return (idx + 1, cur + 1), ""
            return None, reason
        return (idx + 1, end_idx + 1), ""

    end_idx, reason = _py_resolve_header_and_suite(lines, idx, base_indent)
    if end_idx is None or end_idx <= idx:
        return None, reason or "a single-line statement, not a multi-line block opener"
    return (idx + 1, end_idx + 1), ""


def _strip_yaml_comment(s: str) -> str:
    in_q: Optional[str] = None
    i = 0
    while i < len(s):
        ch = s[i]
        if in_q:
            if ch == "\\" and in_q == '"':
                i += 2
                continue
            if ch == in_q:
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "#" and (i == 0 or s[i - 1] in (" ", "\t")):
                return s[:i].rstrip()
        i += 1
    return s.rstrip()


def _find_yaml_block(lines: List[str], idx: int) -> Tuple[Optional[Tuple[int, int]], str]:
    stripped = lines[idx].strip()
    if stripped.startswith("#"):
        return None, "a standalone comment"
    if stripped[0] in "})]":
        return None, "a closing delimiter"
    base_indent = _indent_of(lines[idx])
    code = _strip_yaml_comment(stripped)
    total = len(lines)
    # Check for unclosed flow collection `{` or `[` on line idx.
    if code.endswith(("{", "[")):
        span, reason = _find_brace_block(lines, idx, ".json")
        if span is not None:
            return span, ""
    allow_same_indent_seq = False
    if code.endswith(":"):
        k = idx + 1
        while k < total and (not lines[k].strip() or lines[k].strip().startswith("#")):
            k += 1
        if k < total and _indent_of(lines[k]) == base_indent:
            ks = lines[k].strip()
            if ks == "-" or ks.startswith("- "):
                allow_same_indent_seq = True
    last_content: Optional[int] = None
    j = idx + 1
    while j < total:
        ln = lines[j]
        s = ln.strip()
        if not s:
            j += 1
            continue
        ind = _indent_of(ln)
        if ind > base_indent:
            last_content = j
            j += 1
            continue
        if allow_same_indent_seq and ind == base_indent and (s == "-" or s.startswith("- ")):
            last_content = j
            j += 1
            continue
        break
    if last_content is None or last_content <= idx:
        return None, "a single-line entry, not a multi-line block opener"
    return (idx + 1, last_content + 1), ""


class _BraceState:
    __slots__ = ("block_comment_depth", "raw_end", "raw_dq_escape", "in_template", "template_brace_depths")

    def __init__(self) -> None:
        self.block_comment_depth = 0
        self.raw_end: Optional[str] = None
        self.raw_dq_escape = False
        self.in_template = False
        self.template_brace_depths: List[int] = []

    def in_multiline(self) -> bool:
        return self.block_comment_depth > 0 or self.raw_end is not None or self.in_template


def _brace_scan_line(
    line: str, state: _BraceState, ext: str, depth: int
) -> Tuple[int, int, str]:
    """Scan one brace-language line. Returns (new_depth, min_rel_depth, last_code_ch)."""
    is_js = ext in _JS_EXTS
    is_rust = ext == ".rs"
    is_go = ext == ".go"
    is_cs = ext == ".cs"
    is_java = ext == ".java"
    is_c_like = ext in _C_LIKE_EXTS
    allows_line_comment = ext not in _CSS_EXTS

    start_depth = depth
    min_rel = 0
    last_code_ch = ""
    prev_sig = ""
    i, n = 0, len(line)
    while i < n:
        if state.block_comment_depth > 0:
            if is_rust and line[i:i + 2] == "/*":
                state.block_comment_depth += 1
                i += 2
            elif line[i:i + 2] == "*/":
                state.block_comment_depth -= 1
                i += 2
            else:
                i += 1
            continue
        if state.raw_end is not None:
            if state.raw_dq_escape and line[i:i + 2] == '""':
                i += 2
            elif line.startswith(state.raw_end, i):
                i += len(state.raw_end)
                state.raw_end = None
                state.raw_dq_escape = False
                last_code_ch = '"'
                prev_sig = '"'
            else:
                i += 1
            continue
        if state.in_template:
            ch = line[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                state.in_template = False
                last_code_ch = "`"
                prev_sig = "`"
                i += 1
                continue
            if ch == "$" and i + 1 < n and line[i + 1] == "{":
                state.in_template = False
                state.template_brace_depths.append(depth)
                depth += 1
                last_code_ch = "{"
                prev_sig = "{"
                i += 2
                continue
            i += 1
            continue

        ch = line[i]
        if ch in (" ", "\t", "\r"):
            i += 1
            continue
        if allows_line_comment and line[i:i + 2] == "//":
            break
        if line[i:i + 2] == "/*":
            state.block_comment_depth = 1
            i += 2
            continue
        if is_js and ch == "`":
            state.in_template = True
            i += 1
            continue
        if is_go and ch == "`":
            state.raw_end = "`"
            i += 1
            continue
        if is_cs and line[i:i + 2] == '@"':
            state.raw_end = '"'
            state.raw_dq_escape = True
            i += 2
            continue
        if (is_java or is_cs) and line[i:i + 3] == '"""':
            state.raw_end = '"""'
            i += 3
            continue
        if is_rust and ch == "r" and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
            rm = _RS_RAW_STR_RE.match(line[i:])
            if rm:
                state.raw_end = '"' + rm.group(1)
                i += rm.end()
                continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            last_code_ch = '"'
            prev_sig = '"'
            continue
        if ch == "'":
            if is_rust:
                cm = _RS_CHAR_RE.match(line[i:])
                if cm:
                    i += cm.end()
                    last_code_ch = "'"
                    prev_sig = "'"
                else:
                    i += 1  # Rust lifetime like `'a`
                continue
            if is_c_like and i > 0 and line[i - 1].isalnum():
                i += 1  # C++14 digit separator `1'000`
                continue
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == "'":
                    i += 1
                    break
                i += 1
            last_code_ch = "'"
            prev_sig = "'"
            continue
        if is_js and ch == "/" and prev_sig in _JS_REGEX_PREV:
            j = i + 1
            in_cls = False
            found = False
            while j < n:
                c2 = line[j]
                if c2 == "\\":
                    j += 2
                    continue
                if c2 == "[":
                    in_cls = True
                elif c2 == "]":
                    in_cls = False
                elif c2 == "/" and not in_cls:
                    found = True
                    j += 1
                    break
                j += 1
            if found:
                i = j
                last_code_ch = "/"
                prev_sig = "re"
                continue
        if ch in "([{":
            depth += 1
            last_code_ch = ch
            prev_sig = ch
            i += 1
            continue
        if ch in ")]}":
            depth -= 1
            rel = depth - start_depth
            if rel < min_rel:
                min_rel = rel
            if ch == "}" and state.template_brace_depths and state.template_brace_depths[-1] == depth:
                state.template_brace_depths.pop()
                state.in_template = True
            last_code_ch = ch
            prev_sig = ch
            i += 1
            continue
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (line[j].isalnum() or line[j] in ("_", "$")):
                j += 1
            word = line[i:j]
            prev_sig = "kw" if word in _JS_REGEX_KW else "id"
            last_code_ch = line[j - 1]
            i = j
            continue
        last_code_ch = ch
        prev_sig = ch
        i += 1
    return depth, min_rel, last_code_ch


def _brace_prefix_kind(stripped: str, ext: str) -> Optional[str]:
    """Return prefix kind ('jsdoc', 'docline', 'dec', 'attr') if `stripped` opens a prefix-only decorator/attr/doc."""
    if ext == ".json":
        return None
    if stripped.startswith("/**") and not stripped.startswith("/**/") and (len(stripped) == 3 or stripped[3] != "*"):
        close = stripped.find("*/", 3)
        if close == -1:
            return "jsdoc"
        rest = stripped[close + 2:].strip()
        if not rest or rest.startswith("//"):
            return "jsdoc"
        return None
    if stripped.startswith("///") and not stripped.startswith("////"):
        return "docline"
    if ext not in _CSS_EXTS and stripped.startswith("@"):
        m = re.match(r"^@[A-Za-z_$][\w$.]*", stripped)
        if not m:
            return None
        rest = stripped[m.end():].lstrip()
        if not rest or rest.startswith(("//", "/*")):
            return "dec"
        if rest.startswith("("):
            st = _BraceState()
            d, _, _ = _brace_scan_line(rest, st, ext, 0)
            if d > 0 or st.in_multiline():
                return "dec"
            # Check if anything besides whitespace/comment follows the matching `)`.
            st2 = _BraceState()
            bal = 0
            k = 0
            while k < len(rest):
                ch = rest[k]
                if ch == '"':
                    k += 1
                    while k < len(rest) and rest[k] != '"':
                        k += 2 if rest[k] == "\\" else 1
                elif ch == "'":
                    k += 1
                    while k < len(rest) and rest[k] != "'":
                        k += 2 if rest[k] == "\\" else 1
                elif ch == "(":
                    bal += 1
                elif ch == ")":
                    bal -= 1
                    if bal == 0:
                        tail = rest[k + 1:].strip()
                        return "dec" if (not tail or tail.startswith(("//", "/*"))) else None
                k += 1
            return "dec"
        return None
    if (ext == ".rs" or ext == "") and stripped.startswith("#["):
        return _bracket_attr_prefix(stripped, 1, ext)
    if ext in _C_LIKE_EXTS and stripped.startswith("[["):
        return _bracket_attr_prefix(stripped, 0, ext)
    if ext == ".cs" and stripped.startswith("[") and not stripped.startswith("[]"):
        return _bracket_attr_prefix(stripped, 0, ext)
    return None


def _bracket_attr_prefix(stripped: str, start: int, ext: str) -> Optional[str]:
    st = _BraceState()
    d, _, _ = _brace_scan_line(stripped[start:], st, ext, 0)
    if d > 0 or st.in_multiline():
        return "attr"
    # Balanced on one line: ensure nothing except optional comments or additional attributes follows `]`.
    bal = 0
    k = start
    n = len(stripped)
    while k < n:
        ch = stripped[k]
        if ch == '"':
            k += 1
            while k < n and stripped[k] != '"':
                k += 2 if stripped[k] == "\\" else 1
        elif ch == "[":
            bal += 1
        elif ch == "]":
            bal -= 1
            if bal == 0:
                tail = stripped[k + 1:].strip()
                if not tail or tail.startswith(("//", "/*")):
                    return "attr"
                return None
        k += 1
    return None


def _brace_continuation_re(opener_stripped: str) -> Optional[re.Pattern]:
    if re.match(r"^(?:if|else\s+if)\b", opener_stripped):
        return re.compile(r"^else\b")
    if re.match(r"^try\b", opener_stripped):
        return re.compile(r"^(?:catch|finally)\b")
    if re.match(r"^do\b", opener_stripped):
        return re.compile(r"^while\b")
    return None


def _brace_resolve_from(lines: List[str], cur: int, base_indent: int, ext: str) -> Tuple[Optional[int], str]:
    """Resolve a brace-language block starting at 0-based code line `cur`. Returns (0-based end_idx, reason)."""
    total = len(lines)
    stripped = lines[cur].strip()
    if stripped[0] in "})]":
        return None, "a closing or continuation delimiter"
    state = _BraceState()
    depth, min_rel, last_ch = _brace_scan_line(lines[cur], state, ext, 0)
    if min_rel < 0:
        return None, "a closing or continuation line"

    cont_re = _brace_continuation_re(stripped)

    def _scan_until_balanced(start_line: int, init_depth: int, init_state: _BraceState) -> Tuple[Optional[int], str]:
        d = init_depth
        j = start_line
        while j < total:
            d, _, _ = _brace_scan_line(lines[j], init_state, ext, d)
            if d < 0:
                return None, "inside an unbalanced block"
            if d == 0 and not init_state.in_multiline():
                return j, ""
            j += 1
        return None, "an unclosed block"

    end_idx: Optional[int] = None
    if depth > 0 or state.in_multiline():
        end_idx, reason = _scan_until_balanced(cur + 1, depth, state)
        if end_idx is None:
            return None, reason
    else:
        # Check Allman-style `{` on the next non-blank line (and Rust `where` clause before `{`).
        if last_ch not in (";", ",", "{", "}", "]", "") and not re.match(
            r"^(?:return|break|continue|throw|yield)\b", stripped
        ):
            k = cur + 1
            while k < total and not lines[k].strip():
                k += 1
            if ext == ".rs" and k < total and _indent_of(lines[k]) == base_indent and re.match(r"^where\b", lines[k].strip()):
                k += 1
                while k < total and not lines[k].strip().startswith("{"):
                    if lines[k].strip().endswith(";"):
                        k = total
                        break
                    k += 1
            if k < total and lines[k].strip().startswith("{") and _indent_of(lines[k]) >= base_indent:
                st2 = _BraceState()
                d2, min2, _ = _brace_scan_line(lines[k], st2, ext, 0)
                if min2 >= 0:
                    if d2 == 0 and not st2.in_multiline():
                        end_idx = k
                    else:
                        end_idx, reason = _scan_until_balanced(k + 1, d2, st2)
                        if end_idx is None:
                            return None, reason

    if end_idx is None or end_idx <= cur:
        return None, "a single-line statement, not a multi-line block opener"

    # Follow chained Allman continuation clauses (`else`, `catch`, `finally`, `do...while`).
    if cont_re is not None:
        while True:
            k = end_idx + 1
            while k < total and not lines[k].strip():
                k += 1
            if k >= total or _indent_of(lines[k]) != base_indent:
                break
            ks = lines[k].strip()
            if not cont_re.match(ks):
                break
            st_c = _BraceState()
            dc, min_c, last_c = _brace_scan_line(lines[k], st_c, ext, 0)
            if min_c < 0:
                break
            if dc > 0 or st_c.in_multiline():
                c_end, reason = _scan_until_balanced(k + 1, dc, st_c)
                if c_end is None:
                    return None, reason
                end_idx = c_end
            elif re.match(r"^while\b", ks):
                end_idx = k
                break
            else:
                k2 = k + 1
                while k2 < total and not lines[k2].strip():
                    k2 += 1
                if k2 < total and lines[k2].strip().startswith("{"):
                    st_b = _BraceState()
                    db, _, _ = _brace_scan_line(lines[k2], st_b, ext, 0)
                    if db == 0 and not st_b.in_multiline():
                        end_idx = k2
                    else:
                        c_end, reason = _scan_until_balanced(k2 + 1, db, st_b)
                        if c_end is None:
                            return None, reason
                        end_idx = c_end
                else:
                    break

    return end_idx, ""


def _find_brace_block(lines: List[str], idx: int, ext: str) -> Tuple[Optional[Tuple[int, int]], str]:
    total = len(lines)
    # Forward scan 0..idx-1 to detect multi-line string/comment entry and immediately preceding prefix items.
    state = _BraceState()
    prefix_depth = 0
    in_prefix_run = False
    last_prefix_indent: Optional[int] = None
    for i in range(idx):
        ln = lines[i]
        s = ln.strip()
        if not state.in_multiline() and prefix_depth == 0:
            if not s:
                in_prefix_run = False
                last_prefix_indent = None
            else:
                pkind = _brace_prefix_kind(s, ext)
                if pkind is not None:
                    in_prefix_run = True
                    last_prefix_indent = _indent_of(ln)
                else:
                    in_prefix_run = False
                    last_prefix_indent = None
        if in_prefix_run:
            prefix_depth, _, _ = _brace_scan_line(ln, state, ext, prefix_depth)
            if prefix_depth < 0:
                prefix_depth = 0
        else:
            _brace_scan_line(ln, state, ext, 0)

    if state.in_multiline():
        return None, "inside a multi-line comment or string"

    line = lines[idx]
    stripped = line.strip()
    base_indent = _indent_of(line)
    if stripped[0] in "})]":
        return None, "a closing or continuation delimiter"

    pkind = _brace_prefix_kind(stripped, ext)
    if pkind is not None:
        if last_prefix_indent is not None and last_prefix_indent == base_indent:
            return None, "not the first decorator, attribute, or doc comment of the block"
        cur = idx
        while cur < total:
            cs = lines[cur].strip()
            if not cs or _indent_of(lines[cur]) != base_indent:
                break
            pk = _brace_prefix_kind(cs, ext)
            if pk is None:
                break
            st_p = _BraceState()
            dp, _, _ = _brace_scan_line(lines[cur], st_p, ext, 0)
            while dp > 0 or st_p.in_multiline():
                cur += 1
                if cur >= total:
                    return None, "an unclosed decorator, attribute, or doc comment"
                dp, _, _ = _brace_scan_line(lines[cur], st_p, ext, dp)
            cur += 1
        if cur >= total or not lines[cur].strip() or _indent_of(lines[cur]) != base_indent:
            return None, "a decorator, attribute, or doc comment not directly followed by a declaration"
        cs = lines[cur].strip()
        if cs[0] in "})]" or cs.startswith(("//", "/*")):
            return None, "a decorator, attribute, or doc comment not directly followed by a declaration"
        end_idx, reason = _brace_resolve_from(lines, cur, base_indent, ext)
        if end_idx is None:
            # Decorated single-line declaration (e.g. `@Input()\nname: string;`) is still multi-line (`idx..cur`).
            st_s = _BraceState()
            ds, mins, _ = _brace_scan_line(lines[cur], st_s, ext, 0)
            if ds == 0 and mins == 0 and not st_s.in_multiline() and cur > idx:
                return (idx + 1, cur + 1), ""
            return None, reason
        return (idx + 1, end_idx + 1), ""

    if (ext not in _CSS_EXTS and stripped.startswith("//")) or stripped.startswith("/*"):
        return None, "a standalone comment"

    end_idx, reason = _brace_resolve_from(lines, idx, base_indent, ext)
    if end_idx is None:
        return None, reason
    return (idx + 1, end_idx + 1), ""


def _find_markdown_block(lines: List[str], idx: int) -> Tuple[Optional[Tuple[int, int]], str]:
    total = len(lines)
    in_fence: Optional[str] = None
    for i in range(idx):
        fm = _MD_FENCE_RE.match(lines[i].strip())
        if fm:
            marker = fm.group(1)
            if in_fence is None:
                in_fence = marker
            elif marker[0] == in_fence[0] and len(marker) >= len(in_fence):
                in_fence = None
    if in_fence is not None:
        return None, "inside a fenced code block"
    stripped = lines[idx].strip()
    fm = _MD_FENCE_RE.match(stripped)
    if fm:
        marker = fm.group(1)
        for j in range(idx + 1, total):
            fm2 = _MD_FENCE_RE.match(lines[j].strip())
            if fm2 and fm2.group(1)[0] == marker[0] and len(fm2.group(1)) >= len(marker):
                return (idx + 1, j + 1), ""
        return None, "an unclosed fenced code block"
    hm = _MD_HEADING_RE.match(stripped)
    if hm:
        level = len(hm.group(1))
        fence: Optional[str] = None
        last_content = idx
        for j in range(idx + 1, total):
            s = lines[j].strip()
            fm2 = _MD_FENCE_RE.match(s)
            if fm2:
                marker = fm2.group(1)
                if fence is None:
                    fence = marker
                elif marker[0] == fence[0] and len(marker) >= len(fence):
                    fence = None
            elif fence is None:
                hm2 = _MD_HEADING_RE.match(s)
                if hm2 and len(hm2.group(1)) <= level:
                    break
            if s:
                last_content = j
        if last_content <= idx:
            return None, "a single-line heading, not a multi-line section"
        return (idx + 1, last_content + 1), ""
    return _find_indent_block(lines, idx)


def _find_indent_block(lines: List[str], idx: int) -> Tuple[Optional[Tuple[int, int]], str]:
    stripped = lines[idx].strip()
    if stripped.startswith(("#", "//", "/*")):
        return None, "a standalone comment"
    if stripped[0] in "})]":
        return None, "a closing delimiter"
    base_indent = _indent_of(lines[idx])
    last_content: Optional[int] = None
    for j in range(idx + 1, len(lines)):
        if not lines[j].strip():
            continue
        if _indent_of(lines[j]) > base_indent:
            last_content = j
        else:
            break
    if last_content is None or last_content <= idx:
        return None, "a single-line statement, not a multi-line block opener"
    return (idx + 1, last_content + 1), ""


def _line_ends_with_open_bracket(line: str) -> bool:
    st = _BraceState()
    _, _, last_ch = _brace_scan_line(line, st, "", 0)
    return last_ch in "{[("


def _find_block(lines: List[str], line_num: int, path: str = "") -> Tuple[Optional[Tuple[int, int]], str]:
    idx = line_num - 1
    if not lines[idx].strip():
        return None, "blank"
    ext = os.path.splitext(path)[1].lower() if path else ""
    if ext in _MD_EXTS:
        return _find_markdown_block(lines, idx)
    if ext in (".yaml", ".yml"):
        return _find_yaml_block(lines, idx)
    if ext in _INDENT_EXTS:
        return _find_python_block(lines, idx)
    if ext in _BRACE_EXTS:
        return _find_brace_block(lines, idx, ext)
    # Unknown extension: use bracket matching if line N (or the line after leading decorators) ends with an opening bracket.
    if _line_ends_with_open_bracket(lines[idx]):
        return _find_brace_block(lines, idx, "")
    stripped = lines[idx].strip()
    if _brace_prefix_kind(stripped, "") is not None:
        base_indent = _indent_of(lines[idx])
        k = idx + 1
        while k < len(lines) and lines[k].strip() and _indent_of(lines[k]) == base_indent and _brace_prefix_kind(lines[k].strip(), "") is not None:
            k += 1
        if k < len(lines) and _line_ends_with_open_bracket(lines[k]):
            return _find_brace_block(lines, idx, "")
        if stripped.startswith("@"):
            return _find_python_block(lines, idx)
    return _find_indent_block(lines, idx)


def _block_op_form(op: Dict[str, Any]) -> str:
    kind = op["kind"]
    a = op["a"]
    reg = op.get("reg")
    if kind == "cut":
        return f"CUT {a}*" + (f" @{reg}" if reg else "")
    if kind == "after":
        if reg is not None:
            return f"PUT >{a}* @{reg}" if reg else f"PUT >{a}* @"
        return f"PUT >{a}*:"
    if reg is not None:
        return f"PUT {a}* @{reg}"
    return f"PUT {a}*:"


def normalize(raw: bytes) -> Tuple[str, bool, str]:
    """(LF text without BOM, had BOM, newline style) - the same view `read` shows."""
    text = raw.decode("utf-8", "replace")
    bom = text.startswith("﻿")
    if bom:
        text = text[1:]
    nl = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), bom, nl


def tag_of(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:4].upper()


def split_lines(text: str) -> Tuple[List[str], bool]:
    lines = text.split("\n")
    trailing = text.endswith("\n")
    if trailing:
        lines.pop()
    return ([] if lines == [""] and not trailing else lines), trailing


def numbered(lines: List[str], start: int) -> str:
    return "\n".join(f"{start + i}|{l}" for i, l in enumerate(lines))


# -------------------------------------------------------------------------------------------- read
def _wrap_read(session: Any) -> ToolDef:
    orig = session.builtin_tools["read"]

    def execute(_id, p, signal=None, on_update=None, ctx=None):
        r = orig.execute(_id, p, signal, on_update, ctx)
        content = r.get("content") or []
        if len(content) != 1 or content[0].get("type") != "text":
            return r  # images etc.
        text = content[0]["text"]
        path = str(p.get("path") or "")
        try:
            with open(resolve_to_cwd(path, session.cwd), "rb") as f:
                full, _, _ = normalize(f.read())
        except OSError:
            return r
        m = _NOTE.search(text)
        body, note = (text[:m.start()], text[m.start():]) if m else (text, "")
        if not m and text.startswith("[") and text.endswith("]") and "\n" not in text:
            return r  # a lone notice such as "[Line 5 is 80KB ...]"
        start = max(1, int(p.get("offset") or 1))
        lines = body.split("\n") if body else []
        out = f"[{path}#{tag_of(full)}]\n" + (numbered(lines, start) if lines else "(empty file)") + note
        return {**r, "content": [{"type": "text", "text": out}]}

    return ToolDef(name="read", label=orig.label,
                   description=orig.description + " Text files are shown as `[path#TAG]` followed by `N|line` rows: "
                   "the number and `|` are not part of the file. Copy `[path#TAG]` into `edit` patches.",
                   parameters=orig.parameters, execute=execute, prompt_snippet=orig.prompt_snippet,
                   prompt_guidelines=list(orig.prompt_guidelines), read_only=True)


# -------------------------------------------------------------------------------------------- patch
def parse_patch(patch: str) -> List[Dict[str, Any]]:
    """Patch text -> [{path, tag, ops: [{kind, a, b, body, reg, line}]}]."""
    sections: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    op: Optional[Dict[str, Any]] = None
    for n, raw in enumerate(patch.replace("\r\n", "\n").split("\n"), 1):
        line = raw.rstrip("\r")
        if op is not None and op.get("wants_body"):
            if line.startswith("+"):
                op["body"].append(line[1:])
                continue
            if line.strip() == "" and n == len(patch.split("\n")):
                continue
        s = line.strip()
        if not s or s in ("*** Begin Patch", "*** End Patch"):
            if op is not None and op.get("wants_body") and s == "" and op["body"]:
                pass
            continue
        h = _HEADER.match(s)
        if h and not s.upper().startswith(("PUT ", "CUT ", "MV ")):
            cur = {"path": h.group("path").strip(), "tag": (h.group("tag") or "").upper(), "ops": []}
            sections.append(cur)
            op = None
            continue
        if cur is None:
            raise ToolError(f"line {n}: expected a `[path#TAG]` header before `{s[:40]}`")
        if re.match(r"^PUT\s*<\s*\d+\*", s):
            raise ToolError(f"line {n}: `<N*` is not supported; use `PUT <N:` to insert before line N")
        m = re.match(r"^PUT\s+(\d+)\*\s*(?::|@(\w*))\s*$", s)
        if m:
            a, reg = int(m.group(1)), m.group(2)
            if reg == "":
                raise ToolError(f"line {n}: block paste (`PUT {a}* @name`) requires a named register")
            op = {"kind": "replace", "a": a, "b": a, "block": True, "body": [], "reg": reg,
                  "wants_body": reg is None, "line": n}
            cur["ops"].append(op)
            continue
        m = re.match(r"^PUT\s*>\s*(\d+)\*\s*(?::|@(\w*))\s*$", s)
        if m:
            op = {"kind": "after", "a": m.group(1), "block": True, "body": [], "reg": m.group(2),
                  "wants_body": m.group(2) is None, "line": n}
            cur["ops"].append(op)
            continue
        m = re.match(r"^CUT\s+(\d+)\*\s*(?:@(\w+))?\s*$", s)
        if m:
            a = int(m.group(1))
            op = {"kind": "cut", "a": a, "b": a, "block": True, "reg": m.group(2) or "",
                  "body": [], "wants_body": False, "line": n}
            cur["ops"].append(op)
            continue
        m = re.match(rf"^PUT\s+{_RANGE}\s*(?::|@(\w*))\s*$", s)
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            op = {"kind": "replace", "a": a, "b": b, "body": [], "reg": m.group(3), "wants_body": m.group(3) is None, "line": n}
            cur["ops"].append(op)
            continue
        m = re.match(r"^PUT\s+([<>])\s*(\d+|\$)\s*(?::|@(\w*))\s*$", s)
        if m:
            op = {"kind": "before" if m.group(1) == "<" else "after", "a": m.group(2), "body": [], "reg": m.group(3),
                  "wants_body": m.group(3) is None, "line": n}
            cur["ops"].append(op)
            continue
        m = re.match(rf"^CUT\s+{_RANGE}\s*(?:@(\w+))?\s*$", s)
        if m:
            op = {"kind": "cut", "a": int(m.group(1)), "b": int(m.group(2) or m.group(1)), "reg": m.group(3) or "",
                  "body": [], "wants_body": False, "line": n}
            cur["ops"].append(op)
            continue
        if s == "REM":
            op = {"kind": "rem", "wants_body": False, "line": n, "body": []}
            cur["ops"].append(op)
            continue
        m = re.match(r"^MV\s+(.+)$", s)
        if m:
            op = {"kind": "mv", "dest": m.group(1).strip(), "wants_body": False, "line": n, "body": []}
            cur["ops"].append(op)
            continue
        if line.startswith(("-", " ")) or op is not None:
            raise ToolError(f"line {n}: `{s[:50]}` is not an operation or a `+` body row. Send only new lines, each "
                            "starting with `+`; never removed (`-`) or unchanged context lines.")
        raise ToolError(f"line {n}: unknown operation `{s[:50]}`")
    if not sections:
        raise ToolError("the patch has no `[path#TAG]` header")
    return sections


def apply_ops(
    lines: List[str],
    ops: List[Dict[str, Any]],
    registers: Dict[str, List[str]],
    path: str = "",
) -> Tuple[List[str], List[Tuple[int, int]]]:
    """Apply ops (all numbered against the original `lines`). Returns (new lines, changed [start, end) in new numbering)."""
    total = len(lines)
    edits: List[Tuple[int, int, List[str], int]] = []  # (start index, end index exclusive, replacement, order)
    for order, op in enumerate(ops):
        kind = op["kind"]
        if kind in ("rem", "mv"):
            continue
        where = f"patch line {op['line']}"
        if op.get("block"):
            n = int(op["a"])
            if n < 1 or n > total:
                raise ToolError(f"{where}: line {n} is outside the file (1-{total})")
            span, reason = _find_block(lines, n, path)
            if span is None:
                form = _block_op_form(op)
                raise ToolError(
                    f"{where}: `{form}` requires the opener line of a multi-line block, but line {n} is "
                    f"{reason}; use an explicit range `N.=M` (e.g. `{n}.=M`)."
                )
            blk_start, blk_end = span
            if kind == "cut":
                registers[op["reg"]] = lines[blk_start - 1:blk_end]
                registers[""] = lines[blk_start - 1:blk_end]
                edits.append((blk_start - 1, blk_end, [], order))
                continue
            if kind == "replace":
                start, end = blk_start - 1, blk_end
            else:
                start = end = blk_end
        elif kind in ("replace", "cut"):
            a, b = op["a"], op["b"]
            if a < 1 or b < a or b > total:
                raise ToolError(f"{where}: range {a}.={b} is outside the file (1-{total})")
            if kind == "cut":
                registers[op["reg"]] = lines[a - 1:b]
                registers[""] = lines[a - 1:b]
                edits.append((a - 1, b, [], order))
                continue
            start, end = a - 1, b
        else:
            if op["a"] == "$":
                if kind != "after":
                    raise ToolError(f"{where}: use `PUT >$:` to append")
                start = end = total
            else:
                n = int(op["a"])
                if n < 1 or n > max(total, 1) or (total == 0 and n != 1):
                    raise ToolError(f"{where}: line {n} is outside the file (1-{total})")
                start = end = (n - 1) if kind == "before" else min(n, total)
        if op.get("reg") is not None:
            if op["reg"] not in registers:
                raise ToolError(f"{where}: register @{op['reg'] or '(anonymous)'} is empty; CUT into it first")
            body = list(registers[op["reg"]])
        else:
            body = list(op["body"])
            if not body and kind != "replace":
                raise ToolError(f"{where}: an insert needs at least one `+` row")
        edits.append((start, end, body, order))
    spans = sorted((e for e in edits if e[1] > e[0]), key=lambda e: e[0])
    for x, y in zip(spans, spans[1:]):
        if y[0] < x[1]:
            raise ToolError(f"ranges {x[0] + 1}.={x[1]} and {y[0] + 1}.={y[1]} overlap; merge them into one operation")
    out = list(lines)
    changed: List[Tuple[int, int]] = []
    for start, end, body, _ in sorted(edits, key=lambda e: (e[0], e[1], e[3]), reverse=True):
        out[start:end] = body
        delta = len(body) - (end - start)
        changed = [(s + delta, e + delta) for s, e in changed]
        changed.append((start, start + len(body)))
    return out, sorted(changed)


def _excerpt(lines: List[str], changed: List[Tuple[int, int]]) -> str:
    if not lines:
        return "(empty file)"
    windows: List[List[int]] = []
    for s, e in changed:
        lo, hi = max(0, s - CONTEXT), min(len(lines), max(e, s + 1) + CONTEXT)
        if windows and lo <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], hi)
        else:
            windows.append([lo, hi])
    parts = [numbered(lines[lo:hi], lo + 1) for lo, hi in windows[:6]]
    return "\n…\n".join(parts) + (f"\n… ({len(windows) - 6} more changed regions)" if len(windows) > 6 else "")


def _edit_tool(session: Any) -> ToolDef:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        patch = p.get("input") or p.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            raise ToolError("input is required: a hashline patch starting with a `[path#TAG]` header")
        sections = parse_patch(patch)
        registers: Dict[str, List[str]] = {}
        report: List[str] = []
        files: List[str] = []
        for sec in sections:
            abs_path = resolve_to_cwd(sec["path"], session.cwd)
            with file_mutation_lock(abs_path):
                exists = os.path.isfile(abs_path)
                kinds = [o["kind"] for o in sec["ops"]]
                if not exists:
                    if sec["tag"] not in ("", "NEW", "0000") or any(k not in ("after", "mv") for k in kinds) or \
                            any(o["kind"] == "after" and o["a"] != "$" for o in sec["ops"]):
                        raise ToolError(f"{sec['path']} does not exist. To create it use `[{sec['path']}#NEW]` with `PUT >$:`")
                    text, bom, nl, trailing, lines = "", False, "\n", True, []
                else:
                    with open(abs_path, "rb") as f:
                        text, bom, nl = normalize(f.read())
                    current = tag_of(text)
                    if sec["tag"] != current:
                        raise ToolError(f"{sec['path']}: tag {sec['tag'] or '(missing)'} does not match the file (now "
                                        f"#{current}). It changed since you read it: read it again and rebuild the patch.")
                    lines, trailing = split_lines(text)
                if "rem" in kinds:
                    if len(kinds) > 1:
                        raise ToolError(f"{sec['path']}: REM cannot be combined with other operations")
                    os.remove(abs_path)
                    report.append(f"Deleted {sec['path']}")
                    files.append(abs_path)
                    continue
                new_lines, changed = apply_ops(lines, sec["ops"], registers, path=sec["path"])
                new_text = "\n".join(new_lines) + ("\n" if (trailing or not exists) and new_lines else "")
                dest = next((o["dest"] for o in sec["ops"] if o["kind"] == "mv"), None)
                target = resolve_to_cwd(dest, session.cwd) if dest else abs_path
                if dest and os.path.exists(target):
                    raise ToolError(f"cannot move to {dest}: it already exists")
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                with open(target, "wb") as f:
                    f.write((("﻿" if bom else "") + new_text.replace("\n", nl)).encode("utf-8"))
                if dest and exists:
                    os.remove(abs_path)
                shown = dest or sec["path"]
                added = sum(e - s for s, e in changed)
                verb = "Created" if not exists else ("Moved to" if dest and not changed else "Updated")
                report.append(f"{verb} [{shown}#{tag_of(new_text)}] ({len(lines)} -> {len(new_lines)} lines, {added} written)"
                              + (f"\n{_excerpt(new_lines, changed)}" if changed else ""))
                files.append(target)
        return text_result("\n\n".join(report), {"files": files})

    return ToolDef(
        name="edit", label="edit",
        description=(
            "Edit files with a hashline patch. Use only lines you saw in the latest `read` of the file.\n"
            "[PATH#TAG]            header per file; copy it from read (TAG = 4-hex snapshot)\n"
            "PUT N.=M:             replace lines N-M (inclusive) with the `+` rows that follow; `PUT N:` for one line\n"
            "PUT N*:               replace the multi-line syntax block opening on line N\n"
            "PUT <N: / PUT >N:     insert the `+` rows before / after line N; `PUT >N*:` after block N; `PUT >$:` appends\n"
            "CUT N.=M / CUT N* [@name]  delete lines or block (kept in a register); `PUT >N @name` / `PUT N* @name` pastes, no body\n"
            "REM                   delete the file      MV DEST   rename it\n"
            "New file: `[path#NEW]` then `PUT >$:`.\n"
            "Rules: body rows start with `+` (a lone `+` is a blank line); the rest of the row is verbatim, indent "
            "included. Never send removed or unchanged lines. All numbers refer to the file as read, even with "
            "several operations in one patch; ranges must not overlap. The result shows the new tag and the changed "
            "lines renumbered, so you can chain another edit without re-reading."),
        parameters={"type": "object", "properties": {"input": {"type": "string", "description": "the patch"}},
                    "required": ["input"]},
        execute=execute, prompt_snippet="Edit files with line-addressed patches")


def _tools(session: Any) -> Dict[str, ToolDef]:
    return {"read": _wrap_read(session), "edit": _edit_tool(session)}


CAPABILITIES = [Capability("hashline", "Hashline edits", "read shows numbered lines with a snapshot tag; edit takes "
                           "line-addressed patches instead of old/new text.", "Oh My Pi hashline edit mode", tools=_tools)]
