"""`approvals`: ask before a dangerous command runs (Hermes' command approval, OpenClaw's exec approvals).

Shell commands are matched against a short list of destructive patterns (recursive deletes, force pushes, history
rewrites, `sudo`, piping a download into a shell, dropping databases, formatting disks, ...), and file tools are
checked for paths outside the project. A match needs a decision:

    in the terminal UI     a picker: allow once / always allow this kind / deny
    through the gateway    the question is sent to the chat; reply `yes`, `always` or `no`
    nobody to ask          denied, and the model is told why (print mode, scheduled jobs, subagents)

"Always allow" is remembered per kind in `<agent-dir>/approvals.json`. Profile options:
`"approvals": {"mode": "ask" | "deny" | "off", "outside_project": true}`.

This is a guard against mistakes, not a security boundary: a command can be written to slip past pattern
matching. For isolation use the `sandbox` capability.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import Capability

PATTERNS: List[Tuple[str, str, str]] = [
    ("recursive-delete", r"\brm\s+(?:-[a-zA-Z]*\s+)*-[a-zA-Z]*[rR][a-zA-Z]*\b|\brm\s+(?:-[a-zA-Z]+\s+)*--recursive\b|"
                         r"\bRemove-Item\b[^|;&]*-Recurse|\b(?:rd|rmdir)\s+/s\b|\bdel\s+/[sq]\b", "recursive delete"),
    ("force-push", r"\bgit\s+push\b[^|;&]*(?:--force\b|--force-with-lease\b|\s-f\b)", "git force push"),
    ("history-rewrite", r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*f|filter-branch|checkout\s+--\s+\.|restore\s+\.)", "discarding or rewriting git work"),
    ("privilege", r"(?:^|[\s;&|])(?:sudo|doas|runas)\s", "running with elevated privileges"),
    ("pipe-to-shell", r"\b(?:curl|wget|iwr|Invoke-WebRequest)\b[^|;&]*\|\s*(?:sudo\s+)?(?:ba|z|k)?sh\b|\biex\s*\(", "piping a download into a shell"),
    ("database-drop", r"\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b", "dropping database objects"),
    ("disk", r"\bmkfs\b|\bdd\b[^|;&]*\bof=/dev/|\bformat\s+[a-zA-Z]:|>\s*/dev/sd[a-z]\b|\bdiskpart\b", "writing to a disk device"),
    ("permissions", r"\bchmod\s+(?:-[a-zA-Z]*\s+)*-?[a-zA-Z]*R[a-zA-Z]*\s+0?777\b|\bchown\s+-R\b", "recursive permission change"),
    ("power", r"(?:^|[\s;&|])(?:shutdown|reboot|halt|poweroff)\b|\bStop-Computer\b|\bRestart-Computer\b", "shutting the machine down"),
    ("kill-all", r"\bkill\s+-9\s+-1\b|\bkillall\b|\btaskkill\b[^|;&]*/f\b[^|;&]*/im\b", "killing processes broadly"),
    ("publish", r"\b(?:npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\bcargo\s+publish\b|\bgh\s+release\s+create\b", "publishing a package or release"),
    ("container-prune", r"\bdocker\s+(?:system|volume|image)\s+prune\b|\bkubectl\s+delete\b", "deleting containers or cluster resources"),
]
_COMPILED = [(k, re.compile(rx, re.I), d) for k, rx, d in PATTERNS]
FILE_TOOLS = {"write", "edit"}


def classify_command(command: str) -> Optional[Tuple[str, str]]:
    for key, rx, desc in _COMPILED:
        if rx.search(command or ""):
            return key, desc
    return None


def _store(session: Any) -> Path:
    return Path(session.agent_dir) / "approvals.json"


def _read_store(session: Any, now: Optional[float] = None) -> Tuple[List[str], Dict[str, float], bool]:
    """Return (permanent_keys, active_timed_grants, expired_were_pruned)."""
    ts = time.time() if now is None else float(now)
    try:
        d = json.loads(_store(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], {}, False
    if not isinstance(d, dict):
        return [], {}, False
    perm = [str(x) for x in d.get("always") or [] if isinstance(x, str) and x]
    raw_timed = d.get("timed") if isinstance(d.get("timed"), dict) else {}
    timed: Dict[str, float] = {}
    pruned = False
    for k, exp in raw_timed.items():
        try:
            exp_f = float(exp)
        except (TypeError, ValueError):
            pruned = True
            continue
        if exp_f > ts:
            timed[str(k)] = exp_f
        else:
            pruned = True
    return perm, timed, pruned


def _write_store(session: Any, perm: List[str], timed: Dict[str, float]) -> None:
    keys = sorted(set(perm))
    payload: Dict[str, Any] = {"always": keys}
    if timed:
        payload["timed"] = {str(k): float(v) for k, v in sorted(timed.items())}
    p = _store(session)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def always_allowed(session: Any, now: Optional[float] = None) -> List[str]:
    perm, timed, pruned = _read_store(session, now=now)
    if pruned:
        try:
            _write_store(session, perm, timed)
        except OSError:
            pass
    return sorted(set(perm) | set(timed))


def timed_grants(session: Any, now: Optional[float] = None) -> Dict[str, float]:
    """Active time-bounded standing grants {key: expires_at_epoch}."""
    perm, timed, pruned = _read_store(session, now=now)
    if pruned:
        try:
            _write_store(session, perm, timed)
        except OSError:
            pass
    return timed


def remember(session: Any, key: str, expires_in_seconds: Optional[float] = None) -> None:
    perm, timed, _ = _read_store(session)
    if expires_in_seconds is not None:
        ttl = max(0.0, float(expires_in_seconds))
        if ttl <= 0:
            return
        timed[str(key)] = time.time() + ttl
    else:
        if str(key) not in perm:
            perm.append(str(key))
        timed.pop(str(key), None)
    _write_store(session, perm, timed)


# ------------------------------------------------------------------------------------------- span parser & policy
_WRAPPER_BINS = {"env", "command", "nohup", "time", "nice", "ionice"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SECURITY_ORDER = {"full": 0, "allowlist": 1, "deny": 2}
_ASK_ORDER = {"off": 0, "on-miss": 1, "always": 2}


def _extract_subshells(command: str) -> List[str]:
    """Find $(...) and `...` subcommands outside single quotes for recursive span inspection."""
    subs: List[str] = []
    i, n = 0, len(command)
    in_sq = False
    in_dq = False
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq:
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                depth = 1
                j = i + 2
                sq2 = dq2 = False
                while j < n and depth > 0:
                    c2 = command[j]
                    if c2 == "\\" and not sq2 and j + 1 < n:
                        j += 2
                        continue
                    if c2 == "'" and not dq2:
                        sq2 = not sq2
                    elif c2 == '"' and not sq2:
                        dq2 = not dq2
                    elif not sq2 and not dq2:
                        if c2 == "(":
                            depth += 1
                        elif c2 == ")":
                            depth -= 1
                    j += 1
                if depth == 0:
                    inner = command[i + 2:j - 1]
                    if inner.strip():
                        subs.append(inner)
                    i = j
                    continue
            elif ch == "`":
                j = i + 1
                while j < n and command[j] != "`":
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    j += 1
                if j < n:
                    inner = command[i + 1:j]
                    if inner.strip():
                        subs.append(inner)
                    i = j + 1
                    continue
        i += 1
    return subs


def split_command_spans(command: str) -> List[List[str]]:
    """Split a shell command into per-command token spans across &&, ||, ;, |, &, and newlines."""
    text = str(command or "").strip()
    if not text:
        return []
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|\n")
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    spans: List[List[str]] = []
    cur: List[str] = []
    seps = {";", "&&", "||", "|", "&", "\n", "|&"}
    for tok in tokens:
        if tok in seps or (tok and all(c in ";&|\n" for c in tok)):
            if cur:
                spans.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        spans.append(cur)
    for sub in _extract_subshells(text):
        sub_spans = split_command_spans(sub)
        if not sub_spans:
            return []  # unparseable subshell -> refuse to bypass allowlist
        spans.extend(sub_spans)
    return spans


def _norm_bin(token: str) -> str:
    name = os.path.basename(token.strip("\"'")).lower()
    if os.name == "nt" and name.endswith(".exe"):
        name = name[:-4]
    elif name.endswith(".exe"):
        name = name[:-4]
    return name


def extract_command_bins(command: str) -> List[str]:
    """Return the normalized executable token for every command span in `command`."""
    spans = split_command_spans(command)
    bins: List[str] = []
    for span in spans:
        idx = 0
        while idx < len(span):
            tok = span[idx]
            if _ENV_ASSIGN_RE.match(tok):
                idx += 1
                continue
            b = _norm_bin(tok)
            if b in _WRAPPER_BINS:
                idx += 1
                while idx < len(span) and (span[idx].startswith("-") or _ENV_ASSIGN_RE.match(span[idx])):
                    idx += 1
                continue
            bins.append(tok)
            break
    return bins


def _bin_allowed(raw_bin: str, allowed_bins: List[str]) -> bool:
    norm = _norm_bin(raw_bin)
    raw_low = raw_bin.strip("\"'").lower()
    for pat in allowed_bins:
        p = str(pat).strip()
        if not p:
            continue
        p_low = p.lower()
        p_norm = _norm_bin(p)
        if fnmatch.fnmatch(raw_low, p_low) or fnmatch.fnmatch(norm, p_norm) or norm == p_norm:
            return True
    return False


def effective_policy(session: Any) -> Dict[str, Any]:
    """Resolve `profile['approvals']` enforcing immutable `min_security` / `max_ask` floors."""
    opt = session.profile.get("approvals") if isinstance(session.profile.get("approvals"), dict) else {}
    base_prof = getattr(session, "base_profile", None) or {}
    base_opt = base_prof.get("approvals") if isinstance(base_prof.get("approvals"), dict) else {}
    settings_obj = getattr(session, "settings", None)
    set_opt = settings_obj.get("approvals") if settings_obj is not None and hasattr(settings_obj, "get") else {}
    if not isinstance(set_opt, dict):
        set_opt = {}

    structured = any(k in opt or k in base_opt or k in set_opt
                     for k in ("security", "ask", "min_security", "max_ask", "allowed_bins", "allowlist"))
    raw_sec = str(opt.get("security") or ("deny" if opt.get("mode") == "deny" else "full")).lower()
    if raw_sec not in _SECURITY_ORDER:
        raw_sec = "full"
    raw_ask = str(opt.get("ask") or ("off" if opt.get("mode") in ("off", "deny") else "on-miss")).lower()
    if raw_ask not in _ASK_ORDER:
        raw_ask = "on-miss"

    # Immutable floors: pick the strictest min_security and strictest (lowest) max_ask across base/settings/opt
    min_candidates = [str(d["min_security"]).lower() for d in (opt, base_opt, set_opt)
                      if str(d.get("min_security") or "").lower() in _SECURITY_ORDER]
    min_sec = max(min_candidates, key=lambda s: _SECURITY_ORDER[s]) if min_candidates else None
    if min_sec and _SECURITY_ORDER[raw_sec] < _SECURITY_ORDER[min_sec]:
        raw_sec = min_sec

    max_candidates = [str(d["max_ask"]).lower() for d in (opt, base_opt, set_opt)
                      if str(d.get("max_ask") or "").lower() in _ASK_ORDER]
    max_ask = min(max_candidates, key=lambda a: _ASK_ORDER[a]) if max_candidates else None
    if max_ask and _ASK_ORDER[raw_ask] > _ASK_ORDER[max_ask]:
        raw_ask = max_ask

    bins_raw = opt.get("allowed_bins") if opt.get("allowed_bins") is not None else opt.get("allowlist")
    allowed_bins = [str(b) for b in (bins_raw or []) if str(b).strip()]
    ttl = opt.get("grant_ttl_seconds")
    return {
        "structured": structured,
        "mode": str(opt.get("mode") or "ask"),
        "security": raw_sec,
        "ask": raw_ask,
        "min_security": min_sec,
        "max_ask": max_ask,
        "allowed_bins": allowed_bins,
        "outside_project": opt.get("outside_project", True),
        "grant_ttl_seconds": float(ttl) if ttl is not None else None,
    }


def _outside_project(session: Any, path: str) -> bool:
    try:
        from ..tools.base import resolve_to_cwd
        target = Path(resolve_to_cwd(path, session.cwd)).resolve()
        root = Path(session.cwd).resolve()
        return root != target and root not in target.parents
    except (OSError, ValueError):
        return False


def needs_approval(session: Any, tool_name: str, args: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """(kind, what it is, the exact thing to show) when this call needs a decision."""
    pol = effective_policy(session)
    if tool_name == "bash":
        tool = session.all_tools().get("bash")
        if tool is not None and str(tool.source).endswith(":sandbox"):
            return None  # already isolated in a container
        cmd = str(args.get("command") or "")
        hit = classify_command(cmd)
        if hit:
            return hit[0], hit[1], cmd[:300]
        if pol["structured"] and pol["security"] == "allowlist":
            bins = extract_command_bins(cmd)
            if not bins:
                return "allowlist-miss", "command could not be parsed for allowlist check", cmd[:300]
            bad = [b for b in bins if not _bin_allowed(b, pol["allowed_bins"])]
            if bad:
                return f"bin:{_norm_bin(bad[0])}", f"running '{_norm_bin(bad[0])}' (not in allowed_bins)", cmd[:300]
        if pol["structured"] and pol["ask"] == "always":
            bins = extract_command_bins(cmd)
            bname = _norm_bin(bins[0]) if bins else "bash"
            return f"exec:{bname}", f"running shell command ({bname})", cmd[:300]
    elif tool_name in FILE_TOOLS and pol["outside_project"] and isinstance(args.get("path"), str):
        if _outside_project(session, args["path"]):
            return "outside-project", "changing a file outside the project", args["path"]
    return None


def decide(session: Any, kind: str, desc: str, detail: str) -> str:
    """'once' | 'always' | 'deny' from whoever can answer."""
    question = f"Approval needed — {desc}:\n  {detail}"
    approver = getattr(session, "approver", None)
    if callable(approver):  # the gateway asks in the chat
        try:
            return str(approver(question) or "deny")
        except Exception:
            return "deny"
    ui = session.ui
    if ui is not None and getattr(ui, "has_ui", False):
        options = ["Allow once", f"Always allow: {desc}", "Deny"]
        pick = ui.ext_select(title=question, options=options)
        return {options[0]: "once", options[1]: "always"}.get(pick or "", "deny")
    return "unattended"


def _gate(session: Any, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
    pol = effective_policy(session)
    if not pol["structured"]:
        mode = pol["mode"]
        if mode == "off":
            return None
        hit = needs_approval(session, tool_name, args)
        if hit is None:
            return None
        kind, desc, detail = hit
        granted = getattr(session, "_approved_kinds", None)
        if granted is None:
            granted = session._approved_kinds = set()
        if kind in granted or kind in always_allowed(session):
            return None
        if mode == "deny":
            return f"Blocked by policy ({desc}). This profile never allows it; find another way or ask the user to do it."
        answer = decide(session, kind, desc, detail)
        if answer == "once":
            return None
        if answer == "always":
            remember(session, kind, expires_in_seconds=pol["grant_ttl_seconds"])
            granted.add(kind)
            return None
        if answer == "unattended":
            return (f"Blocked: {desc} needs the user's approval, and nobody is available to give it in this run. "
                    "Do not retry it; finish what you can and report that this step is waiting for approval.")
        return f"The user denied this ({desc}). Do not retry it; ask what they would prefer instead."

    # Structured OpenClaw policy path
    if pol["security"] == "deny" and (tool_name == "bash" or tool_name in FILE_TOOLS):
        if tool_name == "bash" or (pol["outside_project"] and isinstance(args.get("path"), str) and _outside_project(session, args["path"])):
            return "Blocked by policy (security=deny). This profile never allows it; find another way or ask the user to do it."
    hit = needs_approval(session, tool_name, args)
    if hit is None:
        return None
    kind, desc, detail = hit
    granted = getattr(session, "_approved_kinds", None)
    if granted is None:
        granted = session._approved_kinds = set()
    if kind in granted or kind in always_allowed(session):
        return None
    if pol["ask"] == "off":
        return f"Blocked by policy ({desc}; ask=off). This profile does not allow unapproved execution."
    answer = decide(session, kind, desc, detail)
    if answer == "once":
        return None
    if answer == "always":
        remember(session, kind, expires_in_seconds=pol["grant_ttl_seconds"])
        granted.add(kind)
        return None
    if answer == "unattended":
        return (f"Blocked: {desc} needs the user's approval, and nobody is available to give it in this run. "
                "Do not retry it; finish what you can and report that this step is waiting for approval.")
    return f"The user denied this ({desc}). Do not retry it; ask what they would prefer instead."


def _commands(session: Any) -> Dict[str, Any]:
    def run(args: str) -> str:
        word = args.strip().lower()
        if word == "reset":
            try:
                _store(session).unlink()
            except OSError:
                pass
            session._approved_kinds = set()
            return "Forgot every \"always allow\" decision."
        kept = always_allowed(session)
        timed = timed_grants(session)
        now = time.time()
        timed_info = ", ".join(f"{k} ({max(1, int(v - now))}s left)" for k, v in sorted(timed.items()))
        return ("Always allowed: " + (", ".join(kept) or "nothing")
                + (f"\nTimed grants: {timed_info}" if timed_info else "")
                + "\nKinds that need approval: " + ", ".join(k for k, _r, _d in PATTERNS) + ", outside-project\n"
                "/approvals reset forgets the always-allow list.")
    return {"approvals": ("Show or reset what is always allowed", run)}


CAPABILITIES = [Capability("approvals", "Command approvals", "Ask before destructive shell commands and edits outside the "
                           "project; answer in the UI or from chat.", "Hermes command approval, OpenClaw exec approvals",
                           gate=_gate, commands=_commands)]
