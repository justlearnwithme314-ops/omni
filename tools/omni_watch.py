"""Live view of all subagents: Omni task logs + Claude CLI main/subagent transcripts.

  omni_watch.py            interactive: numbered list, type a number to follow live (Ctrl+C back, q quits)
  omni_watch.py [list] [--cwd PATH] [--all] [--watch]
  omni_watch.py show ID|main [--cwd PATH]      full transcript (ID prefix ok)
  omni_watch.py follow ID|main [--cwd PATH]    tail live
"""
import argparse, glob, json, os, re, sys, time
from pathlib import Path

def _enable_ansi_output():
    """Turn on VT *output* for this console only. Never os.system(""): that spawns cmd.exe, which resets the
    console INPUT mode and breaks any TUI (e.g. Omni) sharing the console (arrow keys/mouse show as ^[[A)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        m = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(m)):
            k.SetConsoleMode(h, m.value | 0x0004)
    except Exception:
        pass


C = {"d": "\033[2m", "r": "\033[31m", "g": "\033[32m", "y": "\033[33m", "c": "\033[36m", "m": "\033[35m", "b": "\033[1m", "0": "\033[0m"}
if not sys.stdout.isatty() and not os.environ.get("FORCE_COLOR"):
    C = {k: "" for k in C}


HIDDEN = "[thinking hidden by provider]"


def col(k, s):
    return f"{C[k]}{s}{C['0']}"


def omni_home():
    return Path(os.environ.get("OMNI_HOME") or (Path.home() / ".omni"))


def claude_proj(cwd):
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(cwd))


def read_jsonl(p):
    out = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def one(s, n=100):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def targ(inp):
    if not isinstance(inp, dict):
        return str(inp)
    for k in ("command", "file_path", "path", "pattern", "description", "url", "query", "prompt"):
        if inp.get(k):
            return str(inp[k])
    return json.dumps(inp, ensure_ascii=False)


def edit_diff(res):
    """A Claude Code Edit/Write result (`toolUseResult`) as 'file  +a -r' and its numbered changed lines, or None."""
    if not isinstance(res, dict):
        return None
    path = res.get("filePath") or ""
    rows = []
    if isinstance(res.get("structuredPatch"), list) and res["structuredPatch"]:
        for h in res["structuredPatch"]:
            old, new = int(h.get("oldStart") or 1), int(h.get("newStart") or 1)
            for ln in h.get("lines") or []:
                ln = str(ln)
                if ln.startswith("+"):
                    rows.append(("+", new, ln[1:])); new += 1
                elif ln.startswith("-"):
                    rows.append(("-", old, ln[1:])); old += 1
                else:
                    rows.append((" ", new, ln[1:])); old += 1; new += 1
    elif res.get("type") == "create" and isinstance(res.get("content"), str):
        rows = [("+", i, ln) for i, ln in enumerate(res["content"].split("\n"), 1)]
    if not rows or not path:
        return None
    added = sum(1 for r in rows if r[0] == "+")
    removed = sum(1 for r in rows if r[0] == "-")
    body = "\n".join(f"{sign}{num:>5} {text}" for sign, num, text in rows)
    return f"{path}  +{added} -{removed}\n{body}"


# ------------------------------------------------------------------ Omni logs
def omni_info(p, now):
    evs = read_jsonl(p)
    if not evs:
        return None
    st = evs[0]
    end = next((e for e in reversed(evs) if e.get("type") == "end"), None)
    steps = sum(1 for e in evs if e.get("type") == "tool_start")
    last = "-"
    for e in reversed(evs):
        t = e.get("type")
        if t == "tool_start":
            last = f"{e.get('name')} {one(e.get('args', ''), 70)}"; break
        if t in ("message", "progress") and (e.get("text") or e.get("thinking")):
            last = "say: " + one(e.get("text") or "think: " + e.get("thinking"), 80); break
    idle = now - os.path.getmtime(p)
    if end:
        status = "error" if end.get("status") in ("error", "empty") else "done"
    else:
        status = "RUNNING" if idle < 120 else "STUCK?"
    return dict(source="omni", id=st.get("id", Path(p).stem), model=st.get("model", "?"), desc=st.get("description", ""),
                steps=steps, idle=idle, status=status, last=last, path=str(p), kind="omni", mtime=os.path.getmtime(p))


# ------------------------------------------------------------------ Claude
def claude_info(p, now, label, desc_hint=""):
    evs = read_jsonl(p)
    model, steps, last, stop = "?", 0, "-", None
    for e in evs:
        m = e.get("message") if isinstance(e.get("message"), dict) else {}
        if m.get("model"):
            model = m["model"]
        if isinstance(m.get("content"), list):
            steps += sum(1 for c in m["content"] if isinstance(c, dict) and c.get("type") == "tool_use")
    for e in reversed(evs):
        m = e.get("message") if isinstance(e.get("message"), dict) else {}
        if m.get("role") == "assistant":
            stop = m.get("stop_reason")
        parts = fmt_claude(e, 80)
        if parts:
            last = parts[-1][1]; 
            if m.get("role") == "assistant":
                break
    first = next((e for e in evs if e.get("type") == "user"), {})
    c = (first.get("message") or {}).get("content")
    if isinstance(c, list):
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    desc = desc_hint or one(c or "", 60)
    idle = now - os.path.getmtime(p)
    wait = _pending_wait(evs)
    if stop == "end_turn" and idle > 15:
        status = "done"
    elif idle >= 90 and wait and idle < wait + 60:
        status = "WAITING"
        last = f"sleeping {wait}s, ~{max(0, int(wait - idle))}s left | " + last
    elif idle >= 90 and label != "claude-main" and _working(_procs()) > 0:
        status = "WAITING"
        last = "build/test processes active | " + last
    else:
        status = "RUNNING" if idle < 90 else ("STUCK?" if label != "claude-main" else "idle")
    return dict(source=label, id=Path(p).stem.replace("agent-", ""), model=model, desc=desc, steps=steps, idle=idle,
                status=status, last=last, path=str(p), kind="claude", mtime=os.path.getmtime(p))


def fmt_claude(e, w=300):
    """-> list of (kind, text)"""
    m = e.get("message") if isinstance(e.get("message"), dict) else None
    if not m:
        return []
    c = m.get("content")
    out = []
    role = m.get("role")
    if isinstance(c, str):
        return [("user" if role == "user" else "text", one(c, w))]
    for b in c or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and b.get("text", "").strip():
            out.append(("user" if role == "user" else "text", b["text"].strip() if w > 500 else one(b["text"], w)))
        elif t == "thinking":
            if b.get("thinking", "").strip():
                out.append(("think", b["thinking"].strip() if w > 500 else one(b["thinking"], w)))
            elif w > 500:
                out.append(("think", HIDDEN))
        elif t == "tool_use":
            out.append(("tool", f"{b.get('name')} {one(targ(b.get('input')), 400 if w > 500 else w)}"))
        elif t == "tool_result":
            if w > 500:
                d = edit_diff(e.get("toolUseResult"))
                if d:
                    out.append(("diff", d))
            r = b.get("content")
            if isinstance(r, list):
                r = " ".join(x.get("text", "") for x in r if isinstance(x, dict))
            r = r or ""
            out.append(("err" if b.get("is_error") else "result", str(r) if w > 500 else one(r, 300)))
    return out


def collect(cwd, all_proj, now):
    recs = []
    for p in glob.glob(str(omni_home() / "subagent-logs" / "*" / "*.jsonl")):
        if now - os.path.getmtime(p) < 86400 or True:
            r = omni_info(p, now)
            if r:
                recs.append(r)
    projs = []
    base = Path.home() / ".claude" / "projects"
    if all_proj:
        projs = [d for d in base.glob("*") if d.is_dir() and now - os.path.getmtime(d) < 6 * 3600]
    else:
        projs = [claude_proj(cwd)]
    for pr in projs:
        for main in sorted(pr.glob("*.jsonl"), key=os.path.getmtime)[-1:]:
            recs.append(claude_info(main, now, "claude-main"))
            for sp in (pr / main.stem / "subagents").glob("*.jsonl"):
                recs.append(claude_info(sp, now, "claude-sub"))
    recs.sort(key=lambda r: r["mtime"], reverse=True)
    return recs


def _pending_wait(evs):
    """Seconds of `sleep N` / `timeout N` in the last tool call if it has no result yet (agent is deliberately waiting)."""
    pend = {}
    for e in evs:
        m = e.get("message") if isinstance(e.get("message"), dict) else {}
        for c in m.get("content") or [] if isinstance(m.get("content"), list) else []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                pend[c.get("id")] = str((c.get("input") or {}).get("command", ""))
            elif c.get("type") == "tool_result":
                pend.pop(c.get("tool_use_id"), None)
    best = 0
    for cmd in pend.values():
        for n in re.findall(r"\b(?:sleep|timeout(?: /t)?|Start-Sleep(?: -s(?:econds)?)?)\s+(\d+)", cmd):
            best += int(n)
        for a, b in re.findall(r"seq 1 (\d+)\);.*?sleep (\d+)", cmd):
            best = max(best, int(a) * int(b))
    return best


_ACT = {"t": 0, "procs": {}}
_PROC_PAT = re.compile(r"^(cl|link|msbuild|cmake|ctest|ninja|cc1plus|clang\+\+|g\+\+|python|pytest|cargo|node|npm)\.exe$|-tests?\.exe$", re.I)


def _procs():
    """Counts of build/test processes, cached 5 s. Uses tasklist without a console window (no console-mode side effects)."""
    if time.time() - _ACT["t"] < 5:
        return _ACT["procs"]
    out = {}
    try:
        import subprocess
        kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
        cmd = ["tasklist", "/fo", "csv", "/nh"] if os.name == "nt" else ["ps", "-eo", "comm="]
        txt = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5, **kw).stdout
        for line in txt.splitlines():
            name = line.split('","')[0].strip('"') if os.name == "nt" else os.path.basename(line.strip())
            if name.lower() in ("python.exe",):
                continue
            if _PROC_PAT.search(name if os.name == "nt" else name + ".exe"):
                out[name] = out.get(name, 0) + 1
    except Exception:
        pass
    _ACT.update(t=time.time(), procs=out)
    return out


def _recent_logs(cwd, window=900):
    """*.log files changed in the last `window` s under <cwd>/.claude and <cwd>/*/build (where agents redirect builds)."""
    pats = [os.path.join(cwd, ".claude", "*.log"), os.path.join(cwd, "*", "build", "*.log"), os.path.join(cwd, "build", "*.log")]
    now, res = time.time(), []
    for f in {x for pat in pats for x in glob.glob(pat)}:
        try:
            age = now - os.path.getmtime(f)
            if age < window:
                with open(f, "rb") as fh:
                    fh.seek(max(0, os.path.getsize(f) - 600))
                    tail = [l.strip() for l in fh.read().decode("utf-8", "replace").splitlines() if l.strip()]
                res.append((age, f, tail[-1] if tail else ""))
        except OSError:
            pass
    return sorted(res)


def _working(procs):
    """Processes that mean real work (MSBuild/node worker processes linger idle for ~15 min after a build)."""
    return sum(v for k, v in procs.items() if not re.match(r"(msbuild|node|cmake)\.exe$", k, re.I))


def activity_summary(cwd):
    procs, logs = _procs(), _recent_logs(cwd)
    busy = _working(procs) > 0 or any(age < 120 for age, _, _ in logs)
    return {"procs": procs, "logs": logs, "busy": busy}


def activity_text(cwd):
    a = activity_summary(cwd)
    p = ", ".join(f"{k} x{v}" for k, v in sorted(a["procs"].items())) or "none"
    p = ("ACTIVE" if a["busy"] else "idle") + f" ({p})"
    lines = [col("b", "BUILD / TEST ACTIVITY") + f"  processes: {p}"]
    for age, f, last in a["logs"][:5]:
        lines.append(f"  {os.path.basename(f):<18} updated {fmt_idle(age):>4} ago  {one(last, 90)}")
    if not a["logs"]:
        lines.append("  (no log written in the last 15 min)")
    return "\n".join(lines)


def fmt_idle(s):
    return f"{int(s)}s" if s < 120 else f"{int(s // 60)}m" if s < 7200 else f"{int(s // 3600)}h"


def table(recs, limit=25):
    scol = {"RUNNING": "g", "WAITING": "c", "STUCK?": "y", "done": "d", "error": "r", "idle": "d"}
    lines = [col("b", f"{'SOURCE':<12}{'ID':<10}{'MODEL':<22}{'DESCRIPTION':<34}{'STEPS':>5} {'IDLE':>5}  {'STATUS':<8} LAST")]
    for r in recs[:limit]:
        lines.append(f"{r['source']:<12}{r['id'][:8]:<10}{one(r['model'], 21):<22}{one(r['desc'], 33):<34}{r['steps']:>5} "
                     f"{fmt_idle(r['idle']):>5}  {col(scol.get(r['status'], '0'), f'{r['status']:<8}')} {one(r['last'], 60)}")
    if not recs:
        lines.append("(no subagents found)")
    return "\n".join(lines)


# ------------------------------------------------------------------ transcript
def entries(rec):
    """-> list of (kind, text)"""
    evs = read_jsonl(rec["path"])
    out = []
    if rec["kind"] == "claude":
        for e in evs:
            out += fmt_claude(e, 100000)
        return out
    for e in evs:
        t = e.get("type")
        if t == "start":
            out.append(("user", f"[{e.get('model')}] {e.get('prompt', '')}"))
        elif t == "message":
            out = [x for x in out if x[0] not in ("pthink", "ptext")]
            if e.get("thinking"): out.append(("think", e["thinking"]))
            if e.get("text"): out.append(("text", e["text"]))
            for c in e.get("tools", []): out.append(("tool", f"{c.get('name')} {c.get('args')}"))
        elif t == "tool_end":
            out.append(("err" if e.get("is_error") else "result", e.get("out", "")))
        elif t == "progress":
            out = [x for x in out if x[0] not in ("pthink", "ptext")]
            if e.get("thinking"): out.append(("pthink", e["thinking"]))
            if e.get("text"): out.append(("ptext", e["text"]))
        elif t == "end":
            out = [x for x in out if x[0] not in ("pthink", "ptext")]
            out.append(("err" if e.get("status") != "ok" else "end", f"END {e.get('status')} {e.get('error', '')} {e.get('duration')}s {e.get('usage') or ''}"))
    return out


STYLE = {"user": ("c", "USER"), "think": ("m", "THINK"), "text": ("g", "SAY"), "tool": ("y", "TOOL"),
         "pthink": ("m", "THINK~"), "ptext": ("g", "SAY~"), "result": ("d", "  ->"), "err": ("r", "  ERR"), "prog": ("d", "...."), "end": ("b", "END")}


def render(items, maxres=500):
    def cut(k, t):
        return t if k not in ("result", "err") or len(t) <= maxres else t[:maxres] + f" … (+{len(t) - maxres} chars)"
    return "\n".join(f"{col(STYLE[k][0], STYLE[k][1])} {cut(k, t)}" for k, t in items)


def find(recs, ident, cwd):
    if ident == "main":
        return next((r for r in recs if r["source"] == "claude-main"), None)
    m = [r for r in recs if r["id"].startswith(ident)]
    return m[0] if m else None


def list_text(cwd, all_proj, limit=25):
    return table(collect(cwd, all_proj, time.time()), limit) + "\n\n" + activity_text(cwd)


def show_text(ident, cwd, tail=0):
    recs = collect(cwd, True, time.time()) if ident != "main" else collect(cwd, False, time.time())
    r = find(recs, ident, cwd)
    if not r:
        return f"no subagent matches '{ident}'"
    items = entries(r)
    if tail:
        items = items[-tail:]
    return f"{r['source']} {r['id']} {r['model']} [{r['status']}]\n" + render(items)


def follow(r, cwd, all_proj=True):
    """Tail one agent live until Ctrl+C."""
    print(col("b", f"== {r['source']} {r['id']} {r['model']} -- Ctrl+C to return =="))
    seen = 0
    try:
        while True:
            rec = find(collect(cwd, all_proj, time.time()), r["id"], cwd) or r
            items = entries(rec)
            if len(items) < seen:
                seen = 0
            fresh = items[seen:]
            if fresh:
                print(render(fresh), flush=True)
            # partial (progress) items get replaced next poll, so only count finished ones
            seen = len([x for x in items if x[0] not in ("pthink", "ptext")])
            time.sleep(1.5)
    except KeyboardInterrupt:
        print()


def interactive(cwd, all_proj):
    while True:
        recs = collect(cwd, all_proj, time.time())[:25]
        print(table(recs))
        for i, r in enumerate(recs, 1):
            print(f"  [{i}] {r['source']} {r['id'][:8]} {r['status']}  {one(r['desc'], 50)}")
        try:
            ans = input("number to follow (Enter=refresh, q=quit): ").strip()
        except (KeyboardInterrupt, EOFError):
            return
        if ans.lower() in ("q", "quit", "exit"):
            return
        if ans.isdigit() and 1 <= int(ans) <= len(recs):
            print(render(entries(recs[int(ans) - 1])[-30:]))
            follow(recs[int(ans) - 1], cwd, True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default=None, choices=["list", "show", "follow", "ui"])
    ap.add_argument("id", nargs="?")
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--watch", action="store_true")
    a = ap.parse_args()
    if a.cmd is None:
        a.cmd = "ui" if sys.stdin.isatty() and sys.stdout.isatty() else "list"
    try:
        if a.cmd == "ui":
            interactive(a.cwd, a.all)
        elif a.cmd == "list":
            while True:
                txt = list_text(a.cwd, a.all)
                if a.watch:
                    print("\033[2J\033[H" + time.strftime("%H:%M:%S"), "(Ctrl+C to quit)")
                print(txt)
                if not a.watch:
                    break
                time.sleep(3)
        elif a.cmd == "show":
            print(show_text(a.id or "main", a.cwd))
        else:
            seen, a_cwd, beat = 0, a.cwd, 0.0
            while True:
                recs = collect(a.cwd, True, time.time())
                r = find(recs, a.id or "main", a.cwd)
                if r:
                    items = entries(r)
                    if len(items) < seen:
                        seen = 0
                    if items[seen:]:
                        print(render(items[seen:]), flush=True)
                        beat = time.time()
                    seen = len(items)
                if time.time() - beat > 30:
                    beat = time.time()
                    st = r["status"] if r else "?"
                    act = activity_summary(a_cwd)
                    lg = act["logs"][0] if act["logs"] else None
                    msg = f"· {time.strftime('%H:%M:%S')} {st}, agent idle {fmt_idle(r['idle']) if r else '?'}"
                    msg += f" | {_working(act['procs'])} compiler/test procs"
                    if lg:
                        msg += f" | {os.path.basename(lg[1])} {fmt_idle(lg[0])} ago: {one(lg[2], 70)}"
                    print(col("d", msg), flush=True)
                time.sleep(1.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    _enable_ansi_output()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
