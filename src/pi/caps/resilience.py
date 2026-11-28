"""`context-trim` and `consensus`.

`context-trim` (OpenClaw's session pruning): long tool results are the bulk of a long conversation, and the model
rarely needs an old one in full. Before each request, results older than the most recent turns are shortened to
their beginning and end with a note saying how much was left out. Only what is sent to the model changes; the
session file keeps everything, so `/tree`, export and resume are unaffected.

    "context_trim": {"keep_turns": 8, "max_chars": 1500, "step": 4}      # profile options; all optional

`keep_turns` assistant turns stay untouched. The boundary moves in steps of `step` turns, not every turn, so the
provider's prompt cache keeps working between steps. Results at most `max_chars` long are never touched, and
neither are images. The agent can run a tool again if it needs a trimmed result in full.

`consensus` (Hermes' mixture of agents): the `consensus` tool sends one question to several models at the same
time and returns their answers side by side, so the working model can compare them and decide. Use it for hard
calls: a tricky bug diagnosis, a design choice, checking a risky conclusion. Models come from the profile:

    "consensus": {"models": ["anthropic/claude-opus-5-5", "openai/gpt-5.1"], "max_tokens": 1200}

Only models you are signed in to are asked. Each call costs one request per model; the models see the question
only, not the conversation, so the question must stand on its own.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ..tools.base import ToolDef, ToolError, check_abort, text_result
from . import Capability


def _opts(session: Any, key: str) -> Dict[str, Any]:
    o = session.profile.get(key)
    return o if isinstance(o, dict) else {}


def trim(messages: List[Dict[str, Any]], keep_turns: int = 8, max_chars: int = 1500, step: int = 4) -> List[Dict[str, Any]]:
    """A copy of `messages` with old, long tool results shortened. Returns the same list when nothing changes."""
    turns = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    step = max(1, step)
    old_turns = ((len(turns) - keep_turns) // step) * step      # moves in steps, to keep the cached prefix stable
    if old_turns <= 0:
        return messages
    boundary = turns[old_turns]                                # messages before this index are "old"
    head, tail = max_chars * 2 // 3, max_chars // 3
    out, changed = list(messages), False
    for i in range(boundary):
        m = messages[i]
        if m.get("role") != "toolResult" or not isinstance(m.get("content"), list):
            continue
        blocks, touched = [], False
        for b in m["content"]:
            text = b.get("text") if isinstance(b, dict) and b.get("type") == "text" else None
            if text is not None and len(text) > max_chars:
                cut = len(text) - head - tail
                blocks.append(dict(b, text=f"{text[:head]}\n[... {cut:,} characters of this older result were trimmed to save context; "
                                           f"run the tool again if you need them ...]\n{text[-tail:]}"))
                touched = True
            else:
                blocks.append(b)
        if touched:
            out[i] = dict(m, content=blocks)
            changed = True
    return out if changed else messages


def _trim_context(session: Any, messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    o = _opts(session, "context_trim")
    out = trim(messages, int(o.get("keep_turns") or 8), max(200, int(o.get("max_chars") or 1500)), int(o.get("step") or 4))
    return None if out is messages else out


# ------------------------------------------------------------------------------------------- consensus
MAX_MODELS = 5


def _models(session: Any, names: List[str]) -> List[Dict[str, Any]]:
    found, seen = [], set()
    for name in names:
        m = session.registry.resolve(str(name))
        if m is None:
            continue
        key = f"{m['provider']}/{m['id']}"
        if key not in seen and session.auth.get_api_key(m["provider"]):
            seen.add(key)
            found.append(m)
    return found[:MAX_MODELS]


def _consensus_tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        from ..ai.stream import complete
        check_abort(signal)
        question = str(p.get("question") or "").strip()
        if not question:
            raise ToolError("question is required, and must stand on its own: the other models do not see this conversation")
        o = _opts(session, "consensus")
        names = [str(n) for n in (p.get("models") or o.get("models") or [])]
        if not names:
            raise ToolError("No models to ask. Set them in the profile: \"consensus\": {\"models\": [\"provider/model-id\", ...]}, "
                            "or pass `models`.")
        models = _models(session, names)
        if not models:
            raise ToolError(f"None of these models can be used (unknown, or not signed in): {', '.join(names)}")
        max_tokens = max(100, min(int(o.get("max_tokens") or 1200), 4000))
        system = ("You are one of several experts asked the same question independently. Give your own best answer with your "
                  "reasoning, state how confident you are, and say what would change your mind. Be concise.")
        answers: List[Optional[Dict[str, Any]]] = [None] * len(models)

        def ask(i: int, m: Dict[str, Any]) -> None:
            started = time.time()
            try:
                msg = complete(m, {"systemPrompt": system, "tools": [],
                                   "messages": [{"role": "user", "content": question, "timestamp": int(started * 1000)}]},
                               {"apiKey": session.auth.get_api_key(m["provider"]), "maxTokens": max_tokens, "signal": signal})
                text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text").strip()
                error = msg.get("errorMessage") if msg.get("stopReason") == "error" else None
                cost = ((msg.get("usage") or {}).get("cost") or {}).get("total") or 0
            except Exception as e:
                text, error, cost = "", f"{type(e).__name__}: {e}", 0
            answers[i] = {"text": text, "error": error, "seconds": time.time() - started, "cost": cost}

        threads = [threading.Thread(target=ask, args=(i, m), daemon=True) for i, m in enumerate(models)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(180)
        parts, ok = [], 0
        for m, a in zip(models, answers):
            label = f"{m['provider']}/{m['id']}"
            if a is None:
                parts.append(f"## {label}\n(no answer within 3 minutes)")
            elif a["error"] or not a["text"]:
                parts.append(f"## {label}\n(failed: {a['error'] or 'empty answer'})")
            else:
                ok += 1
                parts.append(f"## {label}  ({a['seconds']:.0f}s)\n{a['text']}")
        if not ok:
            raise ToolError("No model answered.\n" + "\n".join(parts))
        skipped = len(names) - len(models)
        note = f"\n\n({skipped} listed model(s) were skipped: unknown, duplicate or not signed in.)" if skipped > 0 else ""
        return text_result("\n\n".join(parts) + note + "\n\nCompare these answers: where they agree, where they differ and why, then decide.",
                           {"asked": len(models), "answered": ok, "cost": sum((a or {}).get("cost") or 0 for a in answers)})

    return {"consensus": ToolDef(
        name="consensus", label="Consensus",
        description="Ask several other models the same question at once and get their answers side by side. For hard calls "
                    "only (a difficult diagnosis, a design decision, checking a risky conclusion): it costs one request per "
                    "model. The question must be self-contained; include the relevant code or facts in it.",
        parameters={"type": "object", "properties": {
            "question": {"type": "string"},
            "models": {"type": "array", "items": {"type": "string"}, "description": "provider/model-id; default: the profile's list"}},
            "required": ["question"]},
        execute=execute, prompt_snippet="Get a second opinion from several models")}


# ------------------------------------------------------------------------------------------- turn-level /moa
_MOA_SECRET_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{12,}|"
    r"ghp_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{16,}|"
    r"(?i:bearer\s+)[A-Za-z0-9._-]{12,}"
    r")"
)
_MOA_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_MOA_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\w)")


def _moa_state(session: Any) -> Dict[str, Any]:
    state = getattr(session, "_moa_state", None)
    if isinstance(state, dict):
        return state
    prof_moa = _opts(session, "moa")
    prof_con = _opts(session, "consensus")
    state = {
        "enabled": bool(prof_moa.get("enabled", False)),
        "models": list(prof_moa.get("models") or prof_con.get("models") or []),
        "aggregator_model": prof_moa.get("aggregator_model") or prof_moa.get("aggregator") or prof_con.get("aggregator_model"),
        "redact_mode": str(prof_moa.get("redact_mode") or "off"),
        "max_tokens": int(prof_moa.get("max_tokens") or prof_con.get("max_tokens") or 1200),
        "last_turn_key": None,
    }
    try:
        setattr(session, "_moa_state", state)
    except Exception:
        pass
    return state


def _redact_string(text: str, known: List[Tuple[str, str]], mode: str) -> Tuple[str, int]:
    if mode == "off" or not text:
        return text, 0
    total = 0
    out = text
    if known:
        try:
            from .output import redact
            out, cnt = redact(out, known)
            total += cnt
        except Exception:
            for name, val in known:
                if val and val in out:
                    out = out.replace(val, f"<redacted:{name}>")
                    total += 1
    def _sub_secret(_m: re.Match) -> str:
        nonlocal total
        total += 1
        return "<redacted:secret>"
    out = _MOA_SECRET_RE.sub(_sub_secret, out)
    if mode == "full":
        def _sub_email(_m: re.Match) -> str:
            nonlocal total
            total += 1
            return "<redacted:email>"
        def _sub_phone(_m: re.Match) -> str:
            nonlocal total
            total += 1
            return "<redacted:phone>"
        out = _MOA_EMAIL_RE.sub(_sub_email, out)
        out = _MOA_PHONE_RE.sub(_sub_phone, out)
    return out, total


def redact_moa_messages(
    session: Any,
    messages: Sequence[Dict[str, Any]],
    mode: str = "off",
) -> Tuple[List[Dict[str, Any]], int]:
    """Return a clean copy of `messages` with secrets/PII redacted according to `mode`."""
    m_mode = (mode or "off").strip().lower()
    if m_mode not in ("off", "display", "full"):
        raise ValueError(f"Unsupported redact_mode '{mode}'; expected 'off', 'display', or 'full'.")
    if m_mode == "off":
        return [dict(m) for m in messages], 0

    known: List[Tuple[str, str]] = []
    try:
        from .output import known_secrets
        known = known_secrets(session)
    except Exception:
        known = []

    out: List[Dict[str, Any]] = []
    redactions = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        copy = dict(msg)
        role = copy.get("role")
        content = copy.get("content")
        if isinstance(content, str):
            if m_mode == "full" and role == "toolResult":
                text_red, cnt = _redact_string(content, known, m_mode)
                redactions += cnt
                copy["content"] = f"[redacted tool output: {len(text_red)} chars]"
            else:
                copy["content"], cnt = _redact_string(content, known, m_mode)
                redactions += cnt
        elif isinstance(content, list):
            new_blocks = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if m_mode == "full" and btype == "thinking":
                    redactions += 1
                    continue
                bcopy = dict(blk)
                if btype == "text" and isinstance(bcopy.get("text"), str):
                    if m_mode == "full" and role == "toolResult":
                        _, cnt = _redact_string(bcopy["text"], known, m_mode)
                        redactions += cnt
                        bcopy["text"] = f"[redacted tool result ({copy.get('toolName') or 'tool'})]"
                    else:
                        bcopy["text"], cnt = _redact_string(bcopy["text"], known, m_mode)
                        redactions += cnt
                elif btype == "toolCall" and m_mode == "full" and isinstance(bcopy.get("arguments"), dict):
                    clean_args = {}
                    for ak, av in bcopy["arguments"].items():
                        if isinstance(av, str):
                            clean_args[ak], cnt = _redact_string(av, known, m_mode)
                            redactions += cnt
                        else:
                            clean_args[ak] = av
                    bcopy["arguments"] = clean_args
                new_blocks.append(bcopy)
            copy["content"] = new_blocks
        out.append(copy)
    return out, redactions


def _resolve_moa_models(session: Any, specs: Sequence[Union[str, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen = set()
    for spec in specs:
        if isinstance(spec, dict) and spec.get("provider") and spec.get("id"):
            m = dict(spec)
        else:
            m = session.registry.resolve(str(spec))
        if m is None:
            continue
        key = f"{m['provider']}/{m['id']}"
        if key not in seen and session.auth.get_api_key(m["provider"]):
            seen.add(key)
            found.append(m)
    return found[:MAX_MODELS]


def _resolve_aggregator_model(
    session: Any,
    aggregator_model: Optional[Union[str, Dict[str, Any]]],
    fallback_models: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    if isinstance(aggregator_model, dict) and aggregator_model.get("provider") and aggregator_model.get("id"):
        if session.auth.get_api_key(aggregator_model["provider"]):
            return dict(aggregator_model)
    elif isinstance(aggregator_model, str) and aggregator_model.strip():
        resolved = session.registry.resolve(aggregator_model.strip())
        if resolved is not None and session.auth.get_api_key(resolved["provider"]):
            return resolved
    sess_model = getattr(session, "model", None)
    if isinstance(sess_model, dict) and sess_model.get("provider") and session.auth.get_api_key(sess_model["provider"]):
        return sess_model
    return dict(fallback_models[0])


def _normalize_moa_messages(session: Any, prompt_or_messages: Union[str, Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if isinstance(prompt_or_messages, (list, tuple)):
        return [dict(m) for m in prompt_or_messages if isinstance(m, dict)]
    prompt = str(prompt_or_messages or "").strip()
    history = [dict(m) for m in (getattr(session, "messages", None) or []) if isinstance(m, dict)]
    if prompt:
        append_new = True
        if history and history[-1].get("role") == "user":
            last_c = history[-1].get("content")
            last_txt = last_c if isinstance(last_c, str) else "".join(
                b.get("text", "") for b in (last_c or []) if isinstance(b, dict) and b.get("type") == "text"
            )
            if last_txt.strip() == prompt:
                append_new = False
        if append_new:
            history.append({"role": "user", "content": prompt, "timestamp": int(time.time() * 1000)})
    return history


def run_moa_turn(
    session: Any,
    prompt_or_messages: Union[str, Sequence[Dict[str, Any]]],
    models: Optional[Sequence[Union[str, Dict[str, Any]]]] = None,
    aggregator_model: Optional[Union[str, Dict[str, Any]]] = None,
    redact_mode: str = "off",
    max_tokens: Optional[int] = None,
    signal: Any = None,
) -> Dict[str, Any]:
    """Execute a Hermes turn-level Mixture-of-Agents pass over full redacted conversation history."""
    from ..ai.stream import complete
    check_abort(signal)

    state = _moa_state(session)
    o_moa = _opts(session, "moa")
    o_con = _opts(session, "consensus")
    model_specs = list(models or state.get("models") or o_moa.get("models") or o_con.get("models") or [])
    if not model_specs:
        raise ToolError("No models configured for /moa. Pass `models` or set profile['moa']['models'].")

    resolved_models = _resolve_moa_models(session, model_specs)
    if not resolved_models:
        raise ToolError(f"None of these MoA models can be used: {', '.join(str(x) for x in model_specs)}")

    raw_messages = _normalize_moa_messages(session, prompt_or_messages)
    if not raw_messages:
        raise ToolError("Conversation history / prompt is empty.")

    redacted_messages, redacted_count = redact_moa_messages(session, raw_messages, mode=redact_mode)
    tok_limit = max(100, min(int(max_tokens or state.get("max_tokens") or 1200), 4000))
    proposer_sys = (
        "You are one of several reference experts in a Mixture-of-Agents pass. "
        "Review the full conversation context and provide your best, well-reasoned response to the latest user turn."
    )

    proposals: List[Optional[Dict[str, Any]]] = [None] * len(resolved_models)

    def _ask_ref(idx: int, m: Dict[str, Any]) -> None:
        started = time.time()
        label = f"{m['provider']}/{m['id']}"
        try:
            msg = complete(
                m,
                {"systemPrompt": proposer_sys, "tools": [], "messages": redacted_messages},
                {"apiKey": session.auth.get_api_key(m["provider"]), "maxTokens": tok_limit, "signal": signal},
            )
            text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text").strip()
            error = msg.get("errorMessage") if msg.get("stopReason") == "error" else None
            cost = ((msg.get("usage") or {}).get("cost") or {}).get("total") or 0
        except Exception as exc:
            text, error, cost = "", f"{type(exc).__name__}: {exc}", 0
        proposals[idx] = {
            "model": label,
            "text": text,
            "error": error,
            "seconds": round(time.time() - started, 3),
            "cost": cost,
        }

    threads = [threading.Thread(target=_ask_ref, args=(i, m), daemon=True) for i, m in enumerate(resolved_models)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(180)

    valid_proposals = [p for p in proposals if p and not p["error"] and p["text"]]
    if not valid_proposals:
        err_summary = "\n".join(
            f"- {(p or {}).get('model', '?')}: {(p or {}).get('error') or 'no response'}" for p in proposals
        )
        raise ToolError("All MoA reference models failed:\n" + err_summary)

    agg_spec = aggregator_model or state.get("aggregator_model")
    agg = _resolve_aggregator_model(session, agg_spec, resolved_models)
    agg_label = f"{agg['provider']}/{agg['id']}"

    draft_sections = "\n\n".join(f"### Reference: {p['model']}\n{p['text']}" for p in valid_proposals)
    latest_user = ""
    for msg in reversed(redacted_messages):
        if msg.get("role") == "user":
            c = msg.get("content")
            latest_user = c if isinstance(c, str) else "".join(
                b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text"
            )
            break

    agg_sys = (
        "You are the Mixture-of-Agents aggregator. Synthesize the reference model drafts into one authoritative, "
        "accurate, non-redundant final response that addresses the user's request and resolves disagreements cleanly."
    )
    agg_prompt = (
        f"LATEST USER REQUEST:\n{latest_user[:4000]}\n\n"
        f"REFERENCE MODEL RESPONSES ({len(valid_proposals)}):\n{draft_sections}"
    )
    agg_msg = complete(
        agg,
        {
            "systemPrompt": agg_sys,
            "tools": [],
            "messages": [{"role": "user", "content": agg_prompt, "timestamp": int(time.time() * 1000)}],
        },
        {"apiKey": session.auth.get_api_key(agg["provider"]), "maxTokens": tok_limit, "signal": signal},
    )
    synthesized = "".join(b.get("text", "") for b in agg_msg.get("content") or [] if b.get("type") == "text").strip()
    if agg_msg.get("stopReason") == "error" or not synthesized:
        synthesized = valid_proposals[0]["text"]
    agg_cost = ((agg_msg.get("usage") or {}).get("cost") or {}).get("total") or 0
    total_cost = agg_cost + sum((p or {}).get("cost") or 0 for p in proposals)

    return {
        "response": synthesized,
        "aggregator_model": agg_label,
        "proposals": [p for p in proposals if p is not None],
        "redact_mode": redact_mode,
        "redacted_count": redacted_count,
        "messages_sent": redacted_messages,
        "cost": total_cost,
    }


def _moa_context(session: Any, messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """Turn-level context hook when `/moa on` is active."""
    state = _moa_state(session)
    if not state.get("enabled") or not messages:
        return None
    last = messages[-1]
    if last.get("role") != "user":
        return None
    turn_key = (len(messages), str(last.get("timestamp") or ""))
    if state.get("last_turn_key") == turn_key:
        return None
    models = list(state.get("models") or [])
    if not models:
        return None
    try:
        res = run_moa_turn(
            session,
            messages,
            models=models,
            aggregator_model=state.get("aggregator_model"),
            redact_mode=str(state.get("redact_mode") or "off"),
            max_tokens=state.get("max_tokens"),
        )
    except Exception:
        return None
    state["last_turn_key"] = turn_key
    synthesis = str(res.get("response") or "").strip()
    if not synthesis:
        return None
    out = list(messages)
    note = (
        f"\n\n[MoA Reference Synthesis ({len(res.get('proposals') or [])} models, "
        f"aggregator={res.get('aggregator_model')})]:\n{synthesis}"
    )
    c = last.get("content")
    if isinstance(c, str):
        out[-1] = dict(last, content=c + note)
    elif isinstance(c, list):
        out[-1] = dict(last, content=list(c) + [{"type": "text", "text": note}])
    return out


def _moa_commands(session: Any) -> Dict[str, Any]:
    def _cmd(args: str) -> str:
        state = _moa_state(session)
        parts = args.strip().split(None, 1)
        sub = parts[0].lower() if parts else "status"
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("", "status"):
            return (
                f"MoA enabled: {bool(state.get('enabled'))} | "
                f"models={state.get('models') or []} | "
                f"aggregator={state.get('aggregator_model') or '(session model)'} | "
                f"redact_mode={state.get('redact_mode') or 'off'}"
            )
        if sub == "on":
            if rest:
                state["models"] = [x.strip() for x in rest.replace(",", " ").split() if x.strip()]
            state["enabled"] = True
            return f"MoA turn mode ON (models={state['models']}, redact_mode={state.get('redact_mode', 'off')})."
        if sub == "off":
            state["enabled"] = False
            return "MoA turn mode OFF."
        if sub == "redact":
            mode = rest.lower()
            if mode not in ("off", "display", "full"):
                return "Usage: /moa redact <off|display|full>"
            state["redact_mode"] = mode
            return f"MoA redact_mode set to '{mode}'."
        if sub == "models":
            items = [x.strip() for x in rest.replace(",", " ").split() if x.strip()]
            if not items:
                return "Usage: /moa models <provider/model1> [provider/model2 ...]"
            state["models"] = items
            return f"MoA models set to: {', '.join(items)}"
        if sub == "run":
            prompt = rest
            if not prompt:
                return "Usage: /moa run <prompt>"
            res = run_moa_turn(
                session,
                prompt,
                models=state.get("models") or None,
                aggregator_model=state.get("aggregator_model"),
                redact_mode=str(state.get("redact_mode") or "off"),
                max_tokens=state.get("max_tokens"),
            )
            used = [p["model"] for p in res["proposals"] if not p.get("error")]
            return (
                f"{res['response']}\n\n"
                f"[MoA: aggregator={res['aggregator_model']}, reference_models={', '.join(used)}, "
                f"redact={res['redact_mode']} ({res['redacted_count']} redacted)]"
            )
        return "Usage: /moa [on [models] | off | status | redact <off|display|full> | models <m1 m2> | run <prompt>]"

    return {"moa": ("Hermes turn-level Mixture-of-Agents (/moa [on|off|status|redact|models|run <prompt>])", _cmd)}


CAPABILITIES = [
    Capability("context-trim", "Context trimming", "Shorten old, long tool results in what is sent to the model; the session "
               "file keeps everything.", "OpenClaw session pruning", context=_trim_context),
    Capability("consensus", "Consensus", "Ask several models the same question in parallel and compare their answers.",
               "Hermes mixture of agents", tools=_consensus_tools, context=_moa_context, commands=_moa_commands),
]
