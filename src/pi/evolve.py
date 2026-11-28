"""Self-evolution: learn from past sessions and propose improvements (Hermes' self-evolution, in a reviewable form).

`omni evolve run` (or `/evolve run` in a session) reads your recent sessions and asks the model one question: what
would have made this work go better next time? The answer is a short list of **proposals**, each one of

    new_skill      a reusable procedure that was worked out by hand and will be needed again
    patch_skill    a correction to an existing skill that was wrong or out of date
    memory         a durable fact for core memory (`MEMORY.md` / `USER.md`)

Nothing is changed automatically. Proposals are saved to `<agent-dir>/evolution/` and you decide:

    omni evolve list                 /evolve
    omni evolve show <id>            /evolve show <id>
    omni evolve apply <id>           /evolve apply <id>       writes the skill or memory entry
    omni evolve discard <id>         /evolve discard <id>

One model call per run, over at most ~24,000 characters of transcript from the last 8 sessions.
"""
from __future__ import annotations

import ast
import difflib
import html
import json
import math
import random
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

MAX_SESSIONS, MAX_CHARS, PER_SESSION = 8, 24_000, 5_000
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
INSTRUCTIONS = """You improve a coding assistant by studying how its recent sessions went.

Look for:
- a procedure that was worked out step by step and will clearly be needed again -> propose a new skill
- an existing skill (listed below) whose instructions were wrong, incomplete or out of date -> propose a patch
- a durable fact about the user or the project that the assistant had to rediscover -> propose a memory entry

Be strict. Propose only what the transcripts clearly support, at most 4 proposals, and none if nothing qualifies.
A skill must be specific and actionable (exact commands, paths, checks), not general advice.

Reply with JSON only:
{"proposals": [
  {"kind": "new_skill", "name": "lowercase-with-hyphens", "description": "when to use it, one sentence", "content": "the instructions in markdown", "reason": "what in the sessions shows this is needed"},
  {"kind": "patch_skill", "name": "existing-skill-name", "content": "the full corrected instructions", "reason": "..."},
  {"kind": "memory", "target": "memory" | "user", "content": "one short sentence", "reason": "..."}
]}"""


def evo_dir(agent_dir: Path) -> Path:
    return Path(agent_dir) / "evolution"


def _session_text(path: str, limit: int) -> str:
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"message"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                m = e.get("message") if e.get("type") == "message" else None
                if not m:
                    continue
                role, c = m.get("role"), m.get("content")
                if role in ("user", "assistant"):
                    text = c if isinstance(c, str) else "".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
                    calls = [b.get("name") for b in (c if isinstance(c, list) else []) if isinstance(b, dict) and b.get("type") == "toolCall"]
                    if text.strip() or calls:
                        rows.append(f"{role.upper()}: {text.strip()[:1200]}" + (f" [tools: {', '.join(calls)}]" if calls else ""))
                elif role == "toolResult" and m.get("isError"):
                    text = "".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
                    rows.append(f"TOOL ERROR ({m.get('toolName')}): {text.strip()[:300]}")
    except OSError:
        return ""
    out = "\n".join(rows)
    return out if len(out) <= limit else out[:limit // 2] + "\n[...]\n" + out[-limit // 2:]


def gather(agent_dir: Path, skip: Optional[str] = None) -> str:
    from .session import SessionManager
    parts, total = [], 0
    for info in SessionManager.list_all_sessions(Path(agent_dir)):
        path = str(info.get("path") or "")
        if not path or path == skip:
            continue
        text = _session_text(path, PER_SESSION)
        if len(text) < 300:
            continue
        block = f"=== session in {info.get('cwd') or '?'} ===\n{text}"
        if total + len(block) > MAX_CHARS:
            break
        parts.append(block)
        total += len(block)
        if len(parts) >= MAX_SESSIONS:
            break
    return "\n\n".join(parts)


def parse(text: str) -> List[Dict[str, Any]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        return []
    out = []
    for p in data.get("proposals") or []:
        if not isinstance(p, dict) or not str(p.get("content") or "").strip():
            continue
        kind = p.get("kind")
        if kind in ("new_skill", "patch_skill"):
            name = str(p.get("name") or "").strip().lower()
            if not _NAME_RE.match(name) or len(name) > 64:
                continue
            p = dict(p, name=name)
        elif kind == "memory":
            p = dict(p, target=p.get("target") if p.get("target") in ("memory", "user") else "memory")
        else:
            continue
        out.append(p)
    return out[:4]


def load(agent_dir: Path) -> List[Dict[str, Any]]:
    out = []
    d = evo_dir(agent_dir)
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(p, dict) and p.get("id"):
                out.append(p)
        except (OSError, ValueError):
            continue
    return out


def _save(agent_dir: Path, p: Dict[str, Any]) -> None:
    d = evo_dir(agent_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{p['id']}.json").write_text(json.dumps(p, indent=2, ensure_ascii=False), encoding="utf-8")


def run(session: Any) -> str:
    """One evolution pass using `session`'s model. Returns a human-readable summary."""
    from .ai.stream import complete
    if session.model is None:
        return "No model selected."
    material = gather(session.agent_dir, skip=str(session.sessions.file or ""))
    if not material:
        return "No past sessions with enough content to learn from yet."
    skills = "\n".join(f"- {k.name}: {k.description[:120]}" for k in session.skills) or "(none)"
    msg = complete(session.model, {"systemPrompt": INSTRUCTIONS, "tools": [], "messages": [
        {"role": "user", "content": f"EXISTING SKILLS:\n{skills}\n\nRECENT SESSIONS:\n{material}", "timestamp": int(time.time() * 1000)}]},
        {"apiKey": session.auth.get_api_key(session.model["provider"]), "maxTokens": 4000})
    if msg.get("stopReason") == "error":
        return f"Evolution run failed: {msg.get('errorMessage') or 'model error'}"
    found = parse("".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text"))
    known = {k.name for k in session.skills}
    pending = [p for p in load(session.agent_dir) if p.get("status") == "pending"]
    saved = []
    for p in found:
        if p["kind"] == "patch_skill" and p["name"] not in known:
            p["kind"] = "new_skill"
            p.setdefault("description", f"Procedure for {p['name'].replace('-', ' ')}")
        if p["kind"] == "new_skill" and p["name"] in known:
            p["kind"] = "patch_skill"
        if any(q["kind"] == p["kind"] and q.get("name") == p.get("name") and q.get("content") == p.get("content") for q in pending):
            continue
        p.update(id=uuid.uuid4().hex[:6], status="pending", created=time.time())
        _save(session.agent_dir, p)
        saved.append(p)
    if not saved:
        return "Evolution run finished: nothing worth proposing."
    return f"{len(saved)} proposal(s) to review:\n" + format_list(saved) + "\nApply one with /evolve apply <id>, or /evolve show <id> to read it."


def format_list(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "No proposals. Run `evolve run` to look for some."
    rows = []
    for p in items:
        what = f"{p['kind'].replace('_', ' ')} {p.get('name') or '(' + p.get('target', 'memory') + ')'}"
        rows.append(f"  {p['id']}  {p.get('status', 'pending'):<9} {what} — {str(p.get('reason') or p.get('description') or '')[:110]}")
    return "\n".join(rows)


def show(agent_dir: Path, pid: str) -> str:
    p = next((x for x in load(agent_dir) if x["id"] == pid), None)
    if p is None:
        return f"No proposal {pid}."
    head = f"{p['id']} · {p['kind']} · {p.get('name') or p.get('target')} · {p.get('status')}\nWhy: {p.get('reason') or '—'}"
    if p.get("description"):
        head += f"\nWhen to use: {p['description']}"
    return head + "\n\n" + str(p["content"])


def apply(agent_dir: Path, pid: str) -> str:
    p = next((x for x in load(agent_dir) if x["id"] == pid), None)
    if p is None:
        return f"No proposal {pid}."
    if p.get("status") != "pending":
        return f"Proposal {pid} was already {p.get('status')}."
    if p["kind"] == "memory":
        from .caps import memory as mem
        d = Path(agent_dir) / "memories"
        target = p.get("target", "memory")
        entries = mem.read_entries(d, target)
        content = str(p["content"]).strip()
        if content not in entries:
            if mem.used(entries + [content]) > mem.LIMITS[target]:
                return f"The {target} store is full; remove something first, then apply again."
            mem.write_entries(d, target, entries + [content])
        where = str(d / mem.FILES[target])
    else:
        d = Path(agent_dir) / "skills" / p["name"]
        f = d / "SKILL.md"
        body = str(p["content"]).strip()
        if p["kind"] == "patch_skill" and f.is_file():
            old = f.read_text(encoding="utf-8")
            m = re.match(r"^(---\r?\n.*?\r?\n---\r?\n)", old, re.S)
            f.with_suffix(".md.bak").write_text(old, encoding="utf-8")  # keep the previous version next to it
            # a proposal usually carries only the instructions: keep the skill's own frontmatter (name, description)
            new = body + "\n" if body.startswith("---") else (m.group(1) if m else "") + "\n" + body + "\n"
            f.write_text(new, encoding="utf-8")
        elif p["kind"] == "patch_skill":
            return f"Skill '{p['name']}' is not one of your own skills in {Path(agent_dir) / 'skills'}; copy it there first."
        else:
            if f.exists():
                return f"A skill named '{p['name']}' already exists; discard this proposal or rename the existing one."
            d.mkdir(parents=True, exist_ok=True)
            desc = str(p.get("description") or f"Procedure for {p['name']}").strip()[:1024]
            f.write_text(f"---\nname: {p['name']}\ndescription: {json.dumps(desc, ensure_ascii=False)}\n---\n\n{body}\n", encoding="utf-8")
        where = str(f)
    p.update(status="applied", applied=time.time())
    _save(agent_dir, p)
    return f"Applied {pid}: {where}"


def discard(agent_dir: Path, pid: str) -> str:
    p = next((x for x in load(agent_dir) if x["id"] == pid), None)
    if p is None:
        return f"No proposal {pid}."
    p["status"] = "discarded"
    _save(agent_dir, p)
    return f"Discarded {pid}."


def command(session: Any, args: str) -> str:
    word, _, rest = args.strip().partition(" ")
    agent = Path(session.agent_dir)
    if word == "run":
        return run(session)
    if word == "show" and rest:
        return show(agent, rest.strip())
    if word == "apply" and rest:
        out = apply(agent, rest.strip())
        session.load_resources()
        return out
    if word == "discard" and rest:
        return discard(agent, rest.strip())
    if word == "mine":
        ds = SyntheticDatasetBuilder(session=session).build_from_sessions(agent, skip=str(getattr(getattr(session, "sessions", None), "file", "") or ""))
        out_path = evo_dir(agent) / "synthetic_dataset.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(ds.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        return f"Mined {len(ds.all_examples)} examples (train={len(ds.train)}, val={len(ds.val)}, holdout={len(ds.holdout)}) -> {out_path}"
    if word == "gepa":
        parts = rest.strip().split()
        target = parts[0] if parts else ""
        rounds = 3
        for tok in parts[1:]:
            if tok.startswith("rounds="):
                try:
                    rounds = max(1, int(tok.split("=", 1)[1]))
                except ValueError:
                    pass
            elif tok.isdigit():
                rounds = max(1, int(tok))
        report = run_gepa_on_session(session, target_name=target or None, rounds=rounds)
        if isinstance(report, str):
            return report
        proposal = report.to_proposal()
        if proposal is not None:
            _save(agent, proposal)
        html_path = export_html_report(report, evo_dir(agent) / f"report-{report.run_id}.html")
        return (f"GEPA finished ({report.rounds} rounds) for '{report.target_name}': "
                f"holdout {report.baseline_holdout:.3f} -> {report.best_holdout:.3f} "
                f"(delta {report.holdout_delta:+.3f}); report={html_path}")
    if word == "report":
        latest = _load_latest_report(agent)
        if latest is None:
            return "No GEPA evolution report found. Run `/evolve gepa <skill>` first."
        out_path = Path(rest.strip()) if rest.strip() else evo_dir(agent) / f"report-{latest.run_id}.html"
        written = export_html_report(latest, out_path)
        return f"Evolution HTML report written: {written}"
    if word in ("", "list"):
        return format_list([p for p in load(agent) if p.get("status") == "pending"])
    return "Usage: /evolve [run | list | show <id> | apply <id> | discard <id> | mine | gepa <skill> [rounds=N] | report [path]]"


def cli(argv: List[str], agent_dir: Path) -> int:
    sub = argv[0] if argv else "list"
    if sub == "run":
        import os
        from .agent import AgentSession, SessionOptions
        from .modes import HeadlessUI
        s = AgentSession(SessionOptions(cwd=os.getcwd(), mode="print", no_session=True, no_extensions=True, no_mcp=True,
                                        agent_dir=str(agent_dir)), ui=HeadlessUI())
        s.start()
        print(run(s))
        return 0
    if sub == "list":
        print(format_list([p for p in load(agent_dir) if p.get("status") == "pending"]))
    elif sub == "show" and len(argv) > 1:
        print(show(agent_dir, argv[1]))
    elif sub == "apply" and len(argv) > 1:
        print(apply(agent_dir, argv[1]))
    elif sub == "discard" and len(argv) > 1:
        print(discard(agent_dir, argv[1]))
    elif sub == "mine":
        ds = SyntheticDatasetBuilder().build_from_sessions(agent_dir)
        out_path = evo_dir(agent_dir) / "synthetic_dataset.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(ds.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Mined {len(ds.all_examples)} examples -> {out_path}")
    elif sub == "gepa":
        import os
        from .agent import AgentSession, SessionOptions
        from .modes import HeadlessUI
        s = AgentSession(SessionOptions(cwd=os.getcwd(), mode="print", no_session=True, no_extensions=True, no_mcp=True,
                                        agent_dir=str(agent_dir)), ui=HeadlessUI())
        s.start()
        print(command(s, "gepa " + " ".join(argv[1:])))
    elif sub == "report":
        latest = _load_latest_report(agent_dir)
        if latest is None:
            print("No GEPA evolution report found.")
            return 1
        out_path = Path(argv[1]) if len(argv) > 1 else evo_dir(agent_dir) / f"report-{latest.run_id}.html"
        print(export_html_report(latest, out_path))
    else:
        print("usage: omni evolve run | list | show <id> | apply <id> | discard <id> | mine | gepa | report")
        return 2
    return 0


# ---------------------------------------------------------------------------
# GEPA-style Reflective Self-Evolution (Hermes Self-Evolution Parity)
# ---------------------------------------------------------------------------

_INLINE_SECRET_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"(?i:bearer\s+)[A-Za-z0-9._-]{16,}"
    r")"
)
_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.S)


def _redact_text(text: str, secrets: Sequence[Tuple[str, str]] = ()) -> Tuple[str, int]:
    """Redact known secrets via caps.output.redact plus common token patterns."""
    total = 0
    out = str(text or "")
    if secrets:
        try:
            from .caps.output import redact
            out, count = redact(out, list(secrets))
            total += count
        except Exception:
            for name, value in secrets:
                if value and value in out:
                    out = out.replace(value, f"<redacted:{name}>")
                    total += 1
    def _sub(match: re.Match) -> str:
        nonlocal total
        total += 1
        return "<redacted:secret>"
    out = _INLINE_SECRET_RE.sub(_sub, out)
    return out, total


@dataclass
class EvalExample:
    """Single prompt/outcome evaluation case for self-evolution."""
    id: str
    prompt: str
    expected: str = ""
    context: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    source: str = "golden"
    split: str = "train"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "prompt": self.prompt,
            "expected": self.expected,
            "context": self.context,
            "metadata": dict(self.metadata),
            "source": self.source,
            "split": self.split,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], default_source: str = "golden") -> "EvalExample":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:8]),
            prompt=str(data.get("prompt") or data.get("input") or ""),
            expected=str(data.get("expected") or data.get("reference") or data.get("output") or ""),
            context=str(data.get("context") or ""),
            metadata=dict(data.get("metadata") or {}),
            source=str(data.get("source") or default_source),
            split=str(data.get("split") or ""),
        )


@dataclass
class EvalDataset:
    """Train / validation / holdout dataset container."""
    train: List[EvalExample] = field(default_factory=list)
    val: List[EvalExample] = field(default_factory=list)
    holdout: List[EvalExample] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def all_examples(self) -> List[EvalExample]:
        return list(self.train) + list(self.val) + list(self.holdout)

    def summary(self) -> Dict[str, Any]:
        return {
            "total": len(self.all_examples),
            "train": len(self.train),
            "val": len(self.val),
            "holdout": len(self.holdout),
            **self.metadata,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "train": [e.to_dict() for e in self.train],
            "val": [e.to_dict() for e in self.val],
            "holdout": [e.to_dict() for e in self.holdout],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EvalDataset":
        return cls(
            train=[EvalExample.from_dict(x) for x in data.get("train") or []],
            val=[EvalExample.from_dict(x) for x in data.get("val") or []],
            holdout=[EvalExample.from_dict(x) for x in data.get("holdout") or []],
            metadata=dict(data.get("metadata") or {}),
        )


def _split_examples(
    examples: Sequence[EvalExample],
    ratios: Tuple[float, float, float] = (0.6, 0.2, 0.2),
    seed: int = 42,
) -> EvalDataset:
    """Partition examples into train/val/holdout honoring explicit `split` labels."""
    train: List[EvalExample] = []
    val: List[EvalExample] = []
    holdout: List[EvalExample] = []
    unassigned: List[EvalExample] = []
    for ex in examples:
        sp = (ex.split or "").strip().lower()
        if sp == "train":
            train.append(ex)
        elif sp in ("val", "validation", "dev"):
            val.append(EvalExample(**{**ex.to_dict(), "split": "val"}))
        elif sp in ("holdout", "test"):
            holdout.append(EvalExample(**{**ex.to_dict(), "split": "holdout"}))
        else:
            unassigned.append(ex)

    if unassigned:
        items = list(unassigned)
        rng = random.Random(seed)
        rng.shuffle(items)
        n = len(items)
        r_train, r_val, _r_hold = ratios
        if n == 1:
            n_train, n_val = 1, 0
        elif n == 2:
            n_train, n_val = 1, 1
        elif n == 3:
            n_train, n_val = 1, 1
        else:
            n_train = max(1, int(round(n * r_train)))
            n_val = max(1, int(round(n * r_val)))
            if n_train + n_val >= n:
                n_train = max(1, n - 2)
                n_val = 1
        for i, ex in enumerate(items):
            if i < n_train:
                split_name = "train"
                bucket = train
            elif i < n_train + n_val:
                split_name = "val"
                bucket = val
            else:
                split_name = "holdout"
                bucket = holdout
            bucket.append(EvalExample(**{**ex.to_dict(), "split": split_name}))

    return EvalDataset(train=train, val=val, holdout=holdout)


class GoldenDatasetLoader:
    """Loads curated golden evaluation suites from JSON, JSONL, or split directories."""

    def __init__(self, ratios: Tuple[float, float, float] = (0.6, 0.2, 0.2), seed: int = 42) -> None:
        self.ratios = ratios
        self.seed = seed

    def load(self, source: Path | str) -> EvalDataset:
        p = Path(source)
        if not p.exists():
            raise FileNotFoundError(f"Golden dataset path not found: {p}")

        if p.is_dir():
            split_files = {"train": "train", "val": "val", "validation": "val", "holdout": "holdout", "test": "holdout"}
            collected: List[EvalExample] = []
            for f in sorted(p.iterdir()):
                if not f.is_file() or f.suffix.lower() not in (".json", ".jsonl"):
                    continue
                stem = f.stem.lower()
                forced_split = split_files.get(stem, "")
                for ex in self._read_file(f):
                    if forced_split and not ex.split:
                        ex.split = forced_split
                    collected.append(ex)
            ds = _split_examples(collected, ratios=self.ratios, seed=self.seed)
            ds.metadata = {"source": str(p), "loader": "GoldenDatasetLoader"}
            return ds

        if p.suffix.lower() == ".json":
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and any(k in raw for k in ("train", "val", "holdout")):
                ds = EvalDataset.from_dict(raw)
                ds.metadata.setdefault("source", str(p))
                ds.metadata.setdefault("loader", "GoldenDatasetLoader")
                return ds
            items = raw if isinstance(raw, list) else raw.get("examples") or []
            examples = [EvalExample.from_dict(x, default_source="golden") for x in items if isinstance(x, dict)]
            ds = _split_examples(examples, ratios=self.ratios, seed=self.seed)
            ds.metadata = {"source": str(p), "loader": "GoldenDatasetLoader"}
            return ds

        examples = self._read_file(p)
        ds = _split_examples(examples, ratios=self.ratios, seed=self.seed)
        ds.metadata = {"source": str(p), "loader": "GoldenDatasetLoader"}
        return ds

    def _read_file(self, path: Path) -> List[EvalExample]:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            raw = json.loads(text)
            rows = raw if isinstance(raw, list) else raw.get("examples") or []
            return [EvalExample.from_dict(r, default_source="golden") for r in rows if isinstance(r, dict)]
        out: List[EvalExample] = []
        for idx, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            if not s:
                continue
            row = json.loads(s)
            if isinstance(row, dict):
                row.setdefault("id", f"{path.stem}-{idx}")
                out.append(EvalExample.from_dict(row, default_source="golden"))
        return out


class SyntheticDatasetBuilder:
    """Mines session JSONLs (with secret redaction) and optionally generates synthetic evals."""

    def __init__(
        self,
        session: Any = None,
        secrets: Optional[Sequence[Tuple[str, str]]] = None,
        ratios: Tuple[float, float, float] = (0.6, 0.2, 0.2),
        seed: int = 42,
    ) -> None:
        self.session = session
        self.secrets: List[Tuple[str, str]] = list(secrets or [])
        if not self.secrets and session is not None:
            try:
                from .caps.output import known_secrets
                self.secrets = known_secrets(session)
            except Exception:
                self.secrets = []
        self.ratios = ratios
        self.seed = seed

    def redact(self, text: str) -> Tuple[str, int]:
        return _redact_text(text, self.secrets)

    def _extract_from_jsonl(self, path: Path, max_per_file: int = 8) -> Tuple[List[EvalExample], int]:
        messages: List[Dict[str, Any]] = []
        redactions = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        entry = json.loads(s)
                    except ValueError:
                        continue
                    msg = entry.get("message") if entry.get("type") == "message" else entry
                    if not isinstance(msg, dict) or not msg.get("role"):
                        continue
                    messages.append(msg)
        except OSError:
            return [], 0

        examples: List[EvalExample] = []
        i = 0
        while i < len(messages) and len(examples) < max_per_file:
            m = messages[i]
            if m.get("role") == "user":
                user_raw = self._msg_text(m)
                assistant_parts: List[str] = []
                tools_used: List[str] = []
                had_error = False
                j = i + 1
                while j < len(messages) and messages[j].get("role") != "user":
                    nxt = messages[j]
                    role = nxt.get("role")
                    if role == "assistant":
                        txt = self._msg_text(nxt)
                        if txt:
                            assistant_parts.append(txt)
                        for blk in (nxt.get("content") if isinstance(nxt.get("content"), list) else []):
                            if isinstance(blk, dict) and blk.get("type") == "toolCall" and blk.get("name"):
                                tools_used.append(str(blk["name"]))
                    elif role == "toolResult" and nxt.get("isError"):
                        had_error = True
                    j += 1

                prompt_clean, c1 = self.redact(user_raw.strip())
                expected_clean, c2 = self.redact("\n".join(assistant_parts).strip())
                redactions += c1 + c2
                if prompt_clean:
                    ex_id = f"{path.stem}-{len(examples) + 1}"
                    examples.append(EvalExample(
                        id=ex_id,
                        prompt=prompt_clean[:2000],
                        expected=expected_clean[:2000],
                        context="",
                        metadata={
                            "session_file": path.name,
                            "tools": tools_used,
                            "had_error": had_error,
                            "redacted_count": c1 + c2,
                        },
                        source="session_mined",
                        split="",
                    ))
                i = j
            else:
                i += 1
        return examples, redactions

    @staticmethod
    def _msg_text(msg: Dict[str, Any]) -> str:
        c = msg.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = []
            for blk in c:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    parts.append(str(blk.get("text") or ""))
            return "\n".join(p for p in parts if p)
        return str(c or "")

    def build_from_sessions(
        self,
        agent_dir: Optional[Path] = None,
        session_files: Optional[Sequence[Path | str]] = None,
        skip: Optional[str] = None,
        max_examples: int = 50,
    ) -> EvalDataset:
        paths: List[Path] = []
        if session_files is not None:
            paths = [Path(p) for p in session_files]
        elif agent_dir is not None:
            try:
                from .session import SessionManager
                for info in SessionManager.list_all_sessions(Path(agent_dir)):
                    p = info.get("path")
                    if p:
                        paths.append(Path(p))
            except Exception:
                sessions_root = Path(agent_dir) / "sessions"
                if sessions_root.is_dir():
                    paths = sorted(sessions_root.rglob("*.jsonl"))

        all_examples: List[EvalExample] = []
        total_redacted = 0
        for p in paths:
            if skip and str(p) == str(skip):
                continue
            if not p.is_file():
                continue
            exs, r_count = self._extract_from_jsonl(p)
            total_redacted += r_count
            all_examples.extend(exs)
            if len(all_examples) >= max_examples:
                all_examples = all_examples[:max_examples]
                break

        ds = _split_examples(all_examples, ratios=self.ratios, seed=self.seed)
        ds.metadata = {
            "source": str(agent_dir or "session_files"),
            "builder": "SyntheticDatasetBuilder",
            "sessions_scanned": len(paths),
            "redacted_secrets": total_redacted,
        }
        return ds

    def generate_from_artifact(
        self,
        target_name: str,
        artifact_content: str,
        count: int = 4,
        llm_fn: Optional[Callable[[str], str]] = None,
    ) -> EvalDataset:
        """Synthesize train/val/holdout examples via LLM or deterministic fallback."""
        generated: List[EvalExample] = []
        prompt = (
            f"Generate {count} concise evaluation cases as JSON array of "
            f"{{\"prompt\": \"...\", \"expected\": \"...\"}} for artifact '{target_name}':\n\n"
            f"{artifact_content[:2000]}"
        )
        raw_text = ""
        if llm_fn is not None:
            raw_text = llm_fn(prompt)
        elif self.session is not None and getattr(self.session, "model", None) is not None:
            from .ai.stream import complete
            msg = complete(
                self.session.model,
                {
                    "systemPrompt": "Reply with JSON array only.",
                    "tools": [],
                    "messages": [{"role": "user", "content": prompt, "timestamp": int(time.time() * 1000)}],
                },
                {"apiKey": self.session.auth.get_api_key(self.session.model["provider"]), "maxTokens": 1500},
            )
            raw_text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")

        if raw_text:
            m = re.search(r"\[.*\]", raw_text, re.S)
            try:
                rows = json.loads(m.group(0)) if m else []
            except ValueError:
                rows = []
            for idx, r in enumerate(rows[:count], 1):
                if isinstance(r, dict) and r.get("prompt"):
                    p_clean, _ = self.redact(str(r["prompt"]))
                    e_clean, _ = self.redact(str(r.get("expected") or ""))
                    generated.append(EvalExample(
                        id=f"synth-{target_name}-{idx}",
                        prompt=p_clean,
                        expected=e_clean,
                        source="llm_synthetic",
                    ))

        if not generated:
            lines = [ln.strip("-*# \t") for ln in artifact_content.splitlines() if ln.strip() and not ln.strip().startswith("---")]
            keywords = lines[:max(3, min(count, len(lines)))] or [target_name]
            for idx in range(count):
                cue = keywords[idx % len(keywords)]
                generated.append(EvalExample(
                    id=f"synth-{target_name}-{idx + 1}",
                    prompt=f"Apply {target_name} workflow when handling: {cue[:140]}",
                    expected=cue[:300],
                    source="heuristic_synthetic",
                ))
        ds = _split_examples(generated, ratios=self.ratios, seed=self.seed)
        ds.metadata = {"builder": "SyntheticDatasetBuilder", "target": target_name}
        return ds


@dataclass
class FitnessScore:
    """Multi-dimensional rubric evaluation result."""
    total: float
    correctness: float
    procedure_following: float
    conciseness: float
    length_penalty: float = 0.0
    feedback: str = ""
    dimensions: Dict[str, float] = field(default_factory=dict)

    @property
    def pareto_vector(self) -> Tuple[float, float, float]:
        return (self.correctness, self.procedure_following, self.conciseness)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": round(self.total, 4),
            "correctness": round(self.correctness, 4),
            "procedure_following": round(self.procedure_following, 4),
            "conciseness": round(self.conciseness, 4),
            "length_penalty": round(self.length_penalty, 4),
            "feedback": self.feedback,
            "dimensions": dict(self.dimensions),
        }


class LLMJudge:
    """Multi-dimensional LLM rubric scorer with deterministic offline heuristic fallback."""

    JUDGE_PROMPT = (
        "Score the candidate output/artifact on three 0.0-1.0 criteria and return JSON only:\n"
        "{\"correctness\": float, \"procedure_following\": float, \"conciseness\": float, \"feedback\": str}"
    )

    def __init__(
        self,
        session: Any = None,
        judge_fn: Optional[Callable[[str], str]] = None,
        target_max_chars: int = 2400,
        length_penalty_weight: float = 0.15,
        weights: Tuple[float, float, float] = (0.50, 0.30, 0.20),
    ) -> None:
        self.session = session
        self.judge_fn = judge_fn
        self.target_max_chars = max(200, int(target_max_chars))
        self.length_penalty_weight = max(0.0, float(length_penalty_weight))
        self.weights = weights

    def compute_length_penalty(self, text: str) -> float:
        n = len(text or "")
        if n <= self.target_max_chars:
            return 0.0
        excess_ratio = min(2.0, (n - self.target_max_chars) / float(self.target_max_chars))
        return round(min(0.4, excess_ratio * self.length_penalty_weight), 4)

    def score(
        self,
        candidate_text: str,
        example: EvalExample,
        response_text: Optional[str] = None,
    ) -> FitnessScore:
        eval_text = response_text if response_text is not None else candidate_text
        raw_json: Optional[Dict[str, Any]] = None

        prompt = (
            f"TASK PROMPT:\n{example.prompt}\n\n"
            f"EXPECTED / REFERENCE:\n{example.expected or '(none)'}\n\n"
            f"CANDIDATE / OUTPUT:\n{eval_text}\n"
        )
        raw_reply = ""
        if self.judge_fn is not None:
            raw_reply = str(self.judge_fn(prompt) or "")
        elif self.session is not None and getattr(self.session, "model", None) is not None:
            try:
                from .ai.stream import complete
                msg = complete(
                    self.session.model,
                    {
                        "systemPrompt": self.JUDGE_PROMPT,
                        "tools": [],
                        "messages": [{"role": "user", "content": prompt, "timestamp": int(time.time() * 1000)}],
                    },
                    {"apiKey": self.session.auth.get_api_key(self.session.model["provider"]), "maxTokens": 600},
                )
                raw_reply = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")
            except Exception:
                raw_reply = ""

        if raw_reply:
            m = re.search(r"\{.*\}", raw_reply, re.S)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed, dict):
                        raw_json = parsed
                except ValueError:
                    raw_json = None

        if raw_json is not None and any(k in raw_json for k in ("correctness", "procedure_following", "conciseness")):
            correctness = self._clamp(raw_json.get("correctness", 0.5))
            procedure_following = self._clamp(raw_json.get("procedure_following", 0.5))
            conciseness = self._clamp(raw_json.get("conciseness", 0.5))
            feedback = str(raw_json.get("feedback") or "").strip()
        else:
            correctness, procedure_following, conciseness, feedback = self._heuristic_score(candidate_text, example, eval_text)

        length_penalty = self.compute_length_penalty(candidate_text)
        w_c, w_p, w_k = self.weights
        raw_total = (w_c * correctness) + (w_p * procedure_following) + (w_k * conciseness) - length_penalty
        total = round(max(0.0, min(1.0, raw_total)), 4)
        return FitnessScore(
            total=total,
            correctness=round(correctness, 4),
            procedure_following=round(procedure_following, 4),
            conciseness=round(conciseness, 4),
            length_penalty=round(length_penalty, 4),
            feedback=feedback,
            dimensions={
                "correctness": round(correctness, 4),
                "procedure_following": round(procedure_following, 4),
                "conciseness": round(conciseness, 4),
                "length_penalty": round(length_penalty, 4),
            },
        )

    def evaluate_dataset(
        self,
        candidate_text: str,
        examples: Sequence[EvalExample],
        runner_fn: Optional[Callable[[str, EvalExample], str]] = None,
    ) -> Tuple[List[FitnessScore], Dict[str, float]]:
        if not examples:
            return [], {"total": 0.0, "correctness": 0.0, "procedure_following": 0.0, "conciseness": 0.0, "length_penalty": 0.0}
        scores: List[FitnessScore] = []
        for ex in examples:
            resp = runner_fn(candidate_text, ex) if runner_fn is not None else None
            scores.append(self.score(candidate_text, ex, response_text=resp))
        n = float(len(scores))
        agg = {
            "total": round(sum(s.total for s in scores) / n, 4),
            "correctness": round(sum(s.correctness for s in scores) / n, 4),
            "procedure_following": round(sum(s.procedure_following for s in scores) / n, 4),
            "conciseness": round(sum(s.conciseness for s in scores) / n, 4),
            "length_penalty": round(sum(s.length_penalty for s in scores) / n, 4),
        }
        return scores, agg

    @staticmethod
    def _clamp(value: Any) -> float:
        try:
            f = float(value)
        except (TypeError, ValueError):
            return 0.5
        if math.isnan(f):
            return 0.5
        return max(0.0, min(1.0, f))

    def _heuristic_score(self, candidate_text: str, example: EvalExample, eval_text: str) -> Tuple[float, float, float, str]:
        ref_tokens = set(re.findall(r"[a-z0-9_/-]{3,}", (example.expected or example.prompt).lower()))
        cand_tokens = set(re.findall(r"[a-z0-9_/-]{3,}", eval_text.lower()))
        overlap = len(ref_tokens & cand_tokens) / float(len(ref_tokens)) if ref_tokens else 0.5
        correctness = min(1.0, 0.25 + 0.75 * overlap)

        has_steps = bool(re.search(r"(?:^|\n)\s*(?:[-*]|\d+\.)\s+", candidate_text))
        has_cmd_or_verify = bool(re.search(r"`[^`]+`|verify|check|test|step|command", candidate_text, re.I))
        procedure_following = 0.35 + (0.35 if has_steps else 0.0) + (0.30 if has_cmd_or_verify else 0.0)

        length = len(eval_text)
        if length == 0:
            conciseness = 0.0
        elif length <= self.target_max_chars:
            conciseness = max(0.4, 1.0 - (length / float(self.target_max_chars * 2.5)))
        else:
            conciseness = max(0.1, 0.5 - ((length - self.target_max_chars) / float(self.target_max_chars * 2.0)))

        notes = []
        if overlap < 0.5:
            missing = sorted(ref_tokens - cand_tokens)[:4]
            notes.append(f"Include missing concepts: {', '.join(missing)}")
        if not has_steps:
            notes.append("Use concrete numbered/bulleted steps.")
        if not has_cmd_or_verify:
            notes.append("Add explicit verification checks/commands.")
        return correctness, min(1.0, procedure_following), min(1.0, conciseness), " ".join(notes) or "Strong alignment."


@dataclass
class ConstraintResult:
    """Outcome of ConstraintValidator checks on an evolved candidate."""
    passed: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    checks: Dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "checks": dict(self.checks),
        }


class ConstraintValidator:
    """Enforces schema, syntax, secret hygiene, size bounds, and optional test gates."""

    def __init__(
        self,
        min_chars: int = 10,
        max_chars: int = 20_000,
        max_growth_ratio: float = 4.0,
        require_frontmatter: bool = False,
        secrets: Sequence[Tuple[str, str]] = (),
        test_cmd: Optional[Sequence[str]] = None,
        test_cwd: Optional[Path | str] = None,
        test_timeout: int = 60,
    ) -> None:
        self.min_chars = int(min_chars)
        self.max_chars = int(max_chars)
        self.max_growth_ratio = float(max_growth_ratio)
        self.require_frontmatter = bool(require_frontmatter)
        self.secrets = list(secrets)
        self.test_cmd = list(test_cmd) if test_cmd else None
        self.test_cwd = str(test_cwd) if test_cwd else None
        self.test_timeout = int(test_timeout)

    def validate(
        self,
        candidate: str,
        baseline: Optional[str] = None,
        kind: str = "skill",
        run_tests: bool = True,
    ) -> ConstraintResult:
        errors: List[str] = []
        warnings: List[str] = []
        checks: Dict[str, bool] = {}

        text = str(candidate or "")
        stripped = text.strip()
        checks["non_empty"] = bool(stripped)
        if not stripped:
            errors.append("Candidate content is empty.")

        checks["size_bounds"] = (len(stripped) >= self.min_chars and len(text) <= self.max_chars)
        if len(stripped) < self.min_chars:
            errors.append(f"Candidate shorter than min_chars ({len(stripped)} < {self.min_chars}).")
        if len(text) > self.max_chars:
            errors.append(f"Candidate exceeds max_chars ({len(text)} > {self.max_chars}).")

        if baseline and len(baseline.strip()) > 0 and self.max_growth_ratio > 0:
            ratio = len(text) / float(len(baseline))
            ok_growth = ratio <= self.max_growth_ratio
            checks["growth_ratio"] = ok_growth
            if not ok_growth:
                errors.append(f"Candidate grew {ratio:.2f}x over baseline (limit {self.max_growth_ratio:.2f}x).")

        # Secret hygiene
        _, leak_count = _redact_text(text, self.secrets)
        checks["no_secrets"] = leak_count == 0
        if leak_count > 0:
            errors.append(f"Detected {leak_count} potential unredacted secret(s).")

        # Kind-specific schema / syntax validation
        k = (kind or "text").lower()
        if k == "json":
            try:
                json.loads(text)
                checks["json_syntax"] = True
            except ValueError as exc:
                checks["json_syntax"] = False
                errors.append(f"Invalid JSON syntax: {exc}")
        elif k == "python":
            try:
                ast.parse(text)
                checks["python_syntax"] = True
            except SyntaxError as exc:
                checks["python_syntax"] = False
                errors.append(f"Invalid Python syntax at line {exc.lineno}: {exc.msg}")
        elif k == "skill":
            fm_match = _FRONTMATTER_RE.match(text)
            if fm_match:
                fm_text, body = fm_match.group(1), fm_match.group(2)
                name_m = re.search(r"^name:\s*(.+)$", fm_text, re.M)
                desc_m = re.search(r"^description:\s*(.+)$", fm_text, re.M)
                if name_m:
                    sname = name_m.group(1).strip().strip('"\'')
                    ok_name = bool(_NAME_RE.match(sname)) and len(sname) <= 64
                    checks["skill_name"] = ok_name
                    if not ok_name:
                        errors.append(f"Invalid skill frontmatter name: '{sname}'.")
                if not desc_m or not desc_m.group(1).strip():
                    checks["skill_description"] = False
                    errors.append("Skill frontmatter missing description.")
                else:
                    checks["skill_description"] = True
                if not body.strip():
                    checks["skill_body"] = False
                    errors.append("Skill markdown body is empty.")
                else:
                    checks["skill_body"] = True
            elif self.require_frontmatter:
                checks["skill_frontmatter"] = False
                errors.append("Missing required YAML frontmatter (---).")

            fence_count = len(re.findall(r"(?m)^```", text))
            balanced_fences = (fence_count % 2 == 0)
            checks["balanced_fences"] = balanced_fences
            if not balanced_fences:
                errors.append("Unclosed markdown code fence (```).")

        # Optional subprocess pytest/unittest gate
        if run_tests and self.test_cmd and not errors:
            try:
                proc = subprocess.run(
                    self.test_cmd,
                    cwd=self.test_cwd,
                    capture_output=True,
                    text=True,
                    timeout=self.test_timeout,
                )
                checks["test_gate"] = proc.returncode == 0
                if proc.returncode != 0:
                    tail = (proc.stdout or "")[-400:] + (proc.stderr or "")[-400:]
                    errors.append(f"Test gate failed (rc={proc.returncode}): {tail.strip()}")
            except subprocess.TimeoutExpired:
                checks["test_gate"] = False
                errors.append(f"Test gate timed out after {self.test_timeout}s.")
            except OSError as exc:
                checks["test_gate"] = False
                errors.append(f"Test gate execution error: {exc}")

        return ConstraintResult(passed=not errors, errors=errors, warnings=warnings, checks=checks)


@dataclass
class Candidate:
    """A candidate evolved artifact tracked in the Pareto archive."""
    id: str
    generation: int
    parent_id: Optional[str]
    content: str
    train_metrics: Dict[str, float] = field(default_factory=dict)
    val_metrics: Dict[str, float] = field(default_factory=dict)
    holdout_metrics: Dict[str, float] = field(default_factory=dict)
    feedback: List[str] = field(default_factory=list)
    mutation_notes: str = ""
    constraint_result: Optional[ConstraintResult] = None
    pareto_optimal: bool = False

    @property
    def train_score(self) -> float:
        return float(self.train_metrics.get("total", 0.0))

    @property
    def val_score(self) -> float:
        return float(self.val_metrics.get("total", 0.0))

    @property
    def holdout_score(self) -> float:
        return float(self.holdout_metrics.get("total", 0.0))

    @property
    def pareto_objectives(self) -> Tuple[float, float, float]:
        metrics = self.val_metrics or self.train_metrics
        return (
            float(metrics.get("correctness", 0.0)),
            float(metrics.get("procedure_following", 0.0)),
            float(metrics.get("conciseness", 0.0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "generation": self.generation,
            "parent_id": self.parent_id,
            "content": self.content,
            "train_metrics": dict(self.train_metrics),
            "val_metrics": dict(self.val_metrics),
            "holdout_metrics": dict(self.holdout_metrics),
            "feedback": list(self.feedback),
            "mutation_notes": self.mutation_notes,
            "constraint_result": self.constraint_result.to_dict() if self.constraint_result else None,
            "pareto_optimal": self.pareto_optimal,
        }


def _dominates(a: Candidate, b: Candidate) -> bool:
    va = a.pareto_objectives
    vb = b.pareto_objectives
    return all(x >= y for x, y in zip(va, vb)) and any(x > y for x, y in zip(va, vb))


def compute_pareto_frontier(candidates: Sequence[Candidate]) -> List[Candidate]:
    """Return non-dominated candidates across (correctness, procedure_following, conciseness)."""
    frontier: List[Candidate] = []
    for c in candidates:
        c.pareto_optimal = False
    for c in candidates:
        dominated = any(_dominates(other, c) for other in candidates if other is not c)
        if not dominated:
            c.pareto_optimal = True
            frontier.append(c)
    frontier.sort(key=lambda c: c.val_score or c.train_score, reverse=True)
    return frontier


@dataclass
class EvolutionReport:
    """Complete result of an iterative GEPA self-evolution run."""
    run_id: str
    target_name: str
    artifact_kind: str
    rounds: int
    baseline_candidate: Candidate
    best_candidate: Candidate
    pareto_frontier: List[Candidate]
    all_candidates: List[Candidate]
    rejected_candidates: List[Dict[str, Any]]
    round_history: List[Dict[str, Any]]
    baseline_holdout: float
    best_holdout: float
    holdout_delta: float
    holdout_dimension_deltas: Dict[str, float]
    dataset_summary: Dict[str, Any]
    created_at: float = field(default_factory=time.time)

    @property
    def improved(self) -> bool:
        return self.holdout_delta > 0.0 and self.best_candidate.id != self.baseline_candidate.id

    def to_proposal(self) -> Optional[Dict[str, Any]]:
        if self.best_candidate.content.strip() == self.baseline_candidate.content.strip():
            return None
        kind = "patch_skill" if self.artifact_kind == "skill" else self.artifact_kind
        if kind not in ("new_skill", "patch_skill", "memory"):
            kind = "patch_skill"
        name = self.target_name.strip().lower() if _NAME_RE.match(self.target_name.strip().lower()) else "evolved-skill"
        return {
            "id": self.run_id,
            "kind": kind,
            "name": name,
            "content": self.best_candidate.content,
            "reason": (
                f"GEPA {self.rounds}-round evolution improved holdout score "
                f"{self.baseline_holdout:.3f} -> {self.best_holdout:.3f} ({self.holdout_delta:+.3f})"
            ),
            "status": "pending",
            "created": self.created_at,
            "gepa_metrics": {
                "baseline_holdout": self.baseline_holdout,
                "best_holdout": self.best_holdout,
                "holdout_delta": self.holdout_delta,
                "pareto_size": len(self.pareto_frontier),
            },
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "target_name": self.target_name,
            "artifact_kind": self.artifact_kind,
            "rounds": self.rounds,
            "baseline_candidate": self.baseline_candidate.to_dict(),
            "best_candidate": self.best_candidate.to_dict(),
            "pareto_frontier": [c.to_dict() for c in self.pareto_frontier],
            "all_candidates": [c.to_dict() for c in self.all_candidates],
            "rejected_candidates": list(self.rejected_candidates),
            "round_history": list(self.round_history),
            "baseline_holdout": self.baseline_holdout,
            "best_holdout": self.best_holdout,
            "holdout_delta": self.holdout_delta,
            "holdout_dimension_deltas": dict(self.holdout_dimension_deltas),
            "dataset_summary": dict(self.dataset_summary),
            "created_at": self.created_at,
        }


class GEPAOptimizer:
    """Reflective iterative Genetic-Pareto self-evolution optimizer."""

    def __init__(
        self,
        judge: Optional[LLMJudge] = None,
        validator: Optional[ConstraintValidator] = None,
        mutator_fn: Optional[Callable[[str, str, Dict[str, Any]], str]] = None,
        runner_fn: Optional[Callable[[str, EvalExample], str]] = None,
        session: Any = None,
        seed: int = 42,
    ) -> None:
        self.session = session
        self.judge = judge or LLMJudge(session=session)
        self.validator = validator or ConstraintValidator()
        self.mutator_fn = mutator_fn
        self.runner_fn = runner_fn
        self.rng = random.Random(seed)

    def _mutate(
        self,
        parent: Candidate,
        reflection_items: Sequence[str],
        examples: Sequence[EvalExample],
        generation: int,
    ) -> str:
        context = {
            "generation": generation,
            "parent_id": parent.id,
            "val_metrics": dict(parent.val_metrics),
            "train_metrics": dict(parent.train_metrics),
            "feedback": list(reflection_items),
            "example_prompts": [e.prompt for e in examples[:4]],
        }
        reflection_prompt = (
            f"Improve this artifact (generation {generation}) based on failure feedback.\n"
            f"FEEDBACK:\n" + "\n".join(f"- {fb}" for fb in reflection_items if fb) + "\n\n"
            f"EXAMPLES:\n" + "\n".join(f"- Prompt: {e.prompt[:200]} | Expected: {e.expected[:200]}" for e in examples[:3]) + "\n\n"
            f"CURRENT ARTIFACT:\n{parent.content}\n\n"
            "Return ONLY the improved artifact content."
        )
        if self.mutator_fn is not None:
            return str(self.mutator_fn(parent.content, reflection_prompt, context) or "")
        if self.session is not None and getattr(self.session, "model", None) is not None:
            from .ai.stream import complete
            msg = complete(
                self.session.model,
                {
                    "systemPrompt": "You are a precise skill/prompt optimizer. Return ONLY the improved artifact text.",
                    "tools": [],
                    "messages": [{"role": "user", "content": reflection_prompt, "timestamp": int(time.time() * 1000)}],
                },
                {"apiKey": self.session.auth.get_api_key(self.session.model["provider"]), "maxTokens": 3000},
            )
            reply = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text").strip()
            if reply:
                return reply
        # Deterministic reflective fallback mutation when offline with no mutator_fn
        missing_tips = [fb for fb in reflection_items if fb]
        addition = "\n- Verification: Confirm expected outputs and error handling."
        if missing_tips:
            addition = f"\n- Guidance: {missing_tips[0][:180]}"
        return parent.content.rstrip() + addition + "\n"

    def evolve(
        self,
        target_name: str,
        initial_content: str,
        dataset: EvalDataset,
        artifact_kind: str = "skill",
        rounds: int = 3,
        population_size: int = 2,
    ) -> EvolutionReport:
        rounds = max(1, int(rounds))
        population_size = max(1, int(population_size))
        train_set = dataset.train or dataset.val or dataset.holdout
        val_set = dataset.val or dataset.train or dataset.holdout
        holdout_set = dataset.holdout or dataset.val or dataset.train

        base_constraint = self.validator.validate(initial_content, baseline=initial_content, kind=artifact_kind, run_tests=True)
        train_scores, train_agg = self.judge.evaluate_dataset(initial_content, train_set, runner_fn=self.runner_fn)
        _, val_agg = self.judge.evaluate_dataset(initial_content, val_set, runner_fn=self.runner_fn)

        baseline = Candidate(
            id="cand-0",
            generation=0,
            parent_id=None,
            content=initial_content,
            train_metrics=train_agg,
            val_metrics=val_agg,
            feedback=[s.feedback for s in train_scores if s.feedback],
            mutation_notes="Initial baseline",
            constraint_result=base_constraint,
        )
        archive: List[Candidate] = [baseline]
        rejected: List[Dict[str, Any]] = []
        round_history: List[Dict[str, Any]] = [{
            "round": 0,
            "best_val": baseline.val_score,
            "pareto_size": 1,
            "accepted": 1,
            "rejected": 0,
        }]
        frontier = compute_pareto_frontier(archive)
        cand_seq = 1

        for r in range(1, rounds + 1):
            accepted_in_round = 0
            rejected_in_round = 0
            parents = list(frontier) if frontier else [baseline]
            for child_idx in range(population_size):
                parent = parents[child_idx % len(parents)] if child_idx < len(parents) else self.rng.choice(parents)
                reflection_items = parent.feedback or [f"Improve {target_name} for validation accuracy and procedure adherence."]
                mutated = self._mutate(parent, reflection_items, train_set, generation=r)
                if not mutated or mutated.strip() == parent.content.strip():
                    rejected_in_round += 1
                    rejected.append({"round": r, "parent_id": parent.id, "errors": ["No-op or empty mutation"]})
                    continue

                c_res = self.validator.validate(mutated, baseline=initial_content, kind=artifact_kind, run_tests=True)
                if not c_res.passed:
                    rejected_in_round += 1
                    rejected.append({"round": r, "parent_id": parent.id, "errors": c_res.errors})
                    continue

                c_train_scores, c_train_agg = self.judge.evaluate_dataset(mutated, train_set, runner_fn=self.runner_fn)
                _, c_val_agg = self.judge.evaluate_dataset(mutated, val_set, runner_fn=self.runner_fn)
                cand = Candidate(
                    id=f"cand-{cand_seq}",
                    generation=r,
                    parent_id=parent.id,
                    content=mutated,
                    train_metrics=c_train_agg,
                    val_metrics=c_val_agg,
                    feedback=[s.feedback for s in c_train_scores if s.feedback],
                    mutation_notes=f"Mutated from {parent.id} in round {r}",
                    constraint_result=c_res,
                )
                cand_seq += 1
                archive.append(cand)
                accepted_in_round += 1

            frontier = compute_pareto_frontier(archive)
            best_so_far = max(archive, key=lambda c: (c.val_score, c.generation == 0))
            round_history.append({
                "round": r,
                "best_val": best_so_far.val_score,
                "pareto_size": len(frontier),
                "accepted": accepted_in_round,
                "rejected": rejected_in_round,
            })

        best = max(frontier or archive, key=lambda c: (c.val_score, -c.generation))
        if baseline.val_score >= best.val_score and baseline in (frontier or archive):
            best = baseline

        # Holdout benchmark comparison
        _, base_holdout_agg = self.judge.evaluate_dataset(baseline.content, holdout_set, runner_fn=self.runner_fn)
        baseline.holdout_metrics = base_holdout_agg
        if best is baseline:
            best_holdout_agg = dict(base_holdout_agg)
        else:
            _, best_holdout_agg = self.judge.evaluate_dataset(best.content, holdout_set, runner_fn=self.runner_fn)
            best.holdout_metrics = best_holdout_agg

        dim_deltas = {
            dim: round(float(best_holdout_agg.get(dim, 0.0)) - float(base_holdout_agg.get(dim, 0.0)), 4)
            for dim in ("total", "correctness", "procedure_following", "conciseness", "length_penalty")
        }

        return EvolutionReport(
            run_id=uuid.uuid4().hex[:8],
            target_name=target_name,
            artifact_kind=artifact_kind,
            rounds=rounds,
            baseline_candidate=baseline,
            best_candidate=best,
            pareto_frontier=frontier,
            all_candidates=archive,
            rejected_candidates=rejected,
            round_history=round_history,
            baseline_holdout=float(base_holdout_agg.get("total", 0.0)),
            best_holdout=float(best_holdout_agg.get("total", 0.0)),
            holdout_delta=dim_deltas["total"],
            holdout_dimension_deltas=dim_deltas,
            dataset_summary=dataset.summary(),
        )


def evolve_gepa(
    target_name: str,
    initial_content: str,
    dataset: EvalDataset,
    artifact_kind: str = "skill",
    rounds: int = 3,
    population_size: int = 2,
    judge: Optional[LLMJudge] = None,
    validator: Optional[ConstraintValidator] = None,
    mutator_fn: Optional[Callable[[str, str, Dict[str, Any]], str]] = None,
    runner_fn: Optional[Callable[[str, EvalExample], str]] = None,
    session: Any = None,
    seed: int = 42,
) -> EvolutionReport:
    """Convenience entry point for iterative GEPA reflective evolution."""
    opt = GEPAOptimizer(
        judge=judge,
        validator=validator,
        mutator_fn=mutator_fn,
        runner_fn=runner_fn,
        session=session,
        seed=seed,
    )
    return opt.evolve(
        target_name=target_name,
        initial_content=initial_content,
        dataset=dataset,
        artifact_kind=artifact_kind,
        rounds=rounds,
        population_size=population_size,
    )


def render_html_report(report: EvolutionReport) -> str:
    """Render a self-contained single-file HTML5 GEPA evolution report."""
    esc = html.escape
    diff_lines = list(difflib.unified_diff(
        report.baseline_candidate.content.splitlines(),
        report.best_candidate.content.splitlines(),
        fromfile=f"{report.target_name} (baseline)",
        tofile=f"{report.target_name} (evolved {report.best_candidate.id})",
        lineterm="",
    ))
    diff_html = esc("\n".join(diff_lines) or "(no content changes)")

    # Build inline SVG convergence polyline across rounds
    pts = []
    w, h, pad = 520, 140, 20
    hist = report.round_history or [{"round": 0, "best_val": report.baseline_holdout}]
    max_r = max(1, len(hist) - 1)
    for idx, row in enumerate(hist):
        x = pad + (idx / float(max_r)) * (w - 2 * pad)
        val = max(0.0, min(1.0, float(row.get("best_val", 0.0))))
        y = (h - pad) - val * (h - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    polyline = " ".join(pts)

    pareto_rows = []
    for c in report.all_candidates:
        m = c.val_metrics or c.train_metrics
        badge = "<span class='badge ok'>Pareto</span>" if c.pareto_optimal else ""
        best_badge = "<span class='badge best'>Selected</span>" if c.id == report.best_candidate.id else ""
        pareto_rows.append(
            f"<tr><td>{esc(c.id)} {badge} {best_badge}</td>"
            f"<td>{c.generation}</td>"
            f"<td>{c.val_score:.4f}</td>"
            f"<td>{float(m.get('correctness', 0.0)):.3f}</td>"
            f"<td>{float(m.get('procedure_following', 0.0)):.3f}</td>"
            f"<td>{float(m.get('conciseness', 0.0)):.3f}</td>"
            f"<td>{esc(c.mutation_notes)}</td></tr>"
        )

    rej_rows = "".join(
        f"<li>Round {int(r.get('round', 0))} (parent {esc(str(r.get('parent_id', '?')))}): "
        f"{esc('; '.join(r.get('errors') or []))}</li>"
        for r in report.rejected_candidates
    ) or "<li>None</li>"

    delta_cls = "pos" if report.holdout_delta >= 0 else "neg"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>GEPA Evolution Report — {esc(report.target_name)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px auto; max-width: 980px; line-height: 1.5; }}
  h1, h2 {{ color: #f8fafc; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin: 16px 0; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 14px; }}
  .label {{ color: #94a3b8; font-size: 12px; text-transform: uppercase; }}
  .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
  .pos {{ color: #34d399; }} .neg {{ color: #f87171; }}
  table {{ width: 100%; border-collapse: collapse; margin: 12px 0; background: #1e293b; border-radius: 8px; overflow: hidden; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #334155; text-align: left; font-size: 13px; }}
  th {{ background: #0b1220; color: #cbd5e1; }}
  pre {{ background: #020617; border: 1px solid #334155; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; }}
  .badge {{ padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 600; }}
  .badge.ok {{ background: #065f46; color: #6ee7b7; }}
  .badge.best {{ background: #1d4ed8; color: #bfdbfe; }}
  svg {{ background: #0b1220; border: 1px solid #334155; border-radius: 8px; }}
</style>
</head>
<body>
  <h1>GEPA Evolution Report: {esc(report.target_name)}</h1>
  <p>Run ID: <code>{esc(report.run_id)}</code> · Kind: <code>{esc(report.artifact_kind)}</code> · Rounds: {report.rounds}</p>
  <div class="grid">
    <div class="card"><div class="label">Baseline Holdout</div><div class="val">{report.baseline_holdout:.3f}</div></div>
    <div class="card"><div class="label">Best Holdout</div><div class="val">{report.best_holdout:.3f}</div></div>
    <div class="card"><div class="label">Holdout Delta</div><div class="val {delta_cls}">{report.holdout_delta:+.3f}</div></div>
    <div class="card"><div class="label">Pareto Frontier</div><div class="val">{len(report.pareto_frontier)}</div></div>
    <div class="card"><div class="label">Dataset Splits</div><div class="val">{report.dataset_summary.get('train', 0)}/{report.dataset_summary.get('val', 0)}/{report.dataset_summary.get('holdout', 0)}</div></div>
  </div>
  <h2>Validation Score Convergence</h2>
  <svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">
    <polyline fill="none" stroke="#38bdf8" stroke-width="3" points="{polyline}" />
  </svg>
  <h2>Candidate Archive &amp; Pareto Frontier</h2>
  <table>
    <thead><tr><th>Candidate</th><th>Gen</th><th>Val Score</th><th>Correctness</th><th>Procedure</th><th>Conciseness</th><th>Notes</th></tr></thead>
    <tbody>{''.join(pareto_rows)}</tbody>
  </table>
  <h2>Baseline vs Best Unified Diff</h2>
  <pre>{diff_html}</pre>
  <h2>Constraint-Rejected Mutations</h2>
  <ul>{rej_rows}</ul>
</body>
</html>"""


def export_html_report(report: EvolutionReport, out_path: Path | str) -> Path:
    """Write self-contained HTML report and sibling JSON snapshot."""
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_html_report(report), encoding="utf-8")
    snap = p.with_suffix(".json")
    try:
        snap.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return p


def _load_latest_report(agent_dir: Path) -> Optional[EvolutionReport]:
    d = evo_dir(agent_dir)
    if not d.is_dir():
        return None
    files = sorted(d.glob("report-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files:
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or "baseline_candidate" not in raw:
            continue
        def _mk_c(cd: Dict[str, Any]) -> Candidate:
            cr = cd.get("constraint_result")
            return Candidate(
                id=str(cd.get("id", "cand-0")),
                generation=int(cd.get("generation", 0)),
                parent_id=cd.get("parent_id"),
                content=str(cd.get("content", "")),
                train_metrics=dict(cd.get("train_metrics") or {}),
                val_metrics=dict(cd.get("val_metrics") or {}),
                holdout_metrics=dict(cd.get("holdout_metrics") or {}),
                feedback=list(cd.get("feedback") or []),
                mutation_notes=str(cd.get("mutation_notes") or ""),
                constraint_result=ConstraintResult(**cr) if isinstance(cr, dict) else None,
                pareto_optimal=bool(cd.get("pareto_optimal")),
            )
        return EvolutionReport(
            run_id=str(raw.get("run_id", "report")),
            target_name=str(raw.get("target_name", "skill")),
            artifact_kind=str(raw.get("artifact_kind", "skill")),
            rounds=int(raw.get("rounds", 1)),
            baseline_candidate=_mk_c(raw["baseline_candidate"]),
            best_candidate=_mk_c(raw["best_candidate"]),
            pareto_frontier=[_mk_c(x) for x in raw.get("pareto_frontier") or []],
            all_candidates=[_mk_c(x) for x in raw.get("all_candidates") or []],
            rejected_candidates=list(raw.get("rejected_candidates") or []),
            round_history=list(raw.get("round_history") or []),
            baseline_holdout=float(raw.get("baseline_holdout", 0.0)),
            best_holdout=float(raw.get("best_holdout", 0.0)),
            holdout_delta=float(raw.get("holdout_delta", 0.0)),
            holdout_dimension_deltas=dict(raw.get("holdout_dimension_deltas") or {}),
            dataset_summary=dict(raw.get("dataset_summary") or {}),
            created_at=float(raw.get("created_at", time.time())),
        )
    return None


def run_gepa_on_session(session: Any, target_name: Optional[str] = None, rounds: int = 3) -> Any:
    """Run GEPA optimization for an existing skill in `session`."""
    skills = list(getattr(session, "skills", None) or [])
    if not skills:
        return "No skills available in this session to evolve."
    skill = None
    if target_name:
        skill = next((k for k in skills if k.name == target_name), None)
        if skill is None:
            return f"Skill '{target_name}' not found."
    else:
        skill = skills[0]
    try:
        initial_content = Path(skill.file_path).read_text(encoding="utf-8")
    except OSError:
        initial_content = getattr(skill, "description", "") or skill.name

    builder = SyntheticDatasetBuilder(session=session)
    ds = builder.build_from_sessions(Path(session.agent_dir), skip=str(getattr(getattr(session, "sessions", None), "file", "") or ""))
    if not ds.all_examples:
        ds = builder.generate_from_artifact(skill.name, initial_content, count=4)
    return evolve_gepa(
        target_name=skill.name,
        initial_content=initial_content,
        dataset=ds,
        artifact_kind="skill",
        rounds=rounds,
        session=session,
    )

