"""Evaluations: run datasets under profiles/models, manage datasets, run LLM-as-a-judge & code evaluators, and compare runs.

A dataset is a JSONL file (or a managed JSON dataset in `<agent-dir>/datasets/`):

    {"id": "sum", "prompt": "What is 17 * 23? Reply with the number only.", "expect": "391"}
    {"id": "readme", "prompt": "Which license does this repo use?", "expect": {"contains": ["MIT"], "not_contains": ["GPL"]}}
    {"id": "date", "prompt": "Print today's ISO date.", "expect": {"regex": "\\\\d{4}-\\\\d{2}-\\\\d{2}"}}

`expect` may be a string (must appear in the answer, case-insensitive), or an object with `contains`,
`not_contains` (lists), `regex`, `tools` (tool names that must have been called), and optional
`llm_judge` (`{"rubric": "...", "min_score": 0.7, "model": "..."}`). A case with no `expect` always passes
and is recorded for its cost, latency, and trace.

CLI:
    omni eval cases.jsonl [--profiles core,coder] [--models m1,m2] [--parallel 4] [--judge-model M] [--rubric R] [--sample 0.5]
    omni eval compare <run_a.json> <run_b.json>
    omni eval dataset list|create|add-item|add-trace ...
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import inspect
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

JUDGE_SYSTEM_PROMPT = (
    "You are a strict, impartial evaluation judge. Evaluate the assistant's answer against the rubric "
    "and optional expected output. Reply ONLY with a JSON object: "
    '{"score": <float 0.0 to 1.0>, "passed": <boolean>, "reasoning": "<short explanation>"}.'
)


def _iso(ts: Optional[float] = None) -> str:
    t = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def _slug(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(name or "").strip()).strip("._")
    if not clean:
        raise ValueError("dataset name must contain alphanumeric characters")
    return clean


def datasets_dir(agent_dir: Union[str, Path]) -> Path:
    return Path(agent_dir) / "datasets"


# ---------------------------------------------------------------------------
# Managed Datasets (`<agent-dir>/datasets/`)
# ---------------------------------------------------------------------------

def _dataset_path(agent_dir: Union[str, Path], name: str) -> Path:
    return datasets_dir(agent_dir) / f"{_slug(name)}.json"


def create_dataset(
    agent_dir: Union[str, Path],
    name: str,
    *,
    description: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    input_schema: Optional[Dict[str, Any]] = None,
    expected_output_schema: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create or update a managed dataset JSON file under `<agent-dir>/datasets/`."""
    d = datasets_dir(agent_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = _dataset_path(agent_dir, name)
    now = _iso()
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
    else:
        existing = {
            "id": uuid.uuid4().hex,
            "name": str(name).strip(),
            "created_at": now,
            "items": [],
        }
    existing["description"] = str(description if description is not None else existing.get("description", ""))
    if metadata is not None:
        existing["metadata"] = dict(metadata)
    else:
        existing.setdefault("metadata", {})
    if input_schema is not None:
        existing["input_schema"] = input_schema
    if expected_output_schema is not None:
        existing["expected_output_schema"] = expected_output_schema
    existing["updated_at"] = now
    path.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return existing


def get_dataset(agent_dir: Union[str, Path], name: str) -> Optional[Dict[str, Any]]:
    path = _dataset_path(agent_dir, name)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    jpath = datasets_dir(agent_dir) / f"{_slug(name)}.jsonl"
    if jpath.is_file():
        cases = load_dataset(str(jpath))
        return {"id": _slug(name), "name": name, "description": "", "items": cases, "path": str(jpath)}
    return None


def list_datasets(agent_dir: Union[str, Path]) -> List[Dict[str, Any]]:
    d = datasets_dir(agent_dir)
    if not d.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for f in sorted(d.iterdir()):
        if f.suffix == ".json" and f.is_file():
            try:
                obj = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items = obj.get("items") or []
            out.append({
                "id": obj.get("id") or f.stem,
                "name": obj.get("name") or f.stem,
                "description": obj.get("description") or "",
                "item_count": len([it for it in items if it.get("status", "ACTIVE") == "ACTIVE"]),
                "total_items": len(items),
                "metadata": obj.get("metadata") or {},
                "created_at": obj.get("created_at"),
                "updated_at": obj.get("updated_at"),
                "path": str(f),
            })
        elif f.suffix == ".jsonl" and f.is_file():
            try:
                items = load_dataset(str(f))
            except (OSError, ValueError):
                items = []
            out.append({
                "id": f.stem,
                "name": f.stem,
                "description": "",
                "item_count": len(items),
                "total_items": len(items),
                "metadata": {},
                "path": str(f),
            })
    return out


def add_dataset_item(
    agent_dir: Union[str, Path],
    dataset_name: str,
    input: Any = None,
    expected_output: Any = None,
    *,
    metadata: Optional[Dict[str, Any]] = None,
    item_id: Optional[str] = None,
    source_trace_id: Optional[str] = None,
    source_observation_id: Optional[str] = None,
    status: str = "ACTIVE",
    prompt: Optional[str] = None,
    expect: Any = None,
) -> Dict[str, Any]:
    """Append or update an item inside managed dataset `<agent-dir>/datasets/<name>.json`."""
    ds = get_dataset(agent_dir, dataset_name)
    if ds is None:
        ds = create_dataset(agent_dir, dataset_name)
    resolved_prompt = prompt if prompt is not None else (input if isinstance(input, str) else json.dumps(input, ensure_ascii=False) if input is not None else "")
    if not str(resolved_prompt).strip():
        raise ValueError("dataset item requires `input` or `prompt`")
    resolved_expect = expect if expect is not None else expected_output
    now = _iso()
    item: Dict[str, Any] = {
        "id": item_id or f"item-{uuid.uuid4().hex[:10]}",
        "status": str(status or "ACTIVE").upper(),
        "input": input if input is not None else resolved_prompt,
        "expected_output": expected_output if expected_output is not None else resolved_expect,
        "prompt": str(resolved_prompt),
        "expect": resolved_expect,
        "metadata": dict(metadata or {}),
        "source_trace_id": source_trace_id,
        "source_observation_id": source_observation_id,
        "created_at": now,
        "updated_at": now,
    }
    items = ds.setdefault("items", [])
    idx = next((i for i, it in enumerate(items) if it.get("id") == item["id"]), None)
    if idx is not None:
        item["created_at"] = items[idx].get("created_at", now)
        items[idx] = item
    else:
        items.append(item)
    ds["updated_at"] = now
    _dataset_path(agent_dir, dataset_name).write_text(json.dumps(ds, indent=2, ensure_ascii=False), encoding="utf-8")
    return item


def _find_trace_in_dir(agent_dir: Union[str, Path], trace_id: str) -> Optional[Dict[str, Any]]:
    d = Path(agent_dir) / "traces"
    if not d.is_dir():
        return None
    for f in sorted(d.glob("*.jsonl")):
        try:
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("id") == trace_id and isinstance(obj.get("observations"), list):
                    return obj
        except (OSError, ValueError):
            continue
    return None


def add_trace_to_dataset(
    agent_dir: Union[str, Path],
    dataset_name: str,
    trace_or_id: Union[str, Dict[str, Any]],
    *,
    expected_output: Any = None,
    observation_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    item_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Promote a local trace (or specific observation inside it) into a dataset item."""
    if isinstance(trace_or_id, dict):
        tr = trace_or_id
    else:
        tr = _find_trace_in_dir(agent_dir, str(trace_or_id))
        if tr is None:
            raise ValueError(f"trace '{trace_or_id}' not found under {Path(agent_dir) / 'traces'}")

    trace_id = str(tr.get("id") or "")
    inp = tr.get("input")
    out = tr.get("output")
    if observation_id:
        obs = next((o for o in tr.get("observations") or [] if o.get("id") == observation_id), None)
        if obs is None:
            raise ValueError(f"observation '{observation_id}' not found in trace '{trace_id}'")
        inp = obs.get("input") if obs.get("input") is not None else inp
        out = obs.get("output") if obs.get("output") is not None else out

    if isinstance(inp, dict) and "chars" in inp and len(inp) == 1:
        raise ValueError("cannot promote trace with redacted content (`tracing.content: false`)")
    prompt_str = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False, default=str)
    exp = expected_output if expected_output is not None else out
    meta = {"sourceSessionId": tr.get("sessionId"), "outcome": tr.get("outcome"), **(metadata or {})}
    return add_dataset_item(
        agent_dir,
        dataset_name,
        input=inp,
        expected_output=exp,
        metadata=meta,
        item_id=item_id,
        source_trace_id=trace_id or None,
        source_observation_id=observation_id,
        prompt=prompt_str,
        expect=exp,
    )


# ---------------------------------------------------------------------------
# Dataset loading & Deterministic checks + Sampling + Evaluators
# ---------------------------------------------------------------------------

def load_dataset(path: str, agent_dir: Optional[Union[str, Path]] = None) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.exists() and agent_dir is not None:
        managed = _dataset_path(agent_dir, path)
        if managed.is_file():
            p = managed
        else:
            jl = datasets_dir(agent_dir) / f"{_slug(path)}.jsonl"
            if jl.is_file():
                p = jl
    if p.suffix == ".json" and p.is_file():
        obj = json.loads(p.read_text(encoding="utf-8"))
        raw_items = obj.get("items") if isinstance(obj, dict) else obj
        cases: List[Dict[str, Any]] = []
        for idx, it in enumerate(raw_items or [], 1):
            if not isinstance(it, dict) or it.get("status", "ACTIVE") != "ACTIVE":
                continue
            prompt_val = it.get("prompt")
            if prompt_val is None and it.get("input") is not None:
                inp = it["input"]
                prompt_val = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
            if not str(prompt_val or "").strip():
                raise ValueError(f"{p}:{idx}: each case needs a `prompt`")
            c = dict(it)
            c["prompt"] = str(prompt_val)
            c.setdefault("id", f"case-{idx}")
            if "expect" not in c and "expected_output" in c:
                c["expect"] = c["expected_output"]
            cases.append(c)
        if not cases:
            raise ValueError(f"{p}: no cases")
        return cases

    cases = []
    with open(p, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                c = json.loads(line)
            except ValueError as e:
                raise ValueError(f"{path}:{n}: not valid JSON ({e})") from None
            if not isinstance(c, dict):
                raise ValueError(f"{path}:{n}: each case needs a `prompt`")
            if not str(c.get("prompt") or "").strip():
                if c.get("input") is not None:
                    c["prompt"] = c["input"] if isinstance(c["input"], str) else json.dumps(c["input"], ensure_ascii=False)
                else:
                    raise ValueError(f"{path}:{n}: each case needs a `prompt`")
            c.setdefault("id", f"case-{n}")
            if "expect" not in c and "expected_output" in c:
                c["expect"] = c["expected_output"]
            cases.append(c)
    if not cases:
        raise ValueError(f"{path}: no cases")
    return cases


load_cases = load_dataset


def should_sample(case_id: str, sample_rate: float = 1.0, seed: Union[int, str] = 42) -> bool:
    """Deterministic hash-based sampling in `[0.0, 1.0]` keyed by `(seed, case_id)`."""
    if sample_rate >= 1.0:
        return True
    if sample_rate <= 0.0:
        return False
    digest = hashlib.sha256(f"{seed}:{case_id}".encode("utf-8")).hexdigest()
    ratio = int(digest[:8], 16) / 0xFFFFFFFF
    return ratio < float(sample_rate)


def _resolve_judge_model(model: Optional[Union[str, Dict[str, Any]]], agent_dir: Optional[Union[str, Path]]) -> Dict[str, Any]:
    if isinstance(model, dict):
        return model
    from .ai.models import ModelRegistry
    from .ai.auth import AuthStorage
    from .ai.stream import Faux
    adir = Path(agent_dir) if agent_dir else Path.cwd()
    reg = ModelRegistry(adir)
    if model:
        resolved = reg.resolve(model)
        if resolved is None:
            raise ValueError(f"unknown judge model '{model}'")
        return resolved
    if Faux.queue:
        return reg.resolve("faux/faux-1") or {"id": "faux-1", "provider": "faux", "api": "faux", "cost": {"input": 0, "output": 0}}
    auth = AuthStorage(adir, reg)
    for m in reg.all():
        if m["provider"] != "faux" and auth.has_auth(m["provider"]):
            return m
    return reg.resolve("faux/faux-1") or {"id": "faux-1", "provider": "faux", "api": "faux", "cost": {"input": 0, "output": 0}}


def _parse_judge_reply(text: str, threshold: float = 0.5) -> Tuple[float, bool, str]:
    raw = text.strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            score = float(obj.get("score", 1.0 if obj.get("passed") else 0.0))
            score = max(0.0, min(1.0, score))
            passed = bool(obj["passed"]) if "passed" in obj else (score >= threshold)
            reasoning = str(obj.get("reasoning") or obj.get("reason") or "")
            return score, passed, reasoning
        except (ValueError, TypeError, KeyError):
            pass
    low = raw.lower()
    num_m = re.search(r"\b(0(?:\.\d+)?|1(?:\.0+)?)\b", raw)
    if num_m:
        score = max(0.0, min(1.0, float(num_m.group(1))))
        return score, score >= threshold, raw[:200]
    if any(w in low for w in ("fail", "incorrect", "wrong", "no")):
        return 0.0, False, raw[:200]
    if any(w in low for w in ("pass", "correct", "yes")):
        return 1.0, True, raw[:200]
    return 0.0, False, raw[:200]


def llm_judge(
    prompt_text: str,
    answer: str,
    rubric: str,
    *,
    expected: Any = None,
    model: Optional[Union[str, Dict[str, Any]]] = None,
    agent_dir: Optional[Union[str, Path]] = None,
    api_key: Optional[str] = None,
    threshold: float = 0.5,
) -> Dict[str, Any]:
    """Run an LLM-as-a-judge evaluation via `src.pi.ai.stream.complete()`."""
    from .ai.auth import AuthStorage
    from .ai.models import model_key
    from .ai.stream import complete

    jm = _resolve_judge_model(model, agent_dir)
    key = api_key
    if not key:
        if jm.get("provider") == "faux":
            key = "faux"
        elif agent_dir:
            key = AuthStorage(Path(agent_dir)).get_api_key(jm["provider"]) or "eval"
        else:
            key = "eval"

    parts = [f"Task Prompt:\n{prompt_text}", f"Assistant Answer:\n{answer}", f"Grading Rubric:\n{rubric}"]
    if expected is not None and not isinstance(expected, dict):
        parts.append(f"Reference Expected Output:\n{expected}")
    user_msg = {"role": "user", "content": "\n\n".join(parts), "timestamp": int(time.time() * 1000)}
    reply = complete(jm, {"systemPrompt": JUDGE_SYSTEM_PROMPT, "messages": [user_msg], "tools": []}, {"apiKey": key})
    if reply.get("stopReason") in ("error", "aborted"):
        raise RuntimeError(reply.get("errorMessage") or "judge call failed")
    reply_text = "".join(b.get("text", "") for b in reply.get("content") or [] if b.get("type") == "text").strip()
    score, passed, reasoning = _parse_judge_reply(reply_text, threshold=threshold)
    usage = reply.get("usage") or {}
    return {
        "score": round(score, 4),
        "passed": passed,
        "reasoning": reasoning,
        "model": model_key(jm),
        "usage": usage,
        "cost": float((usage.get("cost") or {}).get("total") or 0.0),
    }


def _run_code_evaluator(fn: Callable[..., Any], case: Dict[str, Any], answer: str, tools_used: List[str]) -> Tuple[bool, float, str, str]:
    name = getattr(fn, "__name__", "evaluator")
    ctx = {"tools": tools_used, "case": case, "answer": answer}
    try:
        sig = inspect.signature(fn)
        nargs = len([p for p in sig.parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)])
    except (ValueError, TypeError):
        nargs = 3
    if nargs <= 1:
        res = fn(answer)
    elif nargs == 2:
        res = fn(case, answer)
    else:
        res = fn(case, answer, ctx)

    if isinstance(res, bool):
        return res, (1.0 if res else 0.0), ("" if res else f"{name} returned False"), name
    if isinstance(res, (int, float)):
        sc = max(0.0, min(1.0, float(res)))
        return sc >= 0.5, sc, ("" if sc >= 0.5 else f"{name} score {sc}"), name
    if isinstance(res, tuple) and len(res) >= 2:
        ok = bool(res[0])
        return ok, (1.0 if ok else 0.0), str(res[1] or ""), name
    if isinstance(res, dict):
        ok = bool(res.get("passed", float(res.get("score", 0.0)) >= 0.5))
        sc = float(res.get("score", 1.0 if ok else 0.0))
        return ok, sc, str(res.get("reason") or res.get("why") or ""), str(res.get("name") or name)
    ok = bool(res)
    return ok, (1.0 if ok else 0.0), "", name


def check(expect: Any, answer: str, tools_used: List[str], *, prompt_text: str = "", agent_dir: Optional[Union[str, Path]] = None) -> Tuple[bool, str]:
    """(passed, why not)."""
    if expect is None:
        return True, ""
    if callable(expect):
        ok, _sc, why, _name = _run_code_evaluator(expect, {"prompt": prompt_text}, answer, tools_used)
        return ok, why
    if isinstance(expect, str):
        expect = {"contains": [expect]}
    if not isinstance(expect, dict):
        return False, "expect must be a string or an object"
    low = answer.lower()
    for s in expect.get("contains") or []:
        if str(s).lower() not in low:
            return False, f"missing '{s}'"
    for s in expect.get("not_contains") or []:
        if str(s).lower() in low:
            return False, f"contains '{s}'"
    if expect.get("regex"):
        try:
            if not re.search(str(expect["regex"]), answer, re.S):
                return False, f"does not match /{expect['regex']}/"
        except re.error as e:
            return False, f"bad regex: {e}"
    for t in expect.get("tools") or []:
        if t not in tools_used:
            return False, f"did not call {t}"
    if expect.get("predicate") and callable(expect["predicate"]):
        ok, _sc, why, _name = _run_code_evaluator(expect["predicate"], {"prompt": prompt_text, "expect": expect}, answer, tools_used)
        if not ok:
            return False, why or "predicate failed"
    if expect.get("llm_judge"):
        jcfg = expect["llm_judge"]
        if isinstance(jcfg, str):
            jcfg = {"rubric": jcfg}
        jr = llm_judge(
            prompt_text,
            answer,
            str(jcfg.get("rubric") or "Is the answer accurate and helpful?"),
            expected=expect.get("expected_output"),
            model=jcfg.get("model"),
            agent_dir=agent_dir,
            threshold=float(jcfg.get("min_score", 0.5)),
        )
        if not jr["passed"]:
            return False, jr["reasoning"] or f"judge score {jr['score']}"
    return True, ""


# ---------------------------------------------------------------------------
# Case & Suite Execution
# ---------------------------------------------------------------------------

def run_case(
    agent_dir: Path,
    case: Dict[str, Any],
    profile: Optional[str],
    model: Optional[str],
    cwd: str,
    *,
    evaluators: Optional[List[Any]] = None,
    judge_model: Optional[Union[str, Dict[str, Any]]] = None,
    rubric: Optional[str] = None,
    judge_sample_rate: float = 1.0,
    sample_seed: Union[int, str] = 42,
    dataset_run_id: Optional[str] = None,
    trace: bool = False,
) -> Dict[str, Any]:
    from .agent import AgentSession, SessionOptions
    from .caps import tracing
    from .modes import HeadlessUI

    started = time.time()
    out: Dict[str, Any] = {
        "id": case["id"],
        "passed": False,
        "why": "",
        "answer": "",
        "seconds": 0.0,
        "input": 0,
        "output": 0,
        "cost": 0.0,
        "tools": [],
        "turns": 0,
        "score": 0.0,
        "scores": {},
        "trace_id": None,
    }
    s = None
    attached_tracer = None
    try:
        s = AgentSession(
            SessionOptions(cwd=cwd, mode="print", profile=profile, model=model, no_session=True, approve=True, agent_dir=str(agent_dir)),
            ui=HeadlessUI(),
        )
        s.start()
        if trace and tracing.tracer_of(s) is None:
            attached_tracer = tracing.Tracer(s)
            s._tracer = attached_tracer
        s.prompt(str(case["prompt"]), source="eval")
        tr = tracing.tracer_of(s)
        if tr is not None and tr.last is not None:
            out["trace_id"] = tr.last["id"]

        msgs = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message"]
        assistants = [m for m in msgs if m.get("role") == "assistant"]
        for m in assistants:
            u = m.get("usage") or {}
            out["input"] += (u.get("input") or 0) + (u.get("cacheRead") or 0)
            out["output"] += u.get("output") or 0
            out["cost"] += float((u.get("cost") or {}).get("total") or 0.0)
            out["tools"] += [b.get("name") for b in m.get("content") or [] if b.get("type") == "toolCall"]
        out["turns"] = len(assistants)
        last = assistants[-1] if assistants else None
        if last is None:
            out["why"] = "no answer"
        elif last.get("stopReason") in ("error", "aborted"):
            out["why"] = f"{last.get('stopReason')}: {last.get('errorMessage') or ''}".strip()
        else:
            out["answer"] = "".join(b.get("text", "") for b in last.get("content") or [] if b.get("type") == "text").strip()
            passed, why = check(case.get("expect"), out["answer"], out["tools"], prompt_text=str(case["prompt"]), agent_dir=agent_dir)
            scores: Dict[str, float] = {}
            if case.get("expect") is not None:
                scores["assertion"] = 1.0 if passed else 0.0

            eval_reasons: List[str] = [why] if (not passed and why) else []
            all_evals = list(evaluators or [])
            if rubric:
                all_evals.append({"kind": "llm_judge", "rubric": rubric, "model": judge_model, "sample_rate": judge_sample_rate})

            for ev in all_evals:
                if callable(ev):
                    ok, sc, ewhy, ename = _run_code_evaluator(ev, case, out["answer"], out["tools"])
                    scores[ename] = sc
                    if not ok:
                        passed = False
                        eval_reasons.append(ewhy or f"{ename} failed")
                elif isinstance(ev, dict) and (ev.get("kind") == "llm_judge" or "rubric" in ev):
                    sr = float(ev.get("sample_rate", judge_sample_rate))
                    if not should_sample(str(case["id"]), sr, seed=ev.get("seed", sample_seed)):
                        out["sampled_out_evaluators"] = out.get("sampled_out_evaluators", 0) + 1
                        continue
                    jr = llm_judge(
                        str(case["prompt"]),
                        out["answer"],
                        str(ev.get("rubric") or ""),
                        expected=case.get("expect") if not isinstance(case.get("expect"), dict) else case.get("expected_output"),
                        model=ev.get("model") or judge_model,
                        agent_dir=agent_dir,
                        threshold=float(ev.get("min_score", 0.5)),
                    )
                    scores[str(ev.get("name") or "llm_judge")] = jr["score"]
                    out["cost"] += jr.get("cost", 0.0)
                    out["judge"] = jr
                    if not jr["passed"]:
                        passed = False
                        eval_reasons.append(jr["reasoning"] or f"judge score {jr['score']}")

            out["passed"] = passed
            out["why"] = "; ".join(r for r in eval_reasons if r)
            out["scores"] = scores
            if scores:
                out["score"] = round(sum(scores.values()) / len(scores), 4)
            else:
                out["score"] = 1.0 if passed else 0.0

            if out["trace_id"] and tr is not None:
                for sname, sval in (out["scores"] or {"eval_pass": out["score"]}).items():
                    try:
                        tr.score_rich(
                            name=sname,
                            value=sval,
                            data_type="NUMERIC",
                            comment=out["why"] or "eval",
                            trace_id=out["trace_id"],
                            dataset_run_id=dataset_run_id,
                            source="API",
                        )
                    except Exception:
                        pass
    except Exception as e:
        out["why"] = f"{type(e).__name__}: {e}"
    finally:
        if s is not None:
            try:
                if attached_tracer is not None:
                    tracing._unload(s)
                s.shutdown()
            except Exception:
                pass
    out["seconds"] = round(time.time() - started, 3)
    return out


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 4)
    rank = (pct / 100.0) * (len(s) - 1)
    lo = int(rank)
    hi = min(len(s) - 1, lo + 1)
    frac = rank - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 4)


def run(
    agent_dir: Path,
    dataset: str,
    profiles: Optional[List[str]] = None,
    models: Optional[List[str]] = None,
    cwd: Optional[str] = None,
    on_case: Any = None,
    *,
    parallel: int = 1,
    evaluators: Optional[List[Any]] = None,
    judge_model: Optional[Union[str, Dict[str, Any]]] = None,
    rubric: Optional[str] = None,
    sample_rate: float = 1.0,
    judge_sample_rate: float = 1.0,
    sample_seed: Union[int, str] = 42,
    trace: bool = False,
) -> Dict[str, Any]:
    cases = load_dataset(dataset, agent_dir=agent_dir)
    if sample_rate < 1.0:
        cases = [c for c in cases if should_sample(str(c["id"]), sample_rate, seed=sample_seed)]
        if not cases:
            raise ValueError(f"{dataset}: sample_rate={sample_rate} selected 0 cases")
    cwd = cwd or os.getcwd()
    variants = [(p, m) for p in (profiles or [None]) for m in (models or [None])]
    run_id = uuid.uuid4().hex[:12]
    report: Dict[str, Any] = {
        "run_id": run_id,
        "dataset": os.path.abspath(dataset) if os.path.exists(dataset) else dataset,
        "started": time.time(),
        "cases": len(cases),
        "parallel": max(1, int(parallel)),
        "variants": [],
    }
    workers = max(1, int(parallel))
    for profile, model in variants:
        label = " · ".join(x for x in (profile, model) if x) or "active profile"
        if workers == 1 or len(cases) <= 1:
            results = []
            for case in cases:
                r = run_case(
                    agent_dir,
                    case,
                    profile,
                    model,
                    cwd,
                    evaluators=evaluators,
                    judge_model=judge_model,
                    rubric=rubric,
                    judge_sample_rate=judge_sample_rate,
                    sample_seed=sample_seed,
                    dataset_run_id=run_id,
                    trace=trace,
                )
                results.append(r)
                if on_case:
                    on_case(label, r)
        else:
            def _exec(case_item: Dict[str, Any]) -> Dict[str, Any]:
                r = run_case(
                    agent_dir,
                    case_item,
                    profile,
                    model,
                    cwd,
                    evaluators=evaluators,
                    judge_model=judge_model,
                    rubric=rubric,
                    judge_sample_rate=judge_sample_rate,
                    sample_seed=sample_seed,
                    dataset_run_id=run_id,
                    trace=trace,
                )
                if on_case:
                    on_case(label, r)
                return r

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(cases)), thread_name_prefix="omni-eval") as pool:
                results = list(pool.map(_exec, cases))

        passed = sum(1 for r in results if r["passed"])
        latencies = [float(r.get("seconds") or 0.0) for r in results]
        scores_list = [float(r.get("score") or 0.0) for r in results]
        total_cost = round(sum(r["cost"] for r in results), 6)
        report["variants"].append({
            "label": label,
            "profile": profile,
            "model": model,
            "results": results,
            "passed": passed,
            "total": len(results),
            "pass_rate": round(passed / len(results), 4) if results else 0.0,
            "input": sum(r["input"] for r in results),
            "output": sum(r["output"] for r in results),
            "cost": total_cost,
            "total_cost": total_cost,
            "seconds": round(sum(latencies), 2),
            "avg_seconds": round(sum(latencies) / len(latencies), 4) if latencies else 0.0,
            "p50_seconds": _percentile(latencies, 50),
            "p95_seconds": _percentile(latencies, 95),
            "avg_score": round(sum(scores_list) / len(scores_list), 4) if scores_list else 0.0,
        })
    d = Path(agent_dir) / "evals"
    d.mkdir(parents=True, exist_ok=True)
    report["file"] = str(d / (time.strftime("%Y%m%d-%H%M%S") + f"-{run_id[:6]}.json"))
    Path(report["file"]).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


run_suite = run


def _load_report(run_ref: Union[str, Path, Dict[str, Any]], agent_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    if isinstance(run_ref, dict):
        return run_ref
    p = Path(run_ref)
    if not p.is_file() and agent_dir is not None:
        d = Path(agent_dir) / "evals"
        cand = d / (str(run_ref) if str(run_ref).endswith(".json") else f"{run_ref}.json")
        if cand.is_file():
            p = cand
        elif d.is_dir():
            matches = sorted(d.glob(f"*{run_ref}*.json"))
            if matches:
                p = matches[-1]
    if not p.is_file():
        raise ValueError(f"eval run '{run_ref}' not found")
    return json.loads(p.read_text(encoding="utf-8"))


def compare_runs(
    run_a: Union[str, Path, Dict[str, Any]],
    run_b: Union[str, Path, Dict[str, Any]],
    agent_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Compare two eval runs (baseline A vs candidate B) across metrics and per-case regressions/improvements."""
    ra = _load_report(run_a, agent_dir=agent_dir)
    rb = _load_report(run_b, agent_dir=agent_dir)
    va_list = ra.get("variants") or []
    vb_list = rb.get("variants") or []
    vb_by_label = {v.get("label"): v for v in vb_list}

    comparisons: List[Dict[str, Any]] = []
    for idx, va in enumerate(va_list):
        vb = vb_by_label.get(va.get("label")) or (vb_list[idx] if idx < len(vb_list) else None)
        if vb is None:
            continue
        res_a = {r["id"]: r for r in va.get("results") or []}
        res_b = {r["id"]: r for r in vb.get("results") or []}
        regressions, improvements, score_deltas = [], [], {}
        unchanged_pass, unchanged_fail = [], []
        for cid in list(dict.fromkeys(list(res_a.keys()) + list(res_b.keys()))):
            ca, cb = res_a.get(cid), res_b.get(cid)
            if ca and cb:
                pa, pb = bool(ca.get("passed")), bool(cb.get("passed"))
                if pa and not pb:
                    regressions.append({"id": cid, "why_b": cb.get("why", "")})
                elif not pa and pb:
                    improvements.append({"id": cid, "why_a": ca.get("why", "")})
                elif pa and pb:
                    unchanged_pass.append(cid)
                else:
                    unchanged_fail.append(cid)
                sa = float(ca.get("score", 1.0 if pa else 0.0))
                sb = float(cb.get("score", 1.0 if pb else 0.0))
                score_deltas[cid] = round(sb - sa, 4)

        def _rate(v: Dict[str, Any]) -> float:
            if "pass_rate" in v:
                return float(v["pass_rate"])
            n = len(v.get("results") or [])
            return (float(v.get("passed", 0)) / n) if n else 0.0

        def _avg_score(v: Dict[str, Any]) -> float:
            if "avg_score" in v:
                return float(v["avg_score"])
            rs = v.get("results") or []
            return sum(float(r.get("score", 1.0 if r.get("passed") else 0.0)) for r in rs) / len(rs) if rs else 0.0

        def _avg_lat(v: Dict[str, Any]) -> float:
            if "avg_seconds" in v:
                return float(v["avg_seconds"])
            rs = v.get("results") or []
            return sum(float(r.get("seconds") or 0.0) for r in rs) / len(rs) if rs else 0.0

        comparisons.append({
            "label_a": va.get("label"),
            "label_b": vb.get("label"),
            "pass_rate_a": round(_rate(va), 4),
            "pass_rate_b": round(_rate(vb), 4),
            "pass_rate_delta": round(_rate(vb) - _rate(va), 4),
            "avg_score_a": round(_avg_score(va), 4),
            "avg_score_b": round(_avg_score(vb), 4),
            "avg_score_delta": round(_avg_score(vb) - _avg_score(va), 4),
            "avg_seconds_delta": round(_avg_lat(vb) - _avg_lat(va), 4),
            "p50_delta": round(float(vb.get("p50_seconds", 0.0)) - float(va.get("p50_seconds", 0.0)), 4),
            "p95_delta": round(float(vb.get("p95_seconds", 0.0)) - float(va.get("p95_seconds", 0.0)), 4),
            "cost_delta": round(float(vb.get("cost", 0.0)) - float(va.get("cost", 0.0)), 6),
            "regressions": regressions,
            "improvements": improvements,
            "unchanged_pass": unchanged_pass,
            "unchanged_fail": unchanged_fail,
            "score_deltas": score_deltas,
        })

    return {
        "run_a": ra.get("run_id") or ra.get("file") or "A",
        "run_b": rb.get("run_id") or rb.get("file") or "B",
        "comparisons": comparisons,
    }


def format_comparison(cmp: Dict[str, Any]) -> str:
    rows = [f"Comparison: {cmp['run_a']} -> {cmp['run_b']}"]
    for c in cmp.get("comparisons") or []:
        lbl = c["label_a"] if c["label_a"] == c["label_b"] else f"{c['label_a']} vs {c['label_b']}"
        rows.append(
            f"  {lbl}: pass_rate {c['pass_rate_a']:.1%} -> {c['pass_rate_b']:.1%} ({c['pass_rate_delta']:+.1%}) · "
            f"avg_score {c['avg_score_a']:.3f} -> {c['avg_score_b']:.3f} ({c['avg_score_delta']:+.3f}) · "
            f"cost {c['cost_delta']:+.4f} · p95 {c['p95_delta']:+.3f}s"
        )
        if c["improvements"]:
            rows.append("    improvements: " + ", ".join(x["id"] for x in c["improvements"]))
        if c["regressions"]:
            rows.append("    regressions: " + ", ".join(f"{x['id']} ({x['why_b']})" for x in c["regressions"]))
    return "\n".join(rows)


def format_report(report: Dict[str, Any]) -> str:
    n = report["cases"]
    width = max(14, max(len(v["label"]) for v in report["variants"]))
    rows = [f"{'variant':<{width}}  passed   tokens in/out      cost    time", "-" * (width + 46)]
    for v in report["variants"]:
        rows.append(f"{v['label']:<{width}}  {v['passed']:>2}/{n:<3}  {v['input']:>8}/{v['output']:<7} ${v['cost']:<7.4f} {v['seconds']:>6.1f}s")
    for v in report["variants"]:
        if "p50_seconds" in v or "avg_score" in v:
            rows.append(
                f"  metrics ({v['label']}): pass_rate={v.get('pass_rate', 0):.1%} · avg_score={v.get('avg_score', 0):.3f} · "
                f"avg={v.get('avg_seconds', 0):.2f}s · p50={v.get('p50_seconds', 0):.2f}s · p95={v.get('p95_seconds', 0):.2f}s"
            )
    for v in report["variants"]:
        failed = [r for r in v["results"] if not r["passed"]]
        if failed:
            rows.append(f"\n{v['label']} — failed:")
            rows += [f"  {r['id']}: {r['why']}" + (f"  (answer: {r['answer'][:80]!r})" if r["answer"] else "") for r in failed]
    rows.append(f"\nFull results: {report['file']}")
    return "\n".join(rows)


def _dataset_cli(argv: List[str], agent_dir: Path) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: omni eval dataset list | create <name> [--description D] | add-item <name> --input X [--expected Y] | add-trace <name> <trace_id>")
        return 2
    sub = argv[0]
    rest = argv[1:]
    try:
        if sub == "list":
            items = list_datasets(agent_dir)
            if not items:
                print("No managed datasets yet.")
            for ds in items:
                print(f"{ds['name']}  ({ds['item_count']} items)  {ds.get('description', '')}".strip())
            return 0
        if sub == "create":
            if not rest:
                print("usage: omni eval dataset create <name> [--description D]")
                return 2
            name = rest[0]
            desc = ""
            if len(rest) >= 3 and rest[1] == "--description":
                desc = rest[2]
            ds = create_dataset(agent_dir, name, description=desc)
            print(f"Created dataset '{ds['name']}'")
            return 0
        if sub == "add-item":
            if not rest:
                print("usage: omni eval dataset add-item <name> --input TEXT [--expected TEXT]")
                return 2
            name = rest[0]
            inp, exp = None, None
            i = 1
            while i < len(rest):
                if rest[i] == "--input" and i + 1 < len(rest):
                    inp = rest[i + 1]
                    i += 2
                elif rest[i] == "--expected" and i + 1 < len(rest):
                    exp = rest[i + 1]
                    i += 2
                else:
                    i += 1
            it = add_dataset_item(agent_dir, name, input=inp, expected_output=exp)
            print(f"Added item {it['id']} to '{name}'")
            return 0
        if sub == "add-trace":
            if len(rest) < 2:
                print("usage: omni eval dataset add-trace <name> <trace_id> [--expected TEXT] [--observation ID]")
                return 2
            name, tid = rest[0], rest[1]
            exp, oid = None, None
            i = 2
            while i < len(rest):
                if rest[i] == "--expected" and i + 1 < len(rest):
                    exp = rest[i + 1]
                    i += 2
                elif rest[i] == "--observation" and i + 1 < len(rest):
                    oid = rest[i + 1]
                    i += 2
                else:
                    i += 1
            it = add_trace_to_dataset(agent_dir, name, tid, expected_output=exp, observation_id=oid)
            print(f"Added trace {tid} as item {it['id']} in '{name}'")
            return 0
    except ValueError as e:
        print(e)
        return 2
    print(f"unknown dataset subcommand '{sub}'")
    return 2


def cli(argv: List[str], agent_dir: Path) -> int:
    if not argv or argv[0].startswith("-"):
        print("usage: omni eval <cases.jsonl|dataset> [--profiles a,b] [--models x,y] [--parallel N] [--judge-model M] [--rubric R] [--sample RATE]")
        print("       omni eval compare <run_a> <run_b> [--json]")
        print("       omni eval dataset list|create|add-item|add-trace ...")
        return 2

    if argv[0] == "compare":
        rest = argv[1:]
        as_json = "--json" in rest
        pos = [a for a in rest if a != "--json"]
        if len(pos) != 2:
            print("usage: omni eval compare <run_a> <run_b> [--json]")
            return 2
        try:
            cmp = compare_runs(pos[0], pos[1], agent_dir=agent_dir)
        except (OSError, ValueError) as e:
            print(e)
            return 2
        print(json.dumps(cmp, indent=2, ensure_ascii=False) if as_json else format_comparison(cmp))
        return 0

    if argv[0] == "dataset":
        return _dataset_cli(argv[1:], agent_dir)

    opts = {
        "--profiles": "",
        "--models": "",
        "--parallel": "1",
        "--judge-model": "",
        "--rubric": "",
        "--sample": "1.0",
    }
    flags = {"--trace": False}
    rest = argv[1:]
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in flags:
            flags[tok] = True
            i += 1
        elif tok in opts and i + 1 < len(rest):
            opts[tok] = rest[i + 1]
            i += 2
        else:
            print(f"unknown option {tok}")
            return 2
    split = lambda v: [x.strip() for x in v.split(",") if x.strip()] or None  # noqa: E731
    try:
        parallel_n = int(opts["--parallel"])
        sample_r = float(opts["--sample"])
        report = run(
            agent_dir,
            argv[0],
            split(opts["--profiles"]),
            split(opts["--models"]),
            on_case=lambda label, r: print(f"  {'✓' if r['passed'] else '✗'} {label} · {r['id']} ({r['seconds']}s)", flush=True),
            parallel=parallel_n,
            judge_model=opts["--judge-model"] or None,
            rubric=opts["--rubric"] or None,
            sample_rate=sample_r,
            trace=flags["--trace"],
        )
    except (OSError, ValueError) as e:
        print(e)
        return 2
    print()
    print(format_report(report))
    return 0 if all(v["passed"] == report["cases"] for v in report["variants"]) else 1
