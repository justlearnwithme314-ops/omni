"""Usage & local Langfuse-style observability dashboard (`omni usage`, `/usage`).

Reads local files only (`<agent-dir>/traces/*.jsonl`, `<agent-dir>/prompts_registry.sqlite`,
`<agent-dir>/evals/*.json`, `<agent-dir>/datasets/`):
    omni usage                    last 7 days summary in text
    omni usage --days 30
    omni usage --html report.html interactive zero-dependency HTML observability & eval dashboard
"""
from __future__ import annotations

import contextlib
import html
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


def load_traces(agent_dir: Path, days: float = 7.0, now: Optional[float] = None) -> Dict[str, List[Dict[str, Any]]]:
    now = time.time() if now is None else now
    since = now - days * 86400
    traces, scores = [], []
    d = Path(agent_dir) / "traces"
    for f in sorted(d.glob("*.jsonl")) if d.is_dir() else []:
        try:
            if f.stat().st_mtime < since:
                continue
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") == "score":
                    if o.get("at", 0) >= since:
                        scores.append(o)
                elif isinstance(o.get("observations"), list) and o.get("start", 0) >= since:
                    traces.append(o)
        except OSError:
            continue
    return {"traces": traces, "scores": scores}


def _load_prompts_snapshot(agent_dir: Path) -> List[Dict[str, Any]]:
    db = Path(agent_dir) / "prompts_registry.sqlite"
    if not db.is_file():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM prompts ORDER BY name ASC, version DESC").fetchall()
        lbls = conn.execute("SELECT name, label, version FROM prompt_labels").fetchall()
        prots = conn.execute("SELECT name, label FROM protected_labels").fetchall()
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    label_map: Dict[Tuple[str, int], List[str]] = {}
    for lr in lbls:
        label_map.setdefault((lr["name"], int(lr["version"])), []).append(lr["label"])
    prot_map: Dict[str, List[str]] = {}
    for pr in prots:
        prot_map.setdefault(pr["name"], []).append(pr["label"])

    grouped: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        name = r["name"]
        ver = int(r["version"])
        entry = grouped.setdefault(name, {
            "name": name,
            "type": r["type"],
            "tags": json.loads(r["tags_json"] or "[]"),
            "protected_labels": sorted(prot_map.get(name, [])),
            "versions": [],
        })
        entry["versions"].append({
            "version": ver,
            "type": r["type"],
            "prompt": json.loads(r["prompt_json"]),
            "config": json.loads(r["config_json"] or "{}"),
            "labels": sorted(label_map.get((name, ver), [])),
            "commit_message": r["commit_message"] or "",
            "created_at": float(r["created_at"] or 0),
        })
    return list(grouped.values())


def _load_eval_runs(agent_dir: Path, limit: int = 30) -> List[Dict[str, Any]]:
    d = Path(agent_dir) / "evals"
    if not d.is_dir():
        return []
    runs: List[Dict[str, Any]] = []
    for f in sorted(d.glob("*.json"), reverse=True)[:limit]:
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("variants"), list):
            obj = dict(obj)
            obj.setdefault("file", str(f))
            obj.setdefault("run_id", f.stem)
            runs.append(obj)
    return runs


def _is_tool_obs(o: Dict[str, Any]) -> bool:
    otype = str(o.get("obsType") or "").upper()
    if otype == "TOOL":
        return True
    name = str(o.get("name") or "")
    if name.startswith("tool:"):
        return True
    return o.get("type") == "span" and otype not in ("AGENT", "EVALUATOR", "GUARDRAIL", "EVENT")


def summarize(agent_dir: Path, days: float = 7.0, now: Optional[float] = None) -> Dict[str, Any]:
    data = load_traces(agent_dir, days, now)
    by_day: Dict[str, Dict[str, float]] = {}
    by_model: Dict[str, Dict[str, float]] = {}
    by_tool: Dict[str, Dict[str, float]] = {}
    total: Dict[str, Any] = {
        "runs": 0,
        "input": 0,
        "output": 0,
        "cached": 0,
        "cache_write": 0,
        "reasoning": 0,
        "cost": 0.0,
        "seconds": 0.0,
        "errors": 0,
    }

    scores_by_trace: Dict[str, List[Dict[str, Any]]] = {}
    scores_by_session: Dict[str, List[Dict[str, Any]]] = {}
    for sc in data["scores"]:
        if sc.get("traceId"):
            scores_by_trace.setdefault(sc["traceId"], []).append(sc)
        elif sc.get("sessionId"):
            scores_by_session.setdefault(sc["sessionId"], []).append(sc)

    sessions_map: Dict[str, Dict[str, Any]] = {}
    enriched_traces: List[Dict[str, Any]] = []

    for tr in data["traces"]:
        start = float(tr.get("start") or 0.0)
        end = float(tr.get("end") or start)
        dur_tr = max(0.0, end - start)
        day = time.strftime("%Y-%m-%d", time.localtime(start))
        dd = by_day.setdefault(day, {"runs": 0, "input": 0, "output": 0, "cost": 0.0})
        dd["runs"] += 1
        total["runs"] += 1
        total["seconds"] += dur_tr
        if tr.get("outcome") not in (None, "completed"):
            total["errors"] += 1

        tr_in = tr_out = tr_cached = tr_cw = tr_reas = 0
        tr_cost = 0.0
        tr_models: List[str] = []

        for o in tr["observations"]:
            dur = max(0.0, float(o.get("end", 0)) - float(o.get("start", 0)))
            if o.get("type") == "generation":
                u = o.get("usage") or {}
                cr = int(u.get("cacheRead", 0) or 0)
                cw = int(u.get("cacheWrite", 0) or 0)
                reas = int(u.get("reasoning", 0) or 0)
                tin = int(u.get("input", 0) or 0) + cr
                tout = int(u.get("output", 0) or 0)
                cost = float(o.get("cost") or 0.0)
                mname = str(o.get("name") or "?")
                if mname not in tr_models:
                    tr_models.append(mname)
                m = by_model.setdefault(
                    mname,
                    {"calls": 0, "input": 0, "output": 0, "cached": 0, "cache_write": 0, "reasoning": 0, "cost": 0.0, "seconds": 0.0, "ttft_sum": 0.0, "ttft_count": 0},
                )
                m["calls"] += 1
                m["input"] += tin
                m["output"] += tout
                m["cached"] += cr
                m["cache_write"] += cw
                m["reasoning"] += reas
                m["cost"] += cost
                m["seconds"] += dur
                if o.get("completionStartTime") and o.get("start"):
                    m["ttft_sum"] += max(0.0, float(o["completionStartTime"]) - float(o["start"]))
                    m["ttft_count"] += 1
                dd["input"] += tin
                dd["output"] += tout
                dd["cost"] += cost
                total["input"] += tin
                total["output"] += tout
                total["cached"] += cr
                total["cache_write"] += cw
                total["reasoning"] += reas
                total["cost"] += cost
                tr_in += tin
                tr_out += tout
                tr_cached += cr
                tr_cw += cw
                tr_reas += reas
                tr_cost += cost
            elif _is_tool_obs(o):
                t = by_tool.setdefault(str(o.get("name") or "?").replace("tool:", ""), {"calls": 0, "errors": 0, "seconds": 0.0})
                t["calls"] += 1
                t["seconds"] += dur
                t["errors"] += 1 if o.get("error") else 0

        sid = str(tr.get("sessionId") or tr.get("id"))
        sess = sessions_map.setdefault(sid, {
            "sessionId": sid,
            "runs": 0,
            "input": 0,
            "output": 0,
            "cost": 0.0,
            "seconds": 0.0,
            "errors": 0,
            "firstStart": start,
            "lastEnd": end,
            "userId": tr.get("userId"),
            "environment": tr.get("environment"),
            "release": tr.get("release"),
            "models": [],
        })
        sess["runs"] += 1
        sess["input"] += tr_in
        sess["output"] += tr_out
        sess["cost"] = round(sess["cost"] + tr_cost, 6)
        sess["seconds"] = round(sess["seconds"] + dur_tr, 3)
        sess["firstStart"] = min(sess["firstStart"], start)
        sess["lastEnd"] = max(sess["lastEnd"], end)
        if tr.get("outcome") not in (None, "completed"):
            sess["errors"] += 1
        for mn in tr_models:
            if mn not in sess["models"]:
                sess["models"].append(mn)

        merged_scores = list(tr.get("scores") or [])
        seen_sids = {s.get("id") for s in merged_scores if s.get("id")}
        for sc in scores_by_trace.get(tr.get("id", ""), []):
            if sc.get("id") not in seen_sids:
                merged_scores.append(sc)
                seen_sids.add(sc.get("id"))

        tr_copy = dict(tr)
        tr_copy["scores"] = merged_scores
        tr_copy["_models"] = tr_models
        enriched_traces.append(tr_copy)

    enriched_traces.sort(key=lambda t: float(t.get("start") or 0.0), reverse=True)
    sessions_list = sorted(sessions_map.values(), key=lambda s: float(s.get("lastEnd") or 0.0), reverse=True)

    values: List[float] = []
    for s in data["scores"]:
        v = s.get("value")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            values.append(float(v))
        elif isinstance(v, bool):
            values.append(1.0 if v else 0.0)

    return {
        "days": days,
        "total": total,
        "by_day": dict(sorted(by_day.items())),
        "by_model": dict(sorted(by_model.items(), key=lambda kv: -kv[1]["cost"] or -kv[1]["calls"])),
        "by_tool": dict(sorted(by_tool.items(), key=lambda kv: -kv[1]["seconds"])),
        "ratings": {"count": len(values), "average": round(sum(values) / len(values), 2) if values else None},
        "traces": enriched_traces,
        "scores": data["scores"],
        "sessions": sessions_list,
        "prompts": _load_prompts_snapshot(Path(agent_dir)),
        "eval_runs": _load_eval_runs(Path(agent_dir)),
    }


def format_text(s: Dict[str, Any]) -> str:
    t = s["total"]
    if not t["runs"]:
        return (
            f"No traced runs in the last {s['days']:g} day(s). Turn on the `tracing` capability "
            "(/capabilities tracing on) and work for a while."
        )
    rows = [
        f"Last {s['days']:g} day(s): {t['runs']} runs · {t['input']:,} tokens in ({t['cached']:,} cached) · {t['output']:,} out · "
        f"${t['cost']:.2f} · {t['seconds'] / 60:.1f} min" + (f" · {t['errors']} did not complete" if t["errors"] else ""),
        "",
    ]
    rows.append("Per day")
    for day, d in s["by_day"].items():
        rows.append(f"  {day}  {int(d['runs']):>4} runs  {int(d['input']):>10,} in  {int(d['output']):>8,} out  ${d['cost']:.2f}")
    rows += ["", "By model"]
    for name, m in list(s["by_model"].items())[:8]:
        rows.append(
            f"  {name:<40} {int(m['calls']):>4} calls  {int(m['input']):>10,} in  {int(m['output']):>8,} out  ${m['cost']:.2f}  "
            f"{m['seconds'] / max(1, m['calls']):.1f}s avg"
        )
    if s["by_tool"]:
        rows += ["", "By tool (slowest first)"]
        for name, x in list(s["by_tool"].items())[:10]:
            rows.append(
                f"  {name:<24} {int(x['calls']):>4} calls  {x['seconds']:>7.1f}s total"
                + (f"  {int(x['errors'])} errors" if x["errors"] else "")
            )
    if s["ratings"]["count"]:
        rows += ["", f"Your ratings: {s['ratings']['count']} · average {s['ratings']['average']}"]
    return "\n".join(rows)


def _safe_json_embed(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str).replace("</", "<\\/")


_DASHBOARD_CSS = """
:root{--bg:#0b0f17;--panel:#111827;--panel2:#0f172a;--border:#1f2937;--text:#e5e7eb;--muted:#9ca3af;--accent:#7aa2ff;--gen:#38bdf8;--agent:#a78bfa;--tool:#34d399;--span:#94a3b8;--eval:#f59e0b;--guard:#f472b6;--err:#f87171;--ok:#4ade80}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:24px;line-height:1.45}
.wrap{max-width:1360px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:18px}
h1{font-size:22px;margin:0}
h2{font-size:15px;color:var(--muted);margin:22px 0 10px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;border-bottom:1px solid var(--border);padding-bottom:10px;margin-bottom:18px}
.tab{background:var(--panel);color:var(--muted);border:1px solid var(--border);border-radius:8px;padding:7px 14px;font-size:13px;cursor:pointer}
.tab.active{background:#1d283a;color:#fff;border-color:var(--accent)}
.pane{display:none}.pane.active{display:block}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:12px 16px;min-width:130px}
.card span{font-size:12px;color:var(--muted)}.card b{display:block;font-size:20px;margin-top:2px}
table{border-collapse:collapse;width:100%;background:var(--panel);border-radius:8px;overflow:hidden;border:1px solid var(--border)}
td,th{text-align:left;padding:7px 11px;border-bottom:1px solid var(--border);font-size:13px}
th{color:var(--muted);font-weight:600;background:#0e1523}
.bar{display:flex;align-items:center;gap:8px;font-size:12px;margin:4px 0}.bar span{width:48px;color:var(--muted)}.bar i{display:block;height:12px;background:var(--accent);border-radius:3px}.bar b{font-weight:400;color:var(--muted)}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;align-items:center}
.filters input,.filters select{background:var(--panel);color:var(--text);border:1px solid var(--border);border-radius:7px;padding:6px 10px;font-size:13px}
.filters label{font-size:13px;color:var(--muted);display:flex;align-items:center;gap:5px}
.split{display:grid;grid-template-columns:360px 1fr;gap:14px;align-items:start}
@media(max-width:960px){.split{grid-template-columns:1fr}}
.list{background:var(--panel);border:1px solid var(--border);border-radius:10px;max-height:70vh;overflow:auto}
.tr-item{padding:10px 12px;border-bottom:1px solid var(--border);cursor:pointer}
.tr-item:hover{background:#162032}.tr-item.active{background:#1a263b;border-left:3px solid var(--accent)}
.tr-title{font-size:13px;font-weight:600;display:flex;justify-content:space-between;gap:6px}
.tr-meta{font-size:11px;color:var(--muted);margin-top:3px;display:flex;gap:8px;flex-wrap:wrap}
.detail{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px}
.pill{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;background:#1f2937;color:#d1d5db;margin-right:4px}
.pill.err{background:#451a1a;color:#fca5a5}.pill.ok{background:#143523;color:#86efac}
.badge{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;text-transform:uppercase;color:#081018}
.b-AGENT{background:var(--agent)}.b-GENERATION{background:var(--gen)}.b-TOOL{background:var(--tool)}.b-SPAN{background:var(--span)}.b-EVENT{background:#cbd5e1}.b-EVALUATOR{background:var(--eval)}.b-GUARDRAIL{background:var(--guard)}
.wf{margin:12px 0;border:1px solid var(--border);border-radius:8px;overflow:hidden}
.wf-row{display:grid;grid-template-columns:280px 1fr 110px;align-items:center;gap:8px;padding:6px 10px;border-bottom:1px solid #182132;cursor:pointer;font-size:12px}
.wf-row:hover{background:#162032}.wf-row.active{background:#1d2b44}
.wf-name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:6px}
.wf-track{position:relative;height:16px;background:#0a0f18;border-radius:4px;overflow:hidden}
.wf-bar{position:absolute;top:2px;height:12px;border-radius:3px;min-width:3px;opacity:.9}
.wf-ttft{position:absolute;top:0;bottom:0;width:2px;background:#fde047;z-index:2}
.wf-dur{text-align:right;color:var(--muted);font-variant-numeric:tabular-nums}
.inspector{background:var(--panel2);border:1px solid var(--border);border-radius:8px;padding:12px;margin-top:12px}
pre{background:#080c14;border:1px solid #1e293b;border-radius:6px;padding:10px;overflow:auto;max-height:240px;font-size:12px;white-space:pre-wrap;word-break:break-word;margin:6px 0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:800px){.grid2{grid-template-columns:1fr}}
.btn{background:#1f2937;color:#e5e7eb;border:1px solid #374151;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer}
.btn:hover{background:#2a374a}
"""

_DASHBOARD_JS = """
(function(){
const DATA = JSON.parse(document.getElementById('omni-data').textContent);
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmtMs = (s) => s < 1 ? Math.round(s * 1000) + 'ms' : s.toFixed(2) + 's';
const fmtCost = (c) => '$' + Number(c || 0).toFixed(4);
const jsonStr = (v) => typeof v === 'string' ? v : JSON.stringify(v, null, 2);

document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById('pane-' + btn.dataset.tab).classList.add('active');
  });
});

// Populate filter dropdowns
const modelsSet = new Set(), tagsSet = new Set();
DATA.traces.forEach(t => {
  (t._models || []).forEach(m => modelsSet.add(m));
  (t.tags || []).forEach(g => tagsSet.add(g));
});
const mSel = document.getElementById('f-model');
Array.from(modelsSet).sort().forEach(m => { const o = document.createElement('option'); o.value = m; o.textContent = m; mSel.appendChild(o); });
const tSel = document.getElementById('f-tag');
Array.from(tagsSet).sort().forEach(g => { const o = document.createElement('option'); o.value = g; o.textContent = g; tSel.appendChild(o); });

let selectedTraceId = DATA.traces.length ? DATA.traces[0].id : null;
let selectedObsId = null;

function traceAvgScore(t) {
  const nums = (t.scores || []).map(s => typeof s.value === 'number' ? s.value : null).filter(v => v !== null);
  return nums.length ? nums.reduce((a, b) => a + b, 0) / nums.length : null;
}

function filteredTraces() {
  const q = document.getElementById('f-query').value.trim().toLowerCase();
  const fm = document.getElementById('f-model').value;
  const ft = document.getElementById('f-tag').value;
  const fo = document.getElementById('f-outcome').value;
  const fe = document.getElementById('f-errors').checked;
  const fs = document.getElementById('f-score').value;
  const fsid = document.getElementById('f-session').value.trim();
  return DATA.traces.filter(t => {
    if (fm && !(t._models || []).includes(fm)) return false;
    if (ft && !(t.tags || []).includes(ft)) return false;
    if (fo && (t.outcome || 'completed') !== fo) return false;
    if (fsid && t.sessionId !== fsid) return false;
    if (fe) {
      const hasErr = (t.outcome && t.outcome !== 'completed') || (t.observations || []).some(o => o.error);
      if (!hasErr) return false;
    }
    if (fs) {
      const avg = traceAvgScore(t);
      if (fs === 'rated' && !(t.scores || []).length) return false;
      if (fs === 'pos' && (avg === null || avg < 0.5)) return false;
      if (fs === 'neg' && (avg === null || avg >= 0.5)) return false;
    }
    if (q) {
      const hay = JSON.stringify([t.id, t.name, t.sessionId, t.userId, t.input, t.output, t.tags]).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function buildWaterfallTree(tr) {
  const obs = (tr.observations || []).map(o => ({...o}));
  const byParent = {};
  const ids = new Set(obs.map(o => o.id));
  obs.forEach(o => {
    const pid = o.parentObservationId && ids.has(o.parentObservationId) ? o.parentObservationId : '__root__';
    (byParent[pid] = byParent[pid] || []).push(o);
  });
  Object.values(byParent).forEach(arr => arr.sort((a, b) => (a.start || 0) - (b.start || 0)));
  const ordered = [];
  function walk(pid, depth) {
    (byParent[pid] || []).forEach(node => {
      ordered.push({node, depth});
      walk(node.id, depth + 1);
    });
  }
  walk('__root__', 1);
  return ordered;
}

function renderTraceDetail() {
  const panel = document.getElementById('trace-detail');
  const tr = DATA.traces.find(t => t.id === selectedTraceId);
  if (!tr) { panel.innerHTML = '<div style="color:var(--muted)">No trace selected or no traces match filters.</div>'; return; }
  const tStart = tr.start || 0;
  const tSpan = Math.max(0.001, (tr.end || tStart) - tStart);
  const tot = tr.totals || {};
  const tree = buildWaterfallTree(tr);
  if (!selectedObsId || (selectedObsId !== '__root__' && !tree.some(x => x.node.id === selectedObsId))) {
    selectedObsId = '__root__';
  }
  const scoresHtml = (tr.scores || []).map(s => `<span class="pill">${esc(s.name)}: ${esc(s.stringValue != null ? s.stringValue : s.value)}${s.comment ? ' (' + esc(s.comment) + ')' : ''}</span>`).join('');
  const tagsHtml = (tr.tags || []).map(g => `<span class="pill">${esc(g)}</span>`).join('');
  const rows = [
    `<div class="wf-row ${selectedObsId === '__root__' ? 'active' : ''}" data-oid="__root__">
       <div class="wf-name"><span class="badge b-AGENT">AGENT</span> <b>${esc(tr.name || 'run')}</b></div>
       <div class="wf-track"><div class="wf-bar b-AGENT" style="left:0%;width:100%"></div></div>
       <div class="wf-dur">${fmtMs(tSpan)} · ${fmtCost(tot.cost)}</div>
     </div>`
  ];
  tree.forEach(({node, depth}) => {
    const ns = Math.max(tStart, node.start || tStart);
    const ne = Math.max(ns, node.end || ns);
    const left = Math.max(0, Math.min(99, ((ns - tStart) / tSpan) * 100));
    const width = Math.max(1.5, Math.min(100 - left, ((ne - ns) / tSpan) * 100));
    const otype = (node.obsType || (node.type === 'generation' ? 'GENERATION' : 'SPAN')).toUpperCase();
    let ttftHtml = '';
    if (node.completionStartTime && node.completionStartTime >= ns && node.completionStartTime <= ne) {
      const ttftPct = ((node.completionStartTime - tStart) / tSpan) * 100;
      ttftHtml = `<div class="wf-ttft" title="TTFT: ${fmtMs(node.completionStartTime - ns)}" style="left:${ttftPct}%"></div>`;
    }
    const errCls = node.error ? ' style="color:var(--err)"' : '';
    rows.push(
      `<div class="wf-row ${selectedObsId === node.id ? 'active' : ''}" data-oid="${esc(node.id)}">
         <div class="wf-name" style="padding-left:${depth * 16}px"${errCls}>
           <span class="badge b-${esc(otype)}">${esc(otype)}</span>
           <span>${esc(node.name)}</span>
         </div>
         <div class="wf-track">${ttftHtml}<div class="wf-bar b-${esc(otype)}" style="left:${left}%;width:${width}%"></div></div>
         <div class="wf-dur">${fmtMs(ne - ns)}${node.cost ? ' · ' + fmtCost(node.cost) : ''}</div>
       </div>`
    );
  });

  const selNode = selectedObsId === '__root__' ? null : (tr.observations || []).find(o => o.id === selectedObsId);
  let insp = '';
  if (!selNode) {
    insp = `<div class="inspector">
      <b>Trace Root: ${esc(tr.name || 'run')}</b>
      <div class="tr-meta"><span>id: ${esc(tr.id)}</span><span>session: ${esc(tr.sessionId)}</span>${tr.userId ? '<span>user: ' + esc(tr.userId) + '</span>' : ''}${tr.environment ? '<span>env: ' + esc(tr.environment) + '</span>' : ''}${tr.release ? '<span>release: ' + esc(tr.release) + '</span>' : ''}</div>
      <div class="grid2" style="margin-top:8px">
        <div><small style="color:var(--muted)">Input</small><pre>${esc(jsonStr(tr.input))}</pre></div>
        <div><small style="color:var(--muted)">Output</small><pre>${esc(jsonStr(tr.output))}</pre></div>
      </div>
    </div>`;
  } else {
    const cd = selNode.costDetails || {};
    const u = selNode.usage || {};
    const ttft = selNode.completionStartTime ? fmtMs(Math.max(0, selNode.completionStartTime - (selNode.start || 0))) : '—';
    const usageRow = selNode.type === 'generation'
      ? `<div class="tr-meta" style="margin:6px 0">
           <span>model: <b>${esc(selNode.model || selNode.name)}</b></span>
           <span>TTFT: <b>${ttft}</b></span>
           <span>in: ${u.input || 0}</span><span>cacheRead: ${u.cacheRead || 0}</span><span>cacheWrite: ${u.cacheWrite || 0}</span><span>out: ${u.output || 0}</span><span>reasoning: ${u.reasoning || 0}</span>
           <span>cost: ${fmtCost(selNode.cost)} (in ${fmtCost(cd.input)}, cr ${fmtCost(cd.cache_read)}, cw ${fmtCost(cd.cache_write)}, out ${fmtCost(cd.output)}, reas ${fmtCost(cd.reasoning)})</span>
         </div>`
      : '';
    const promptRow = selNode.promptName ? `<div class="tr-meta"><span>prompt: ${esc(selNode.promptName)} v${esc(selNode.promptVersion)}</span></div>` : '';
    const mpRow = selNode.modelParameters && Object.keys(selNode.modelParameters).length ? `<div class="tr-meta"><span>params: ${esc(JSON.stringify(selNode.modelParameters))}</span></div>` : '';
    insp = `<div class="inspector">
      <b>${esc(selNode.name)}</b> <span class="pill">${esc(selNode.obsType || selNode.type)}</span>${selNode.error ? '<span class="pill err">error: ' + esc(selNode.statusMessage || selNode.error) + '</span>' : ''}
      ${promptRow}${mpRow}${usageRow}
      <div class="grid2" style="margin-top:8px">
        <div><small style="color:var(--muted)">Input</small><pre>${esc(jsonStr(selNode.input))}</pre></div>
        <div><small style="color:var(--muted)">Output</small><pre>${esc(jsonStr(selNode.output))}</pre></div>
      </div>
    </div>`;
  }

  panel.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
      <div><b>${esc(tr.name || 'run')}</b> <span class="pill ${tr.outcome === 'completed' || !tr.outcome ? 'ok' : 'err'}">${esc(tr.outcome || 'completed')}</span> ${tagsHtml} ${scoresHtml}</div>
      <div style="font-size:12px;color:var(--muted)">${fmtMs(tSpan)} · ${tot.input || 0} in / ${tot.output || 0} out · ${fmtCost(tot.cost)}</div>
    </div>
    <div class="wf">${rows.join('')}</div>
    ${insp}
  `;
  panel.querySelectorAll('.wf-row').forEach(el => {
    el.addEventListener('click', () => { selectedObsId = el.dataset.oid; renderTraceDetail(); });
  });
}

function renderTraceList() {
  const list = document.getElementById('trace-list');
  const items = filteredTraces();
  if (!items.some(t => t.id === selectedTraceId)) selectedTraceId = items.length ? items[0].id : null;
  list.innerHTML = items.length ? items.map(t => {
    const tot = t.totals || {};
    const dt = t.start ? new Date(t.start * 1000).toISOString().slice(0, 19).replace('T', ' ') : '';
    const err = (t.outcome && t.outcome !== 'completed') ? '<span class="pill err">' + esc(t.outcome) + '</span>' : '';
    const sc = (t.scores || []).length ? '<span class="pill">' + esc(t.scores.length) + ' score(s)</span>' : '';
    return `<div class="tr-item ${t.id === selectedTraceId ? 'active' : ''}" data-tid="${esc(t.id)}">
      <div class="tr-title"><span>${esc(t.name || 'run')}</span><span>${fmtCost(tot.cost)}</span></div>
      <div class="tr-meta"><span>${esc(dt)}</span><span>${fmtMs((t.end || t.start) - t.start)}</span><span>${esc((t._models || []).join(', '))}</span>${err}${sc}</div>
      <div class="tr-meta">${esc(typeof t.input === 'string' ? t.input.slice(0, 70) : JSON.stringify(t.input).slice(0, 70))}</div>
    </div>`;
  }).join('') : '<div style="padding:12px;color:var(--muted)">No matching traces.</div>';
  list.querySelectorAll('.tr-item').forEach(el => {
    el.addEventListener('click', () => { selectedTraceId = el.dataset.tid; selectedObsId = '__root__'; renderTraceList(); renderTraceDetail(); });
  });
  renderTraceDetail();
}

['f-query','f-model','f-tag','f-outcome','f-errors','f-score','f-session'].forEach(id => {
  document.getElementById(id).addEventListener('input', renderTraceList);
  document.getElementById(id).addEventListener('change', renderTraceList);
});
renderTraceList();

// Sessions pane
const sessBody = document.getElementById('sessions-body');
sessBody.innerHTML = DATA.sessions.length ? DATA.sessions.map(s => `
  <tr>
    <td><code>${esc(s.sessionId)}</code></td>
    <td>${s.runs}</td>
    <td>${esc((s.models || []).join(', '))}</td>
    <td>${Number(s.input).toLocaleString()} / ${Number(s.output).toLocaleString()}</td>
    <td>${fmtCost(s.cost)}</td>
    <td>${fmtMs(s.seconds)}</td>
    <td>${s.errors}</td>
    <td>${esc(s.userId || '—')}</td>
    <td><button class="btn sess-jump" data-sid="${esc(s.sessionId)}">View traces</button></td>
  </tr>`).join('') : '<tr><td colspan="9" style="color:var(--muted)">No sessions found.</td></tr>';
sessBody.querySelectorAll('.sess-jump').forEach(b => b.addEventListener('click', () => {
  document.getElementById('f-session').value = b.dataset.sid;
  renderTraceList();
  document.querySelector('.tab[data-tab="traces"]').click();
}));

// Prompt Registry pane
const prWrap = document.getElementById('prompts-wrap');
prWrap.innerHTML = DATA.prompts.length ? DATA.prompts.map(p => `
  <div class="detail" style="margin-bottom:12px">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <b>${esc(p.name)}</b> <span class="pill">${esc(p.type)}</span>
    </div>
    ${p.versions.map(v => `
      <div style="margin-top:8px;border-top:1px solid var(--border);padding-top:8px">
        <div class="tr-meta"><span><b>v${v.version}</b></span>${v.labels.map(l => '<span class="pill ok">' + esc(l) + '</span>').join('')}${v.commit_message ? '<span>' + esc(v.commit_message) + '</span>' : ''}</div>
        <pre>${esc(jsonStr(v.prompt))}</pre>
        ${v.config && Object.keys(v.config).length ? '<small style="color:var(--muted)">config: ' + esc(JSON.stringify(v.config)) + '</small>' : ''}
      </div>`).join('')}
  </div>`).join('') : '<div class="detail" style="color:var(--muted)">No prompts registered in <code>prompts_registry.sqlite</code>.</div>';

// Evals & Compare pane
const evalWrap = document.getElementById('evals-wrap');
const selA = document.getElementById('cmp-a'), selB = document.getElementById('cmp-b');
if (DATA.eval_runs.length) {
  DATA.eval_runs.forEach((r, idx) => {
    const label = (r.run_id || ('run-' + idx)) + ' (' + (r.cases || 0) + ' cases)';
    [selA, selB].forEach(sel => { const o = document.createElement('option'); o.value = idx; o.textContent = label; sel.appendChild(o); });
  });
  if (DATA.eval_runs.length > 1) selB.value = '1';
  function renderCompare() {
    const ra = DATA.eval_runs[Number(selA.value)], rb = DATA.eval_runs[Number(selB.value)];
    if (!ra || !rb) return;
    const va = (ra.variants || [])[0] || {}, vb = (rb.variants || [])[0] || {};
    const prA = va.pass_rate != null ? va.pass_rate : (va.results && va.results.length ? va.passed / va.results.length : 0);
    const prB = vb.pass_rate != null ? vb.pass_rate : (vb.results && vb.results.length ? vb.passed / vb.results.length : 0);
    const mapA = Object.fromEntries((va.results || []).map(x => [x.id, x]));
    const mapB = Object.fromEntries((vb.results || []).map(x => [x.id, x]));
    const ids = Array.from(new Set([...Object.keys(mapA), ...Object.keys(mapB)]));
    const rows = ids.map(id => {
      const a = mapA[id] || {}, b = mapB[id] || {};
      const status = a.passed === b.passed ? (a.passed ? 'unchanged pass' : 'unchanged fail') : (b.passed ? 'IMPROVED' : 'REGRESSED');
      const cls = status === 'IMPROVED' ? 'ok' : (status === 'REGRESSED' ? 'err' : '');
      return `<tr><td>${esc(id)}</td><td>${a.passed ? 'PASS' : 'FAIL'} (${a.score != null ? a.score : (a.passed?1:0)})</td><td>${b.passed ? 'PASS' : 'FAIL'} (${b.score != null ? b.score : (b.passed?1:0)})</td><td><span class="pill ${cls}">${status}</span></td></tr>`;
    }).join('');
    document.getElementById('cmp-out').innerHTML = `
      <div class="cards" style="margin-top:10px">
        <div class="card"><span>Pass rate delta</span><b>${((prB - prA) * 100).toFixed(1)}%</b></div>
        <div class="card"><span>Cost delta</span><b>${fmtCost((vb.cost || 0) - (va.cost || 0))}</b></div>
        <div class="card"><span>p95 latency delta</span><b>${((vb.p95_seconds || 0) - (va.p95_seconds || 0)).toFixed(3)}s</b></div>
      </div>
      <table><tr><th>Case</th><th>Run A (${esc(va.label || '')})</th><th>Run B (${esc(vb.label || '')})</th><th>Delta</th></tr>${rows}</table>`;
  }
  selA.addEventListener('change', renderCompare);
  selB.addEventListener('change', renderCompare);
  renderCompare();
  evalWrap.innerHTML = DATA.eval_runs.map(r => `
    <div class="detail" style="margin-bottom:10px">
      <b>Run ${esc(r.run_id)}</b> · ${esc(r.dataset)} · ${r.cases} cases
      <table style="margin-top:8px"><tr><th>Variant</th><th>Passed</th><th>Pass rate</th><th>Avg score</th><th>Avg / p50 / p95</th><th>Cost</th></tr>
      ${(r.variants || []).map(v => `<tr><td>${esc(v.label)}</td><td>${v.passed}/${r.cases}</td><td>${((v.pass_rate != null ? v.pass_rate : v.passed / Math.max(1, r.cases)) * 100).toFixed(1)}%</td><td>${Number(v.avg_score || 0).toFixed(3)}</td><td>${Number(v.avg_seconds || 0).toFixed(2)}s / ${Number(v.p50_seconds || 0).toFixed(2)}s / ${Number(v.p95_seconds || 0).toFixed(2)}s</td><td>${fmtCost(v.cost)}</td></tr>`).join('')}
      </table>
    </div>`).join('');
} else {
  evalWrap.innerHTML = '<div class="detail" style="color:var(--muted)">No eval runs saved under <code>evals/</code> yet.</div>';
}
})();
"""


def format_html(s: Dict[str, Any]) -> str:
    t = s["total"]
    esc = html.escape

    def table(title: str, head: List[str], body: List[List[Any]]) -> str:
        if not body:
            return ""
        th = "".join(f"<th>{esc(h)}</th>" for h in head)
        trs = "".join("<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in r) + "</tr>" for r in body)
        return f"<h2>{esc(title)}</h2><table><tr>{th}</tr>{trs}</table>"

    peak = max((d["cost"] for d in s["by_day"].values()), default=0) or 1
    bars = "".join(
        f"<div class=bar><span>{esc(day[5:])}</span><i style='width:{max(2, int(260 * d['cost'] / peak))}px'></i>"
        f"<b>${d['cost']:.2f} · {int(d['runs'])} runs</b></div>"
        for day, d in s["by_day"].items()
    )

    payload = _safe_json_embed({
        "traces": s.get("traces") or [],
        "sessions": s.get("sessions") or [],
        "prompts": s.get("prompts") or [],
        "eval_runs": s.get("eval_runs") or [],
    })

    return (
        "<!doctype html><html><head><meta charset=utf-8><title>Omni usage &amp; observability</title>"
        f"<style>{_DASHBOARD_CSS}</style></head><body><div class=wrap>"
        f"<header><h1>Omni usage — last {s['days']:g} day(s)</h1>"
        f"<div style='color:var(--muted);font-size:12px'>{len(s.get('traces') or [])} trace(s) · {len(s.get('sessions') or [])} session(s) · {len(s.get('prompts') or [])} prompt(s) · {len(s.get('eval_runs') or [])} eval run(s)</div></header>"
        "<div class=tabs>"
        "<button class='tab active' data-tab='overview'>Overview</button>"
        "<button class='tab' data-tab='traces'>Traces &amp; Waterfall</button>"
        "<button class='tab' data-tab='sessions'>Sessions</button>"
        "<button class='tab' data-tab='prompts'>Prompt Registry</button>"
        "<button class='tab' data-tab='evals'>Evals &amp; Compare</button>"
        "</div>"
        "<div id='pane-overview' class='pane active'>"
        "<div class=cards>"
        f"<div class=card><span>runs</span><b>{t['runs']}</b></div>"
        f"<div class=card><span>cost</span><b>${t['cost']:.2f}</b></div>"
        f"<div class=card><span>tokens in</span><b>{t['input']:,}</b></div>"
        f"<div class=card><span>cached</span><b>{t.get('cached', 0):,}</b></div>"
        f"<div class=card><span>tokens out</span><b>{t['output']:,}</b></div>"
        f"<div class=card><span>time</span><b>{t['seconds'] / 60:.1f} min</b></div>"
        + (f"<div class=card><span>rating</span><b>{s['ratings']['average']}</b></div>" if s["ratings"]["count"] else "")
        + (f"<div class=card><span>errors</span><b style='color:var(--err)'>{t['errors']}</b></div>" if t.get("errors") else "")
        + "</div>"
        + (f"<h2>Cost per day</h2>{bars}" if bars else "")
        + table(
            "By model",
            ["model", "calls", "tokens in", "cached", "tokens out", "cost", "avg seconds", "avg TTFT"],
            [
                [
                    n,
                    int(m["calls"]),
                    f"{int(m['input']):,}",
                    f"{int(m.get('cached', 0)):,}",
                    f"{int(m['output']):,}",
                    f"${m['cost']:.4f}",
                    f"{m['seconds'] / max(1, m['calls']):.2f}",
                    (f"{m['ttft_sum'] / m['ttft_count']:.2f}s" if m.get("ttft_count") else "—"),
                ]
                for n, m in s["by_model"].items()
            ],
        )
        + table(
            "By tool",
            ["tool", "calls", "seconds", "errors"],
            [[n, int(x["calls"]), f"{x['seconds']:.1f}", int(x["errors"])] for n, x in s["by_tool"].items()],
        )
        + "</div>"
        "<div id='pane-traces' class='pane'>"
        "<div class=filters>"
        "<input id='f-query' placeholder='Search traces, prompts, outputs...'>"
        "<input id='f-session' placeholder='Session ID...'>"
        "<select id='f-model'><option value=''>All models</option></select>"
        "<select id='f-tag'><option value=''>All tags</option></select>"
        "<select id='f-outcome'><option value=''>All outcomes</option><option value='completed'>completed</option><option value='error'>error</option><option value='aborted'>aborted</option></select>"
        "<select id='f-score'><option value=''>All scores</option><option value='rated'>Rated</option><option value='pos'>Positive (&ge;0.5)</option><option value='neg'>Negative (&lt;0.5)</option></select>"
        "<label><input type='checkbox' id='f-errors'> Errors only</label>"
        "</div>"
        "<div class=split><div id='trace-list' class=list></div><div id='trace-detail' class=detail></div></div>"
        "</div>"
        "<div id='pane-sessions' class='pane'>"
        "<table><thead><tr><th>Session ID</th><th>Runs</th><th>Models</th><th>Tokens in / out</th><th>Cost</th><th>Time</th><th>Errors</th><th>User</th><th></th></tr></thead><tbody id='sessions-body'></tbody></table>"
        "</div>"
        "<div id='pane-prompts' class='pane'><div id='prompts-wrap'></div></div>"
        "<div id='pane-evals' class='pane'>"
        "<div class=detail style='margin-bottom:14px'><b>Compare Experiments</b> "
        "<div class=filters style='margin-top:8px'><label>Run A <select id='cmp-a'></select></label><label>Run B <select id='cmp-b'></select></label></div>"
        "<div id='cmp-out'></div></div>"
        "<div id='evals-wrap'></div>"
        "</div>"
        f"<script id='omni-data' type='application/json'>{payload}</script>"
        f"<script>{_DASHBOARD_JS}</script>"
        "</div></body></html>"
    )


def render_html(source: Union[Dict[str, Any], str, Path], days: float = 7.0, now: Optional[float] = None) -> str:
    """Render the interactive HTML observability dashboard from a summary dict or `agent_dir` path."""
    if isinstance(source, dict):
        return format_html(source)
    return format_html(summarize(Path(source), days=days, now=now))


def cli(argv: List[str], agent_dir: Path) -> int:
    days, out = 7.0, None
    i = 0
    while i < len(argv):
        if argv[i] == "--days" and i + 1 < len(argv):
            try:
                days = float(argv[i + 1])
            except ValueError:
                print("--days needs a number")
                return 2
            i += 2
        elif argv[i] == "--html" and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
        else:
            print("usage: omni usage [--days N] [--html report.html]")
            return 2
    s = summarize(agent_dir, days)
    if out:
        Path(out).write_text(format_html(s), encoding="utf-8")
        print(f"Wrote {out}")
    else:
        print(format_text(s))
    return 0
