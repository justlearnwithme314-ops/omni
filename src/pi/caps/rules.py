"""`rules`: project rules, including ones that fire only when the model breaks them (Oh My Pi's rules and TTSR).

A rule is a markdown file with frontmatter:

    ---
    name: no-any
    description: TypeScript code must not use `any`
    condition: ":\\s*any\\b|as any\\b"        # a regular expression (or a list of them)
    ---
    Do not use `any`. Use a precise type, `unknown` with narrowing, or a generic.

- A rule **with `condition`** costs nothing until it is needed: its text is not in the prompt. When the model's
  output (its reply, or the arguments of a tool call such as the content of an edit) matches the pattern, the rule
  is sent to the model as a correction and it continues, fixing what it just wrote. Each rule fires once per
  session (`repeat: true` lets it fire again).
- When `stream_abort: true` is set in the rule frontmatter or `profile["rules"]["stream_abort"]`, `_on_stream_update`
  performs mid-stream TTSR: inspecting `message_update` deltas, aborting the stream (`session.abort()`), emitting
  `ttsr_triggered`, and steering a correction immediately.
- A rule with `question` uses optional LLM evaluation (`evaluate_judge_rule`).
- A rule with `alwaysApply: true` (and no condition/question) is part of the prompt from the start.
- Any other rule is listed by name and description, and the model reads the file when the topic comes up.

Rules are read from `<agent-dir>/rules/`, and in trusted projects from `.omni/rules/`, `.pi/rules/` and `.omp/rules/`.
Opt-in starter rules load when `profile["rules"]["bundled"]` is truthy. `/rules` lists them and what has fired.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import Capability

MAX_ALWAYS_CHARS = 6000


def bundled_rules() -> List[Dict[str, Any]]:
    """Opt-in starter rule library loaded when `profile['rules']['bundled']` is truthy."""
    return [
        {
            "name": "no-secrets-in-output",
            "description": "Never emit raw private keys, AWS keys, or API secrets in responses or edits",
            "body": "Remove hardcoded secrets, API keys, or private keys; read credentials from environment variables or a secret store instead.",
            "path": "<bundled:no-secrets-in-output>",
            "patterns": [re.compile(r"(?:sk-(?:ant-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----)")],
            "bad": [],
            "always": False,
            "repeat": False,
            "stream_abort": False,
            "question": "",
            "model": None,
            "bundled": True,
        },
        {
            "name": "no-destructive-root-rm",
            "description": "Never run destructive rm -rf / commands",
            "body": "Do not execute `rm -rf /`. Target only explicit project-scoped paths and double-check before deleting.",
            "path": "<bundled:no-destructive-root-rm>",
            "patterns": [re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+/(?:\s|$|[\"'])")],
            "bad": [],
            "always": False,
            "repeat": False,
            "stream_abort": True,
            "question": "",
            "model": None,
            "bundled": True,
        },
        {
            "name": "verify-before-claiming",
            "description": "Run tests or verification commands before claiming a change passes",
            "body": "Verify your changes by running the relevant test command and reporting actual observed results.",
            "path": "<bundled:verify-before-claiming>",
            "patterns": [],
            "bad": [],
            "always": False,
            "repeat": False,
            "stream_abort": False,
            "question": "",
            "model": None,
            "bundled": True,
        },
    ]


def _rules_cfg(session: Any) -> Dict[str, Any]:
    prof = getattr(session, "profile", None)
    if isinstance(prof, dict) and isinstance(prof.get("rules"), dict):
        return prof["rules"]
    return {}


def _bool_flag(val: Any) -> bool:
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def discover(session: Any) -> List[Dict[str, Any]]:
    from .. import resources as res
    roots = [Path(session.agent_dir) / "rules"]
    if session.trusted:
        roots += [Path(session.cwd) / d / "rules" for d in (".omni", ".pi", ".omp")]
    rules: List[Dict[str, Any]] = []
    seen = set()
    for root in roots:
        if not root.is_dir():
            continue
        for f in sorted(root.glob("*.md")):
            try:
                fm, body = res.parse_frontmatter(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            name = str(fm.get("name") or f.stem).strip()
            if not body.strip() or name in seen:
                continue
            seen.add(name)
            raw = fm.get("condition") or fm.get("ttsrTrigger") or fm.get("ttsr_trigger")
            patterns, bad = [], []
            for c in (raw if isinstance(raw, list) else [raw] if raw else []):
                try:
                    patterns.append(re.compile(str(c), re.M))
                except re.error as e:
                    bad.append(f"{c!r}: {e}")
            question = str(fm.get("question") or "").strip()
            rules.append({
                "name": name,
                "description": str(fm.get("description") or "").strip(),
                "body": body.strip(),
                "path": str(f),
                "patterns": patterns,
                "bad": bad,
                "always": _bool_flag(fm.get("alwaysApply") or fm.get("always_apply")) and not patterns and not question,
                "repeat": _bool_flag(fm.get("repeat")),
                "stream_abort": _bool_flag(fm.get("stream_abort") or fm.get("streamAbort")),
                "question": question,
                "model": str(fm.get("model") or "").strip() or None,
            })
    if _rules_cfg(session).get("bundled"):
        for r in bundled_rules():
            if r["name"] not in seen:
                seen.add(r["name"])
                rules.append(dict(r))
    return rules


def _state(session: Any) -> Dict[str, Any]:
    st = getattr(session, "_rules", None)
    if st is None:
        st = session._rules = {
            "rules": discover(session),
            "unsub": None,
            "stream_aborted": False,
            "aborted_msgs": set(),
            "stream_msg_fired": set(),
        }
    return st


def fired(session: Any) -> List[str]:
    return [(e.get("data") or {}).get("name") for e in session.sessions.get_branch()
            if e.get("type") == "custom" and e.get("customType") == "rule-fired"]


def _message_text(message: Dict[str, Any], assistant_event: Optional[Dict[str, Any]] = None) -> str:
    parts = []
    for b in message.get("content") or []:
        if b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif b.get("type") == "toolCall":
            args = b.get("arguments") or {}
            parts += [v for v in args.values() if isinstance(v, str)]
            parts.append(json.dumps({k: v for k, v in args.items() if not isinstance(v, str)}, ensure_ascii=False))
    if isinstance(assistant_event, dict):
        delta = assistant_event.get("delta")
        if isinstance(delta, str) and delta and (not parts or not parts[-1].endswith(delta)):
            parts.append(delta)
        tc = assistant_event.get("toolCall")
        if isinstance(tc, dict):
            args = tc.get("arguments") or {}
            parts += [v for v in args.values() if isinstance(v, str)]
            parts.append(json.dumps({k: v for k, v in args.items() if not isinstance(v, str)}, ensure_ascii=False))
        pjson = assistant_event.get("partialJson")
        if isinstance(pjson, str) and pjson:
            parts.append(pjson)
    return "\n".join(parts)


def check(session: Any, message: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Conditional rules that this assistant message has just broken (and that may still fire)."""
    text = _message_text(message)
    done = set(fired(session))
    hits = []
    for r in _state(session)["rules"]:
        if not r["patterns"] or (r["name"] in done and not r["repeat"]):
            continue
        m = next((m for m in (p.search(text) for p in r["patterns"]) if m), None)
        if m:
            hits.append(dict(r, matched=m.group(0)[:80]))
    return hits


def evaluate_judge_rule(
    session: Any,
    rule: Dict[str, Any],
    message_text: str,
    complete_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Tuple[bool, str]:
    """Evaluate a `question` rule with an LLM judge; returns `(triggered, reason)`."""
    question = str(rule.get("question") or "").strip()
    if not question:
        return False, ""
    model = None
    if rule.get("model"):
        try:
            from ..model_roles import resolve_role
            model = resolve_role(session, rule["model"])
        except Exception:
            model = None
    if model is None:
        try:
            from ..model_roles import resolve_role
            model = resolve_role(session, "@judge")
        except Exception:
            model = None
    if model is None:
        model = session.direct_model() if hasattr(session, "direct_model") else getattr(session, "model", None)
    if model is None:
        return False, "no model available for judge rule"

    if complete_fn is None:
        from ..ai.stream import complete as complete_fn
    api_key = session.auth.get_api_key(model["provider"]) if hasattr(session, "auth") else None
    sys_prompt = (
        "You evaluate whether an assistant output violated a project rule. "
        'Reply with JSON only: {"triggered": true|false, "reason": "short explanation"}.'
    )
    user_prompt = (
        f"RULE NAME: {rule.get('name')}\n"
        f"QUESTION (YES means violated/triggered): {question}\n"
        f"RULE GUIDANCE: {rule.get('body', '')[:600]}\n\n"
        f"ASSISTANT OUTPUT:\n{message_text[:4000]}"
    )
    reply = complete_fn(
        model,
        {"systemPrompt": sys_prompt, "tools": [], "messages": [{"role": "user", "content": user_prompt, "timestamp": 0}]},
        {"apiKey": api_key, "maxTokens": 200},
    )
    if not isinstance(reply, dict) or reply.get("stopReason") == "error":
        return False, str((reply or {}).get("errorMessage") or "judge error")
    raw = "".join(b.get("text", "") for b in reply.get("content") or [] if b.get("type") == "text").strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            trig = bool(data.get("triggered", data.get("violated", False)))
            return trig, str(data.get("reason") or "")[:160]
        except ValueError:
            pass
    low = raw.lower()
    if low.startswith(("yes", "true")):
        return True, raw[:160]
    return False, raw[:160]


def _on_stream_update(session: Any, ev: Dict[str, Any]) -> List[Dict[str, Any]]:
    """True mid-stream TTSR: inspect `message_update` deltas and abort + steer if `stream_abort` is active."""
    m = ev.get("message") or {}
    if m.get("role") != "assistant" or m.get("stopReason") in ("error", "aborted"):
        return []
    st = _state(session)
    if id(m) in st["aborted_msgs"]:
        return []
    profile_abort = _bool_flag(_rules_cfg(session).get("stream_abort") or _rules_cfg(session).get("streamAbort"))
    text = _message_text(m, ev.get("assistantMessageEvent"))
    if not text:
        return []
    done = set(fired(session))
    triggered: List[Dict[str, Any]] = []
    for r in st["rules"]:
        if not r["patterns"]:
            continue
        if not (r.get("stream_abort") or profile_abort):
            continue
        if r["name"] in done and not r["repeat"]:
            continue
        if (id(m), r["name"]) in st["stream_msg_fired"]:
            continue
        match = next((mx for mx in (p.search(text) for p in r["patterns"]) if mx), None)
        if not match:
            continue
        matched = match.group(0)[:80]
        st["stream_aborted"] = True
        st["aborted_msgs"].add(id(m))
        st["stream_msg_fired"].add((id(m), r["name"]))
        session._ttsr_aborted = True
        session.sessions.append_custom("rule-fired", {"name": r["name"], "matched": matched, "midStream": True})
        session.abort()
        session.emit("ttsr_triggered", {"rule": r["name"], "matched": matched, "streamAbort": True, "message": m})
        session.steer(
            f"[Rule `{r['name']}` applies to what you just wrote (matched: {matched!r}). "
            f"Correct it now, then continue with the task.]\n\n{r['body']}"
        )
        session._notify({"type": "notice", "level": "info", "message": f"Rule {r['name']} triggered mid-stream; aborting stream and correcting course."})
        triggered.append(dict(r, matched=matched))
        break
    return triggered


def _setup(session: Any) -> str:
    _unload(session)
    st = _state(session)
    for r in st["rules"]:
        for bad in r["bad"]:
            session.diagnostics.append(f"rule {r['name']}: invalid condition {bad}")

    def on_event(ev: Dict[str, Any]) -> None:
        et = ev.get("type")
        if et == "message_update":
            try:
                _on_stream_update(session, ev)
            except Exception:
                pass
            return
        m = ev.get("message") or {}
        if et != "message_end" or m.get("role") != "assistant" or m.get("stopReason") in ("error", "aborted"):
            return
        if id(m) in st["aborted_msgs"]:
            return
        try:
            done = set(fired(session))
            for r in check(session, m):
                if (id(m), r["name"]) in st["stream_msg_fired"]:
                    continue
                session.sessions.append_custom("rule-fired", {"name": r["name"], "matched": r["matched"]})
                session.steer(f"[Rule `{r['name']}` applies to what you just wrote (matched: {r['matched']!r}). "
                              f"Correct it now, then continue with the task.]\n\n{r['body']}")
                session._notify({"type": "notice", "level": "info", "message": f"Rule {r['name']} fired; the model is correcting course."})
                done.add(r["name"])
            msg_text = _message_text(m)
            for r in st["rules"]:
                if not r.get("question") or (r["name"] in done and not r["repeat"]):
                    continue
                trig, reason = evaluate_judge_rule(session, r, msg_text)
                if trig:
                    matched = reason or r["question"][:60]
                    session.sessions.append_custom("rule-fired", {"name": r["name"], "matched": matched, "judge": True})
                    session.steer(f"[Rule `{r['name']}` applies ({matched}). Correct it now, then continue with the task.]\n\n{r['body']}")
                    session._notify({"type": "notice", "level": "info", "message": f"Rule {r['name']} fired (judge); the model is correcting course."})
                    done.add(r["name"])
        except Exception:
            pass
    st["unsub"] = session.subscribe(on_event)
    always = [f"## Rule: {r['name']}\n{r['body']}" for r in st["rules"] if r["always"]]
    listed = [f"- {r['name']}: {r['description'] or '(no description)'} ({r['path']})" for r in st["rules"]
              if not r["always"] and not r["patterns"] and not r.get("question")]
    out = "\n\n".join(always)[:MAX_ALWAYS_CHARS]
    if listed:
        out += ("\n\n" if out else "") + "Project rules (read the file when the topic applies):\n" + "\n".join(listed)
    return out


def _unload(session: Any) -> None:
    st = getattr(session, "_rules", None)
    if st and st.get("unsub"):
        st["unsub"]()
    session._rules = None


def describe(session: Any) -> str:
    rules = _state(session)["rules"]
    if not rules:
        return f"No rules. Add markdown files to {Path(session.agent_dir) / 'rules'} or the project's .omni/rules."
    done = fired(session)
    rows = []
    for r in rules:
        kind = (
            "always in the prompt"
            if r["always"]
            else f"fires on /{r['patterns'][0].pattern}/"
            if r["patterns"]
            else f"judge: {r['question'][:40]}"
            if r.get("question")
            else "listed, read on demand"
        )
        rows.append(f"{r['name']} — {kind}" + (f" · fired {done.count(r['name'])}×" if r["name"] in done else "") +
                    (f" · INVALID condition {r['bad'][0]}" if r["bad"] else "") + f"\n   {r['description'] or r['path']}")
    return "\n".join(rows)


CAPABILITIES = [Capability("rules", "Rules", "Project rules: always-on, listed, or fired as a correction when the model's "
                           "output matches a pattern.", "Oh My Pi rules and time-travelling stream rules", prompt=_setup,
                           commands=lambda s: {"rules": ("List rules and which have fired", lambda _a: describe(s))},
                           unload=_unload)]
