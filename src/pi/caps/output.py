"""`quiet-output` and `secrets`: clean up what tools hand back before the model reads it.

`quiet-output` (OpenClaw's tokenjuice) shrinks noisy shell output without changing its meaning:
  - terminal colour codes and carriage-return progress redraws are removed (only the final state of a progress bar
    stays);
  - runs of identical or near-identical lines (the same line differing only in numbers, such as download progress
    or `test 12/800 passed`) collapse to the first, a count, and the last;
  - long runs of blank lines collapse to one.
The exit code line and everything else stay as they were. Typical install and test logs lose 60-90% of their size.

`secrets` (Oh My Pi's secret redaction) replaces secret values in tool results with `[REDACTED:NAME]` before they
reach the model or the session file: the values of environment variables whose names look like credentials
(`*_KEY`, `*_TOKEN`, `*_SECRET`, `*PASSWORD*`, ...), anything listed in `<agent-dir>/secrets.txt` (one
`NAME=value` per line), and well-known token shapes (GitHub, OpenAI / Anthropic, AWS, Slack, Google, private key
blocks). It protects against accidents such as `cat .env`; it does not restore values when the model needs them,
so commands should keep reading secrets from the environment.
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import Capability

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_NUM = re.compile(r"\d+(?:[.,:]\d+)*%?")
MIN_RUN = 4          # collapse runs of at least this many similar lines
MIN_SAVING = 200     # leave short outputs alone


def _normalize_lines(text: str) -> List[str]:
    text = _ANSI.sub("", text)
    lines: List[str] = []
    for raw in text.split("\n"):
        if "\r" in raw:  # a progress bar redrawn in place: keep what was last on screen
            parts = [p for p in raw.split("\r") if p.strip()]
            raw = parts[-1] if parts else ""
        lines.append(raw.rstrip())
    return lines


def compact(text: str) -> str:
    lines = _normalize_lines(text)
    out: List[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            j = i
            while j < n and not lines[j].strip():
                j += 1
            out.append("")
            i = j
            continue
        shape = _NUM.sub("#", line)
        j = i + 1
        while j < n and lines[j].strip() and _NUM.sub("#", lines[j]) == shape:
            j += 1
        run = j - i
        if run >= MIN_RUN:
            out.append(line)
            out.append(f"  [... {run - 2} similar lines ...]")
            out.append(lines[j - 1])
        else:
            out.extend(lines[i:j])
        i = j
    return "\n".join(out).strip("\n")


# ------------------------------------------------------------------------------------------- tokenjuice reducers
_PYTEST_PASS_RE = re.compile(r"(?:\s+PASSED\b|^\.{5,}$|\[\s*\d+%\]$)")
_PYTEST_KEEP_RE = re.compile(
    r"^(?:={3,}|FAILED\b|ERROR\b|E\s+|_+\s+.*\s+_+$|short test summary|Collecting|collected\s+\d+|"
    r".*\b(?:FAILED|ERROR|XFAIL|AssertionError|Traceback|SyntaxError|ImportError|ModuleNotFoundError)\b)",
    re.I,
)
_GIT_PROGRESS_RE = re.compile(
    r"^(?:remote:\s*)?(?:Counting objects|Compressing objects|Receiving objects|Resolving deltas|Updating files|Unpacking objects):\s*\d+%",
    re.I,
)
_GIT_HINT_RE = re.compile(r'^\s*\(use "git [^"]+" to .*\)\s*$')
_GIT_KEEP_RE = re.compile(
    r"^(?:fatal:|error:|warning:|CONFLICT\b|Auto-merging\b|On branch\b|Your branch\b|HEAD detached|"
    r"Changes to be committed:|Changes not staged for commit:|Untracked files:|"
    r"diff --git\b|index [0-9a-f]+\.\.[0-9a-f]+|---\s|\+\+\+\s|@@\s|"
    r"\s*(?:modified|new file|deleted|renamed|copied|both modified|unmerged):|\s*[MADRCU?]{1,2}\s+|"
    r".*\s->\s.*|!\s*\[rejected\]|Fast-forward|Already up to date)",
    re.I,
)
_NPM_NOISE_RE = re.compile(
    r"^(?:npm\s+(?:http|timing|verb|sill)\b|.*idealTree|.*reify:|Progress:\s|Packages:\s+[+-]|"
    r"Downloading\s|Fetching\s|Resolving\s|Extracting\s|[|/\-\\]\s*$)",
    re.I,
)
_NPM_KEEP_RE = re.compile(
    r"(?:\bERR!\b|\bELIFECYCLE\b|\bERROR\b|\bFAIL(?:ED)?\b|\bWARN\b|added\s+\d+\s+package|"
    r"removed\s+\d+\s+package|changed\s+\d+\s+package|up to date|audited\s+\d+|vulnerabilit|Done in\s)",
    re.I,
)
_CARGO_NOISE_RE = re.compile(
    r"^\s*(?:Compiling|Checking|Downloading|Downloaded|Fresh|Locking|Updating|Blocking waiting for file lock)\s+\S+",
)
_CARGO_PASS_RE = re.compile(r"^test\s+\S+.*\s\.\.\.\s+ok\s*$")
_CARGO_KEEP_RE = re.compile(
    r"^(?:error(?:\[[^\]]+\])?:|warning:|test\s+\S+.*\s\.\.\.\s+FAILED|failures:|test result:|"
    r"Finished\b|Running\b|\s*-->\s|\s*\d*\s*\||thread '.*' panicked at)",
    re.I,
)
_DOCKER_NOISE_RE = re.compile(
    r"^(?:#\d+\s+(?:\[\d+/\d+\]|sha256:|DONE\b|CACHED\b|transferring\b|load build|resolve image|exporting layers)|"
    r"\s*--->\s*(?:Using cache|[0-9a-f]{8,})|"
    r"[0-9a-f]{6,16}:\s*(?:Pulling fs layer|Waiting|Downloading|Verifying Checksum|Download complete|Extracting|Pull complete|Already exists))",
    re.I,
)
_DOCKER_KEEP_RE = re.compile(
    r"(?:\bERROR\b|failed to solve|exit code|Successfully\s+(?:built|tagged)|naming to\b|writing image\b|"
    r"^Step\s+\d+/\d+\s*:|^CONTAINER ID\b)",
    re.I,
)


def _detect_reducer(command: str) -> Optional[str]:
    if not command or not command.strip():
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    skip = {"sudo", "env", "command", "nohup", "time", "nice"}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("&&", "||", ";", "|"):
            i += 1
            continue
        if "=" in tok and not tok.startswith(("-", "/")) and not tok.split("=", 1)[0].isdigit():
            i += 1
            continue
        base = Path(tok.strip("\"'")).name.lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base in skip:
            i += 1
            continue
        if base in ("python", "python3", "py") and i + 2 < len(tokens) and tokens[i + 1] == "-m":
            mod = tokens[i + 2].lower()
            if mod == "pytest":
                return "pytest"
        if base in ("pytest", "py.test"):
            return "pytest"
        if base == "git":
            return "git"
        if base in ("npm", "pnpm"):
            return base
        if base == "cargo":
            return "cargo"
        if base == "docker":
            return "docker"
        # advance to next chained command if any
        while i < len(tokens) and tokens[i] not in ("&&", "||", ";", "|"):
            i += 1
        i += 1
    return None


def _reduce_pytest(lines: List[str]) -> str:
    out: List[str] = []
    in_failure_block = False
    passed_count = 0
    for line in lines:
        s = line.strip()
        if re.match(r"^={3,}\s*(?:FAILURES|ERRORS|short test summary info)\b", s, re.I):
            if passed_count:
                out.append(f"[pytest: {passed_count} passing test line(s) collapsed]")
                passed_count = 0
            in_failure_block = True
            out.append(line)
            continue
        if in_failure_block and re.match(r"^={3,}\s*.*\s*={3,}$", s):
            in_failure_block = False
        if in_failure_block or _PYTEST_KEEP_RE.search(line):
            if passed_count:
                out.append(f"[pytest: {passed_count} passing test line(s) collapsed]")
                passed_count = 0
            out.append(line)
        elif _PYTEST_PASS_RE.search(s) or (s and set(s) <= {".", "s", " "}):
            passed_count += 1
        elif s:
            out.append(line)
    if passed_count:
        out.append(f"[pytest: {passed_count} passing test line(s) collapsed]")
    return "\n".join(out).strip("\n")


def _reduce_git(lines: List[str]) -> str:
    out: List[str] = []
    prog_count = 0
    changed_files: List[str] = []
    for line in lines:
        if _GIT_HINT_RE.match(line):
            continue
        if _GIT_PROGRESS_RE.match(line.strip()):
            prog_count += 1
            continue
        if prog_count:
            out.append(f"[git: {prog_count} transfer progress line(s) collapsed]")
            prog_count = 0
        if line.startswith("diff --git "):
            changed_files.append(line)
        out.append(line)
    if prog_count:
        out.append(f"[git: {prog_count} transfer progress line(s) collapsed]")
    # Collapse overly long untracked/log/context blocks while keeping errors and +/- changes
    if len(out) > 80:
        kept: List[str] = []
        ctx_run: List[str] = []
        for line in out:
            is_important = _GIT_KEEP_RE.search(line) or line.startswith(("+", "-")) or line.startswith("[git:")
            if is_important:
                if len(ctx_run) > 6:
                    kept.extend(ctx_run[:2])
                    kept.append(f"  [... {len(ctx_run) - 4} context/unchanged lines collapsed ...]")
                    kept.extend(ctx_run[-2:])
                else:
                    kept.extend(ctx_run)
                ctx_run = []
                kept.append(line)
            else:
                ctx_run.append(line)
        if len(ctx_run) > 6:
            kept.extend(ctx_run[:2])
            kept.append(f"  [... {len(ctx_run) - 4} context/unchanged lines collapsed ...]")
            kept.extend(ctx_run[-2:])
        else:
            kept.extend(ctx_run)
        out = kept
    return "\n".join(out).strip("\n")


def _reduce_npm(lines: List[str], name: str) -> str:
    out: List[str] = []
    noise = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if _NPM_KEEP_RE.search(line):
            if noise:
                out.append(f"[{name}: {noise} verbose progress line(s) collapsed]")
                noise = 0
            out.append(line)
        elif _NPM_NOISE_RE.match(s):
            noise += 1
        else:
            out.append(line)
    if noise:
        out.append(f"[{name}: {noise} verbose progress line(s) collapsed]")
    return "\n".join(out).strip("\n")


def _reduce_cargo(lines: List[str]) -> str:
    out: List[str] = []
    compiled = 0
    passed = 0
    in_failures = False
    for line in lines:
        s = line.strip()
        if s == "failures:":
            in_failures = True
        elif s.startswith("test result:"):
            in_failures = False
        if in_failures or _CARGO_KEEP_RE.search(line):
            if compiled:
                out.append(f"[cargo: {compiled} build step(s) collapsed]")
                compiled = 0
            if passed:
                out.append(f"[cargo: {passed} passing test(s) collapsed]")
                passed = 0
            out.append(line)
        elif _CARGO_PASS_RE.match(s):
            passed += 1
        elif _CARGO_NOISE_RE.match(line):
            compiled += 1
        elif s:
            out.append(line)
    if compiled:
        out.append(f"[cargo: {compiled} build step(s) collapsed]")
    if passed:
        out.append(f"[cargo: {passed} passing test(s) collapsed]")
    return "\n".join(out).strip("\n")


def _reduce_docker(lines: List[str]) -> str:
    out: List[str] = []
    noise = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if _DOCKER_KEEP_RE.search(line):
            if noise:
                out.append(f"[docker: {noise} build/layer progress line(s) collapsed]")
                noise = 0
            out.append(line)
        elif _DOCKER_NOISE_RE.match(line):
            noise += 1
        else:
            out.append(line)
    if noise:
        out.append(f"[docker: {noise} build/layer progress line(s) collapsed]")
    return "\n".join(out).strip("\n")


def reduce_command_output(command: str, text: str) -> Tuple[str, Optional[str]]:
    """Apply command-aware tokenjuice reduction for git, pytest, npm/pnpm, cargo, and docker."""
    kind = _detect_reducer(command)
    if not kind:
        return text, None
    lines = _normalize_lines(text)
    if kind == "pytest":
        reduced = _reduce_pytest(lines)
    elif kind == "git":
        reduced = _reduce_git(lines)
    elif kind in ("npm", "pnpm"):
        reduced = _reduce_npm(lines, kind)
    elif kind == "cargo":
        reduced = _reduce_cargo(lines)
    elif kind == "docker":
        reduced = _reduce_docker(lines)
    else:
        return text, None
    return compact(reduced), kind


def compact_command(command: str, text: str) -> str:
    reduced, kind = reduce_command_output(command, text)
    return reduced if kind is not None else compact(text)


def _quiet_after(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if tool_name not in ("bash", "process"):
        return None
    command = str((args or {}).get("command") or "")
    content = list(result.get("content") or [])
    changed, saved, reducer_used = False, 0, None
    for k, b in enumerate(content):
        orig = b.get("text", "")
        if b.get("type") != "text" or len(orig) < 400:
            continue
        reduced, reducer = reduce_command_output(command, orig)
        new = reduced if reducer is not None else compact(orig)
        threshold = 100 if reducer is not None else MIN_SAVING
        if len(orig) - len(new) >= threshold:
            saved += len(orig) - len(new)
            content[k] = dict(b, text=new)
            changed = True
            if reducer is not None:
                reducer_used = reducer
    if not changed:
        return None
    details = result.get("details")
    if isinstance(details, dict):
        details = {**details, "compacted": saved}
        if reducer_used:
            details["reducer"] = reducer_used
    return {**result, "content": content, "details": details}


# ------------------------------------------------------------------------------------------- secrets
_NAME = re.compile(r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIALS?|API_?KEY|AUTH)(?:_|$)|PASSWORD|SECRET", re.I)
_SHAPES: List[Tuple[str, re.Pattern]] = [
    ("GITHUB_TOKEN", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OPENAI_KEY", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("GOOGLE_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("GOOGLE_OAUTH", re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{24,}=*")),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
]
MIN_SECRET_LEN = 8


def known_secrets(session: Any) -> List[Tuple[str, str]]:
    """(name, value) pairs to mask, longest value first so a short one never splits a long one."""
    found: Dict[str, str] = {}
    for name, value in os.environ.items():
        if _NAME.search(name) and len(value) >= MIN_SECRET_LEN and not value.lower() in ("true", "false"):
            found[value] = name
    try:
        for line in (Path(session.agent_dir) / "secrets.txt").read_text(encoding="utf-8").splitlines():
            name, sep, value = line.strip().partition("=")
            if sep and len(value.strip()) >= MIN_SECRET_LEN and not line.lstrip().startswith("#"):
                found[value.strip()] = name.strip() or "SECRET"
    except OSError:
        pass
    return sorted(((n, v) for v, n in found.items()), key=lambda nv: -len(nv[1]))


def redact(text: str, secrets: List[Tuple[str, str]]) -> Tuple[str, int]:
    count = 0
    for name, value in secrets:
        if value in text:
            count += text.count(value)
            text = text.replace(value, f"[REDACTED:{name}]")
    for name, rx in _SHAPES:
        text, n = rx.subn(f"[REDACTED:{name}]", text)
        count += n
    return text, count


def _secrets_after(session: Any, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cache = getattr(session, "_secret_values", None)
    if cache is None:
        cache = session._secret_values = known_secrets(session)
    content = list(result.get("content") or [])
    total = 0
    for k, b in enumerate(content):
        if b.get("type") == "text" and b.get("text"):
            new, n = redact(b["text"], cache)
            if n:
                total += n
                content[k] = dict(b, text=new)
    if not total:
        return None
    details = result.get("details")
    details = {**details, "redacted": total} if isinstance(details, dict) else details
    return {**result, "content": content, "details": details}


def _secrets_prompt(session: Any) -> str:
    session._secret_values = None  # re-read the environment and secrets.txt with the capability
    return ""


CAPABILITIES = [
    Capability("quiet-output", "Quiet shell output", "Strip colour codes and progress redraws and collapse repeated lines in "
               "shell output before the model reads it.", "OpenClaw tokenjuice", after_tool=_quiet_after),
    Capability("secrets", "Secret redaction", "Mask credentials (environment values, secrets.txt, known token shapes) in tool "
               "results before they reach the model or the session file.", "Oh My Pi secret redaction",
               prompt=_secrets_prompt, after_tool=_secrets_after),
]
