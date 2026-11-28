"""`advisor` and `watch-pr`: a second opinion, and eyes on a pull request.

`advisor` (OpenClaw's advisor): every few turns a separate, short model call reads the recent conversation as a
reviewer and looks for trouble the working agent tends to miss: drifting from what was asked, repeating a failing
approach, claiming success without checking, growing scope. If it finds something, the advice is shown to you and
handed to the agent with your next message; if all is well it says nothing. `/advise` runs a review now.

    "advisor": {"every": 6, "model": "provider/model-id"}     # profile options; both optional

It costs one model call per review (up to about 10,000 characters of transcript in, at most 400 tokens out).

`watch-pr` (Letta's watch-PR): `watch_pr(pr)` follows a pull request in the background through the GitHub CLI and
wakes the agent when something changes: checks failing or all passing, a review decision, new comments, merge or
close. The agent then continues in this conversation with the change described. It polls once a minute while the
session is open and stops when the PR is merged or closed. Needs `gh` (or `OMNI_GH`).
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

ADVISOR = """You are a senior reviewer looking over an AI agent's shoulder. Read the recent conversation between the USER and the agent (ASSISTANT) and decide whether the agent needs a course correction.

Look for: drifting from what the user asked; repeating an approach that already failed; claiming something works without having checked it; doing more than was asked; missing an obvious simpler path; ignoring an instruction or an error.

If the work is on track, reply with exactly: OK
Otherwise reply with at most three short, concrete sentences addressed to the agent, saying what to do differently. No praise, no summary."""
MAX_TRANSCRIPT = 10_000


def _options(session: Any) -> Dict[str, Any]:
    o = session.profile.get("advisor")
    return o if isinstance(o, dict) else {}


def _fork_messages(session: Any) -> Tuple[str, List[Dict[str, Any]], int]:
    """Build cache-preserving forked LLM context (systemPrompt + prior messages + advisor check)."""
    from ..session import convert_to_llm
    ctx = session.sessions.build_context()
    llm_msgs = convert_to_llm(ctx.get("messages") or [])
    chars = sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in llm_msgs)
    sys_prompt = getattr(session, "last_system_prompt", "") or ""
    if sys_prompt:
        msgs = list(llm_msgs) + [{"role": "user", "content": ADVISOR, "timestamp": int(time.time() * 1000)}]
        return sys_prompt, msgs, chars
    msgs = list(llm_msgs) + [{"role": "user", "content": "Review the conversation above.", "timestamp": int(time.time() * 1000)}]
    return ADVISOR, msgs, chars


def _tool_activity_summary(session: Any, limit: int = 4000) -> str:
    rows: List[str] = []
    for e in session.sessions.get_branch()[-12:]:
        if e.get("type") != "message":
            continue
        m = e["message"]
        role = m.get("role")
        if role == "assistant":
            for b in m.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "toolCall":
                    rows.append(f"TOOL CALL {b.get('name')}({json.dumps(b.get('arguments') or {}, ensure_ascii=False)[:200]})")
        elif role == "toolResult":
            txt = "".join(b.get("text", "") for b in m.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
            if txt.strip():
                rows.append(f"TOOL RESULT ({m.get('toolName')}): {txt.strip()[:400]}")
    out = "\n".join(rows)
    return out[-limit:]


def advise(session: Any, *, extra_context: str = "", min_chars: int = 200) -> str:
    """One review. Returns the advice, or '' when the work is on track or no review was possible."""
    from ..ai.stream import complete
    from .reflect import transcript
    opt = _options(session)
    model = session.model
    want = opt.get("model")
    if want and "/" in str(want):
        provider, _, mid = str(want).partition("/")
        try:
            model = session.registry.find(provider, mid) or model
        except Exception:
            pass
    if model is None:
        return ""
    if opt.get("use_fork_context") and hasattr(session, "sessions"):
        sys_prompt, messages, chars = _fork_messages(session)
        if extra_context and messages:
            messages[-1] = {**messages[-1], "content": f"{extra_context}\n\n{messages[-1]['content']}"}
            chars += len(extra_context)
        if chars < min_chars:
            return ""
        req = {"systemPrompt": sys_prompt, "tools": [], "messages": messages}
    else:
        convo = transcript(session, MAX_TRANSCRIPT)
        if extra_context:
            activity = _tool_activity_summary(session)
            parts = [p for p in (convo, activity, extra_context) if p]
            convo = "\n\n".join(parts)[-MAX_TRANSCRIPT:]
        if len(convo) < min_chars:
            return ""
        req = {"systemPrompt": ADVISOR, "tools": [],
               "messages": [{"role": "user", "content": convo, "timestamp": int(time.time() * 1000)}]}
    msg = complete(model, req, {"apiKey": session.auth.get_api_key(model["provider"]), "maxTokens": 400})
    if msg.get("stopReason") == "error":
        return ""
    text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text").strip()
    if not text or text.upper().rstrip(".!") == "OK":
        return ""
    session.sessions.append_custom("advisor", {"advice": text[:1000]})
    return text[:1000]


def _deliver_advice(session: Any, text: str, steer_active: bool) -> None:
    if not text:
        return
    if steer_active and getattr(session, "is_streaming", False) and hasattr(session, "steer"):
        session.steer(f"[Advisor review of your recent work - take it into account] {text}")
        session._notify({"type": "notice", "level": "info", "message": f"Advisor (steered): {text}"})
    else:
        session._advice = text
        session._notify({"type": "notice", "level": "info", "message": f"Advisor: {text}"})


def _advisor_setup(session: Any) -> str:
    _advisor_unload(session)
    opt = _options(session)
    every = max(2, int(opt.get("every") or 6))
    every_tool_calls = max(0, int(opt.get("every_tool_calls") or 0))
    every_minutes = max(0.0, float(opt.get("every_minutes") or 0.0))
    steer_active = bool(opt.get("steer_active", False))
    state: Dict[str, Any] = {"turns": 0, "tool_calls": 0, "last_review_at": time.monotonic()}
    session._advisor_state = state
    session._advice = None

    def on_event(ev: Dict[str, Any]) -> None:
        etype = ev.get("type")
        now_mono = time.monotonic()
        if etype == "tool_execution_end":
            state["tool_calls"] += 1
            by_tools = every_tool_calls > 0 and (state["tool_calls"] % every_tool_calls == 0)
            by_time = every_minutes > 0.0 and (now_mono - state["last_review_at"] >= every_minutes * 60.0)
            if not (by_tools or by_time):
                return
            state["last_review_at"] = now_mono
            res = ev.get("result") or {}
            out_txt = "".join(b.get("text", "") for b in res.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
            extra = f"LATEST TOOL ({ev.get('toolName')}): args={json.dumps(ev.get('args') or {}, ensure_ascii=False)[:200]} -> {out_txt[:400]}"
            try:
                text = advise(session, extra_context=extra, min_chars=20)
            except Exception:
                return
            _deliver_advice(session, text, steer_active)
            return

        if etype == "turn_end" and every_minutes > 0.0:
            if now_mono - state["last_review_at"] >= every_minutes * 60.0:
                state["last_review_at"] = now_mono
                try:
                    text = advise(session, min_chars=20)
                except Exception:
                    return
                _deliver_advice(session, text, steer_active)
            return

        if etype != "agent_end":
            return
        state["turns"] += 1
        by_turns = (state["turns"] % every == 0)
        by_time = every_minutes > 0.0 and (now_mono - state["last_review_at"] >= every_minutes * 60.0)
        if not (by_turns or by_time):
            return
        state["last_review_at"] = now_mono
        try:
            text = advise(session)
        except Exception:
            return
        _deliver_advice(session, text, steer_active=False)

    session._advisor_unsub = session.subscribe(on_event)
    return ""


def _advisor_unload(session: Any) -> None:
    unsub = getattr(session, "_advisor_unsub", None)
    if unsub:
        unsub()
    session._advisor_unsub = None


def _advisor_on_prompt(session: Any, text: str) -> Optional[str]:
    advice = getattr(session, "_advice", None)
    if not advice or text.lstrip().startswith("/"):
        return None
    session._advice = None
    return f"[Advisor review of your recent work - take it into account] {advice}"


def _advise_now(session: Any) -> str:
    text = advise(session)
    if not text:
        return "Advisor: nothing to correct (or not enough conversation yet)."
    session._advice = text
    return f"Advisor: {text}\n(The agent gets this with your next message.)"


# ------------------------------------------------------------------------------------------- watch-pr
FIELDS = "number,title,state,mergeable,reviewDecision,statusCheckRollup,comments,url"
POLL_SECONDS = 60
_FAILED = ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")


def summarize(pr: Dict[str, Any]) -> Dict[str, Any]:
    checks = pr.get("statusCheckRollup") or []
    failed = sorted({str(c.get("name") or c.get("context") or "check") for c in checks
                     if str(c.get("conclusion") or c.get("state") or "").upper() in _FAILED})
    pending = sum(1 for c in checks if str(c.get("status") or c.get("state") or "").upper() in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "EXPECTED")
                  and not c.get("conclusion"))
    return {"state": str(pr.get("state") or "").upper(), "review": str(pr.get("reviewDecision") or ""),
            "mergeable": str(pr.get("mergeable") or ""), "failed": failed,
            "checks": "failing" if failed else "pending" if pending else "passing" if checks else "none",
            "comments": len(pr.get("comments") or [])}


def describe(old: Optional[Dict[str, Any]], new: Dict[str, Any], pr: Dict[str, Any]) -> List[str]:
    if old is None:
        return []
    out = []
    if new["state"] != old["state"]:
        out.append(f"it is now {new['state'].lower()}")
    if new["checks"] != old["checks"] or new["failed"] != old["failed"]:
        out.append("checks are failing: " + ", ".join(new["failed"][:6]) if new["failed"] else f"checks are {new['checks']}")
    if new["review"] != old["review"] and new["review"]:
        out.append(f"review decision: {new['review'].lower().replace('_', ' ')}")
    if new["mergeable"] != old["mergeable"] and new["mergeable"] == "CONFLICTING":
        out.append("it has merge conflicts")
    if new["comments"] > old["comments"]:
        latest = (pr.get("comments") or [])[-1]
        who = (latest.get("author") or {}).get("login") or "someone"
        out.append(f"{new['comments'] - old['comments']} new comment(s), latest from {who}: {str(latest.get('body') or '').strip()[:300]}")
    return out


def fetch_pr(session: Any, number: str) -> Dict[str, Any]:
    from .github import INSTALL, gh
    exe = gh()
    if exe is None:
        raise ToolError(INSTALL)
    try:
        r = subprocess.run(exe + ["pr", "view"] + ([number] if number else []) + ["--json", FIELDS], cwd=session.cwd,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ToolError(f"gh failed: {e}") from None
    if r.returncode != 0:
        raise ToolError((r.stderr or r.stdout or "gh pr view failed").strip()[:400])
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise ToolError("gh returned something that is not JSON") from None


def check_once(session: Any, watch: Dict[str, Any]) -> Optional[str]:
    """Poll one watched PR. Returns the message sent to the agent when something changed."""
    pr = fetch_pr(session, watch["number"])
    new = summarize(pr)
    changes = describe(watch.get("last"), new, pr)
    watch["last"] = new
    if new["state"] in ("MERGED", "CLOSED"):
        watch["done"] = True
    if not changes:
        return None
    text = f"[Pull request #{pr.get('number', watch['number'])} \"{str(pr.get('title') or '')[:80]}\" changed] " + "; ".join(changes) + "."
    if watch.get("note"):
        text += f" You asked to: {watch['note']}"
    try:
        if getattr(session, "is_streaming", False):
            session.follow_up(text)
        else:
            session.prompt(text, source="watch-pr")
    except Exception as e:
        session.diagnostics.append(f"watch-pr: {type(e).__name__}: {e}")
    return text


def _watch_tools(session: Any) -> Dict[str, ToolDef]:
    watches: Dict[str, Dict[str, Any]] = {}
    stop = threading.Event()
    state = session._pr_watch = {"watches": watches, "stop": stop, "thread": None}

    def loop() -> None:
        while not stop.wait(POLL_SECONDS):
            for w in [w for w in list(watches.values()) if not w.get("done")]:
                try:
                    check_once(session, w)
                except ToolError as e:
                    w["error"] = str(e)
            if all(w.get("done") for w in watches.values()):
                break
        state["thread"] = None

    def execute(_id, p, signal=None, on_update=None, ctx=None):
        action = str(p.get("action") or "start").lower()
        number = str(p.get("pr") or "").lstrip("#").strip()
        if action == "list":
            rows = [f"#{w['shown']}  {'finished' if w.get('done') else 'watching'}  checks {w['last']['checks']}, {w['last']['state'].lower()}"
                    + (f"  (last error: {w['error']})" if w.get("error") else "") for w in watches.values()]
            return text_result("\n".join(rows) or "Not watching any pull request.", {"count": len(rows)})
        if action == "stop":
            hit = [k for k in watches if not number or k == number]
            for k in hit:
                del watches[k]
            return text_result(f"Stopped watching {len(hit)} pull request(s).", {"stopped": len(hit)})
        if action != "start":
            raise ToolError("action must be start, list or stop")
        pr = fetch_pr(session, number)
        key = str(pr.get("number") or number)
        watch = {"number": key, "shown": key, "note": str(p.get("note") or "").strip()[:300], "last": summarize(pr)}
        watch["done"] = watch["last"]["state"] in ("MERGED", "CLOSED")
        if watch["done"]:
            return text_result(f"#{key} is already {watch['last']['state'].lower()}; nothing to watch.", {"watching": False})
        watches[key] = watch
        interactive = getattr(session.ui, "has_ui", False) or getattr(session, "allow_wake", False)
        if interactive and state["thread"] is None:
            t = threading.Thread(target=loop, daemon=True, name="omni-watch-pr")
            state["thread"] = t
            t.start()
        last = watch["last"]
        return text_result(f"Watching #{key} \"{str(pr.get('title') or '')[:80]}\": checks {last['checks']}"
                           + (f" ({', '.join(last['failed'][:4])})" if last["failed"] else "")
                           + (f", review {last['review'].lower()}" if last["review"] else "") + "."
                           + ("" if interactive else " This session is not interactive, so nothing will poll it; use a cronjob instead."),
                           {"watching": interactive, "checks": last["checks"]})

    return {"watch_pr": ToolDef(
        name="watch_pr", label="Watch PR",
        description="Follow a GitHub pull request in the background and be woken in this conversation when its checks fail "
                    "or pass, a review arrives, someone comments, or it is merged or closed. watch_pr(pr?: number, default "
                    "the current branch's PR; note?: what to do when it changes). Also action=list, action=stop. Use it "
                    "after opening a PR instead of polling.",
        parameters={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "list", "stop"]}, "pr": {"type": "string"}, "note": {"type": "string"}}},
        execute=execute, prompt_snippet="Watch a pull request for changes")}


def _watch_unload(session: Any) -> None:
    st = getattr(session, "_pr_watch", None)
    if st:
        st["stop"].set()
    session._pr_watch = None


CAPABILITIES = [
    Capability("advisor", "Advisor", "A periodic second-opinion review of the agent's recent work; advice reaches the agent with "
               "your next message.", "OpenClaw advisor", prompt=_advisor_setup, on_prompt=_advisor_on_prompt, unload=_advisor_unload,
               commands=lambda s: {"advise": ("Review the recent work now", lambda _a: _advise_now(s))}),
    Capability("watch-pr", "Pull request watcher", "Follow a pull request and wake the agent when checks, reviews or comments "
               "change.", "Letta watch-PR", tools=_watch_tools, unload=_watch_unload),
]
