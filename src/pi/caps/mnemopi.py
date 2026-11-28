"""`mnemopi`: semantic & episodic memory graph with TF-IDF + 128-bit binary SimHash, Weibull decay, and MMR re-ranking."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import math
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

KINDS = ("episode", "fact", "lesson", "reflection")


def db_path(session: Any) -> Path:
    return Path(session.agent_dir) / "mnemopi.sqlite"


@contextlib.contextmanager
def _connect(session: Any):
    p = db_path(session)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memories ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "kind TEXT NOT NULL DEFAULT 'episode',"
            "content TEXT NOT NULL,"
            "tags TEXT NOT NULL DEFAULT '[]',"
            "importance REAL NOT NULL DEFAULT 0.5,"
            "access_count INTEGER NOT NULL DEFAULT 0,"
            "created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL,"
            "last_accessed_at REAL NOT NULL,"
            "source TEXT NOT NULL DEFAULT '',"
            "tfidf_json TEXT NOT NULL DEFAULT '{}',"
            "simhash_hex TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS triples ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "memory_id INTEGER NOT NULL REFERENCES memories(id) ON DELETE CASCADE,"
            "subject TEXT NOT NULL,"
            "predicate TEXT NOT NULL,"
            "object TEXT NOT NULL,"
            "confidence REAL NOT NULL DEFAULT 1.0,"
            "created_at REAL NOT NULL)"
        )
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                "USING fts5(content, tags, content='memories', content_rowid='id')"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN "
                "INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN "
                "INSERT INTO memories_fts(memories_fts, rowid, content, tags) "
                "VALUES ('delete', old.id, old.content, old.tags); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN "
                "INSERT INTO memories_fts(memories_fts, rowid, content, tags) "
                "VALUES ('delete', old.id, old.content, old.tags); "
                "INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags); END"
            )
        except sqlite3.OperationalError:
            pass
        with conn:
            yield conn
    finally:
        conn.close()


# -------------------------------------------------------------------------------- vectors & scoring
def tokenize(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) >= 2]


def char_ngrams(text: str, n: int = 3, max_grams: int = 300) -> List[str]:
    norm = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if len(norm) < n:
        return [f"c{n}:{norm}"] if norm else []
    grams = [f"c{n}:{norm[i:i + n]}" for i in range(len(norm) - n + 1)]
    return grams[:max_grams]


def sparse_tf(text: str) -> Dict[str, float]:
    """L2-normalized sublinear TF vector combining word tokens and character 3-grams."""
    feats = tokenize(text) + char_ngrams(text, 3)
    if not feats:
        return {}
    counts = collections.Counter(feats)
    vec = {k: 1.0 + math.log(c) for k, c in counts.items()}
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: round(v / norm, 6) for k, v in vec.items()}


def simhash_128(tf: Dict[str, float]) -> str:
    """Compute a 128-bit binary SimHash returned as 32 lowercase hex characters."""
    if not tf:
        return "0" * 32
    acc = [0.0] * 128
    for feat, weight in tf.items():
        digest = int.from_bytes(hashlib.blake2b(feat.encode("utf-8"), digest_size=16).digest(), "big")
        for bit in range(128):
            if (digest >> bit) & 1:
                acc[bit] += weight
            else:
                acc[bit] -= weight
    bits = 0
    for bit, val in enumerate(acc):
        if val >= 0.0:
            bits |= 1 << bit
    return f"{bits:032x}"


def simhash_similarity(hex_a: str, hex_b: str) -> float:
    if not hex_a or not hex_b:
        return 0.0
    try:
        dist = (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()
        return max(0.0, 1.0 - dist / 128.0)
    except ValueError:
        return 0.0


def cosine_sparse(a: Dict[str, float], b: Dict[str, float], idf: Optional[Dict[str, float]] = None) -> float:
    if not a or not b:
        return 0.0
    if idf is None:
        return sum(va * b.get(k, 0.0) for k, va in a.items())
    dot = 0.0
    na = 0.0
    nb = 0.0
    for k, va in a.items():
        w = idf.get(k, 1.0)
        wa = va * w
        na += wa * wa
        if k in b:
            dot += wa * (b[k] * w)
    for k, vb in b.items():
        wb = vb * idf.get(k, 1.0)
        nb += wb * wb
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom > 0 else 0.0


def weibull_decay(
    age_seconds: float,
    scale_days: float = 30.0,
    shape: float = 0.6,
    importance: float = 0.5,
    access_count: int = 0,
) -> float:
    """Weibull temporal survival factor in (0, 1]; importance and frequent access slow forgetting."""
    age_days = max(0.0, float(age_seconds)) / 86400.0
    if age_days == 0.0:
        return 1.0
    eff_scale = max(0.5, float(scale_days)) * (0.75 + float(importance)) * (1.0 + 0.25 * math.log1p(max(0, int(access_count))))
    return math.exp(-((age_days / eff_scale) ** max(0.1, float(shape))))


def mmr_rerank(
    candidates: List[Dict[str, Any]],
    limit: int,
    lambda_param: float = 0.7,
) -> List[Dict[str, Any]]:
    """Maximal Marginal Relevance diversity re-ranking over candidate dicts with `score`, `vec`, `simhash`."""
    if not candidates or limit <= 0:
        return []
    lam = max(0.0, min(1.0, float(lambda_param)))
    pool = list(candidates)
    selected: List[Dict[str, Any]] = []
    while pool and len(selected) < limit:
        best_idx = 0
        best_mmr = -1e18
        for i, cand in enumerate(pool):
            rel = cand["score"]
            if not selected:
                mmr = rel
            else:
                max_sim = max(
                    0.5 * cosine_sparse(cand["vec"], s["vec"]) + 0.5 * simhash_similarity(cand["simhash"], s["simhash"])
                    for s in selected
                )
                mmr = lam * rel - (1.0 - lam) * max_sim
            if mmr > best_mmr:
                best_mmr = mmr
                best_idx = i
        picked = pool.pop(best_idx)
        picked["mmr_score"] = round(best_mmr, 6)
        selected.append(picked)
    return selected


# -------------------------------------------------------------------------------- CRUD & query operations
def _normalize_triples(raw_triples: Any, subj: str = "", pred: str = "", obj: str = "") -> List[Tuple[str, str, str, float]]:
    out: List[Tuple[str, str, str, float]] = []
    if subj and pred and obj:
        out.append((subj.strip(), pred.strip(), obj.strip(), 1.0))
    for t in raw_triples or []:
        if isinstance(t, dict):
            s = str(t.get("subject") or t.get("s") or "").strip()
            p = str(t.get("predicate") or t.get("p") or "").strip()
            o = str(t.get("object") or t.get("o") or "").strip()
            conf = float(t.get("confidence", 1.0))
            if s and p and o:
                out.append((s, p, o, conf))
        elif isinstance(t, (list, tuple)) and len(t) >= 3:
            s, p, o = str(t[0]).strip(), str(t[1]).strip(), str(t[2]).strip()
            conf = float(t[3]) if len(t) > 3 else 1.0
            if s and p and o:
                out.append((s, p, o, conf))
    return out


def retain(
    session: Any,
    content: str,
    *,
    kind: str = "episode",
    tags: Optional[Iterable[str]] = None,
    importance: float = 0.5,
    triples: Optional[List[Any]] = None,
    source: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    norm_kind = str(kind or "episode").lower()
    if norm_kind not in KINDS:
        raise ToolError(f"kind must be one of: {', '.join(KINDS)}")
    clean_triples = _normalize_triples(triples)
    text = str(content or "").strip()
    if not text and clean_triples:
        text = "; ".join(f"{s} {p} {o}" for s, p, o, _c in clean_triples)
    if not text:
        raise ToolError("content or triples is required")
    norm_tags = [str(t).strip().lower() for t in (tags or []) if str(t).strip()]
    imp = max(0.0, min(1.0, float(importance)))
    ts = float(now if now is not None else time.time())
    index_text = " ".join([text] + norm_tags + [f"{s} {p} {o}" for s, p, o, _ in clean_triples])
    vec = sparse_tf(index_text)
    sh = simhash_128(vec)

    with _connect(session) as conn:
        cur = conn.execute(
            "INSERT INTO memories (kind, content, tags, importance, access_count, created_at, updated_at, last_accessed_at, source, tfidf_json, simhash_hex) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
            (norm_kind, text, json.dumps(norm_tags), imp, ts, ts, ts, source or str(getattr(session, "cwd", "")),
             json.dumps(vec), sh),
        )
        mid = int(cur.lastrowid)
        for s, p, o, conf in clean_triples:
            conn.execute(
                "INSERT INTO triples (memory_id, subject, predicate, object, confidence, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (mid, s, p, o, conf, ts),
            )
    return {"id": mid, "kind": norm_kind, "content": text, "tags": norm_tags, "importance": imp,
            "triples": len(clean_triples), "simhash": sh}


def recall(
    session: Any,
    query: str,
    *,
    limit: int = 5,
    kind: Optional[str] = None,
    mmr_lambda: float = 0.7,
    include_triples: bool = True,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    q = str(query or "").strip()
    if not q:
        raise ToolError("query is required")
    if not db_path(session).exists():
        return []
    ts = float(now if now is not None else time.time())
    q_tokens = tokenize(q)
    q_vec = sparse_tf(q)
    q_hash = simhash_128(q_vec)

    with _connect(session) as conn:
        sql = "SELECT id, kind, content, tags, importance, access_count, created_at, updated_at, last_accessed_at, tfidf_json, simhash_hex FROM memories"
        args: List[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            args.append(kind)
        rows = conn.execute(sql, args).fetchall()
        if not rows:
            return []

        triple_rows = conn.execute("SELECT memory_id, subject, predicate, object, confidence FROM triples").fetchall()
        triples_by_id: Dict[int, List[Dict[str, Any]]] = {}
        for mid, s, p, o, conf in triple_rows:
            triples_by_id.setdefault(int(mid), []).append({"subject": s, "predicate": p, "object": o, "confidence": conf})

        # Compute corpus IDF & BM25 stats
        n_docs = len(rows)
        df: Dict[str, int] = {}
        doc_tokens_map: Dict[int, List[str]] = {}
        doc_vecs: Dict[int, Dict[str, float]] = {}
        total_len = 0
        for r in rows:
            mid = int(r[0])
            vec = json.loads(r[9] or "{}")
            doc_vecs[mid] = vec
            for feat in vec:
                df[feat] = df.get(feat, 0) + 1
            toks = tokenize(r[2] + " " + " ".join(json.loads(r[3] or "[]")))
            doc_tokens_map[mid] = toks
            total_len += len(toks)
        avgdl = (total_len / n_docs) or 1.0
        idf = {k: math.log((n_docs + 1.0) / (c + 1.0)) + 1.0 for k, c in df.items()}

        fts_ranks: Dict[int, float] = {}
        if q_tokens:
            try:
                match = " OR ".join('"' + w.replace('"', "") + '"' for w in q_tokens)
                for rid, bm in conn.execute("SELECT rowid, bm25(memories_fts) FROM memories_fts WHERE memories_fts MATCH ?", (match,)):
                    fts_ranks[int(rid)] = (-float(bm)) / (1.0 + max(0.0, -float(bm)))
            except sqlite3.OperationalError:
                pass

        k1, b_param = 1.5, 0.75
        candidates: List[Dict[str, Any]] = []
        for r in rows:
            mid, r_kind, content, tags_json, imp, acc, created, updated, last_acc, _vj, sh = r
            mid = int(mid)
            toks = doc_tokens_map[mid]
            tf_counts = collections.Counter(toks)
            dl = len(toks) or 1
            bm25 = 0.0
            for qt in q_tokens:
                if qt in tf_counts:
                    f = tf_counts[qt]
                    tok_idf = idf.get(qt, 1.0)
                    bm25 += tok_idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b_param + b_param * (dl / avgdl)))
            bm25_norm = bm25 / (bm25 + 2.0) if bm25 > 0 else fts_ranks.get(mid, 0.0)
            vec = doc_vecs[mid]
            cos_sim = cosine_sparse(q_vec, vec, idf)
            sh_sim = simhash_similarity(q_hash, sh)

            tr_list = triples_by_id.get(mid, [])
            triple_boost = 0.0
            if tr_list and q_tokens:
                for tr in tr_list:
                    tr_toks = set(tokenize(f"{tr['subject']} {tr['predicate']} {tr['object']}"))
                    overlap = len(tr_toks & set(q_tokens))
                    if overlap:
                        triple_boost = max(triple_boost, min(0.35, 0.15 * overlap))

            rel = 0.45 * bm25_norm + 0.35 * cos_sim + 0.20 * sh_sim + triple_boost
            decay = weibull_decay(ts - float(last_acc or updated or created), importance=float(imp), access_count=int(acc))
            score = rel * (0.65 + 0.35 * decay) * (0.8 + 0.2 * float(imp))
            candidates.append({
                "id": mid,
                "kind": r_kind,
                "content": content,
                "tags": json.loads(tags_json or "[]"),
                "importance": float(imp),
                "access_count": int(acc),
                "created_at": float(created),
                "updated_at": float(updated),
                "last_accessed_at": float(last_acc),
                "decay": round(decay, 4),
                "relevance": round(rel, 4),
                "score": round(score, 6),
                "triples": tr_list if include_triples else [],
                "vec": vec,
                "simhash": sh,
            })

        candidates.sort(key=lambda c: c["score"], reverse=True)
        pool = candidates[:max(limit * 4, 25)]
        picked = mmr_rerank(pool, limit=limit, lambda_param=mmr_lambda)
        for item in picked:
            item.pop("vec", None)
            conn.execute("UPDATE memories SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?", (ts, item["id"]))
        return picked


def edit_memory(
    session: Any,
    memory_id: int,
    *,
    action: str = "update",
    content: Optional[str] = None,
    tags: Optional[List[str]] = None,
    importance: Optional[float] = None,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    if not db_path(session).exists():
        raise ToolError(f"memory {memory_id} not found")
    with _connect(session) as conn:
        row = conn.execute(
            "SELECT kind, content, tags, importance FROM memories WHERE id = ?", (int(memory_id),)
        ).fetchone()
        if not row:
            raise ToolError(f"memory {memory_id} not found")
        if action == "delete":
            conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
            return {"id": int(memory_id), "action": "delete"}
        if action != "update":
            raise ToolError("action must be update or delete")
        new_kind = str(kind or row[0]).lower()
        if new_kind not in KINDS:
            raise ToolError(f"kind must be one of: {', '.join(KINDS)}")
        new_content = str(content if content is not None else row[1]).strip()
        if not new_content:
            raise ToolError("content cannot be empty")
        new_tags = [str(t).strip().lower() for t in (tags if tags is not None else json.loads(row[2] or "[]")) if str(t).strip()]
        new_imp = max(0.0, min(1.0, float(importance if importance is not None else row[3])))
        vec = sparse_tf(new_content + " " + " ".join(new_tags))
        sh = simhash_128(vec)
        now = time.time()
        conn.execute(
            "UPDATE memories SET kind = ?, content = ?, tags = ?, importance = ?, updated_at = ?, tfidf_json = ?, simhash_hex = ? WHERE id = ?",
            (new_kind, new_content, json.dumps(new_tags), new_imp, now, json.dumps(vec), sh, int(memory_id)),
        )
        return {"id": int(memory_id), "action": "update", "kind": new_kind, "content": new_content,
                "tags": new_tags, "importance": new_imp}


def reflect_memories(session: Any, topic: Optional[str] = None, limit: int = 20, consolidate: bool = True) -> Dict[str, Any]:
    """Consolidate episodic memories and SPO triples into higher-level patterns."""
    if not db_path(session).exists():
        return {"entries": 0, "patterns": [], "reflection_id": None, "summary": "No memories stored yet."}
    with _connect(session) as conn:
        if topic:
            rows = conn.execute(
                "SELECT id, kind, content, tags, importance FROM memories WHERE content LIKE ? OR tags LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f"%{topic}%", f"%{topic}%", limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, kind, content, tags, importance FROM memories ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        triples = conn.execute("SELECT subject, predicate, object FROM triples ORDER BY id DESC LIMIT 100").fetchall()

    if not rows:
        return {"entries": 0, "patterns": [], "reflection_id": None, "summary": "No matching memories to reflect on."}

    tag_counts: collections.Counter[str] = collections.Counter()
    kind_counts: collections.Counter[str] = collections.Counter()
    entity_counts: collections.Counter[str] = collections.Counter()
    for _mid, k, _c, tjson, _imp in rows:
        kind_counts[k] += 1
        for t in json.loads(tjson or "[]"):
            tag_counts[t] += 1
    for s, p, o in triples:
        entity_counts[f"{s} -> {p} -> {o}"] += 1

    patterns = [f"Tags: {', '.join(f'#{t} ({n})' for t, n in tag_counts.most_common(6))}"] if tag_counts else []
    if entity_counts:
        patterns.append("Key triples: " + "; ".join(k for k, _n in entity_counts.most_common(5)))
    highlights = [str(r[2])[:120] for r in rows[:4]]
    summary = (
        f"Synthesized {len(rows)} memories ({dict(kind_counts)})."
        + ((" " + " | ".join(patterns)) if patterns else "")
        + (" Highlights: " + " ; ".join(highlights) if highlights else "")
    )
    ref_id = None
    if consolidate and len(rows) >= 2:
        ref = retain(
            session,
            summary,
            kind="reflection",
            tags=[t for t, _n in tag_counts.most_common(4)],
            importance=0.75,
        )
        ref_id = ref["id"]
    return {"entries": len(rows), "patterns": patterns, "reflection_id": ref_id, "summary": summary}


def stats(session: Any) -> Dict[str, Any]:
    p = db_path(session)
    if not p.exists():
        return {"memories": 0, "triples": 0, "by_kind": {}, "db_path": str(p)}
    with _connect(session) as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        triples = int(conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0])
        by_kind = {k: int(n) for k, n in conn.execute("SELECT kind, COUNT(*) FROM memories GROUP BY kind").fetchall()}
    return {"memories": total, "triples": triples, "by_kind": by_kind, "db_path": str(p)}


def clear_all(session: Any) -> int:
    if not db_path(session).exists():
        return 0
    with _connect(session) as conn:
        n = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        conn.execute("DELETE FROM triples")
        conn.execute("DELETE FROM memories")
    return n


def _tools(session: Any) -> Dict[str, ToolDef]:
    def do_retain(_id, p, signal=None, on_update=None, ctx=None):
        triples = _normalize_triples(p.get("triples"), str(p.get("subject") or ""), str(p.get("predicate") or ""), str(p.get("object") or ""))
        res = retain(
            session,
            str(p.get("content") or ""),
            kind=str(p.get("kind") or "episode"),
            tags=p.get("tags") or [],
            importance=float(p.get("importance") if p.get("importance") is not None else 0.5),
            triples=triples,
        )
        return text_result(f"Retained {res['kind']} #{res['id']}" + (f" with {res['triples']} triple(s)" if res["triples"] else "") + ".", res)

    def do_recall(_id, p, signal=None, on_update=None, ctx=None):
        hits = recall(
            session,
            str(p.get("query") or ""),
            limit=max(1, min(int(p.get("limit") or 5), 25)),
            kind=p.get("kind"),
            mmr_lambda=float(p.get("mmr_lambda") if p.get("mmr_lambda") is not None else 0.7),
        )
        if not hits:
            return text_result("No matching memories found.", {"count": 0, "results": []})
        rows = []
        for h in hits:
            tr_txt = ("  [" + "; ".join(f"{t['subject']} {t['predicate']} {t['object']}" for t in h["triples"]) + "]") if h["triples"] else ""
            rows.append(f"#{h['id']} ({h['kind']}, score={h['score']:.3f}, decay={h['decay']:.2f}) {h['content']}{tr_txt}")
        return text_result("\n".join(rows), {"count": len(hits), "results": hits})

    def do_reflect(_id, p, signal=None, on_update=None, ctx=None):
        res = reflect_memories(
            session,
            topic=p.get("topic"),
            limit=max(1, min(int(p.get("limit") or 20), 100)),
            consolidate=bool(p.get("consolidate", True)),
        )
        return text_result(res["summary"], res)

    def do_edit(_id, p, signal=None, on_update=None, ctx=None):
        if p.get("id") is None:
            raise ToolError("id is required")
        res = edit_memory(
            session,
            int(p["id"]),
            action=str(p.get("action") or "update").lower(),
            content=p.get("content"),
            tags=p.get("tags"),
            importance=p.get("importance"),
            kind=p.get("kind"),
        )
        return text_result(f"Memory #{res['id']} {res['action']}d.", res)

    def do_learn(_id, p, signal=None, on_update=None, ctx=None):
        lesson = str(p.get("lesson") or p.get("content") or "").strip()
        if not lesson:
            raise ToolError("lesson is required")
        trigger = str(p.get("context") or p.get("trigger") or "workflow").strip()
        triples = [(trigger, "teaches", lesson, 1.0)]
        res = retain(
            session,
            lesson,
            kind="lesson",
            tags=list(p.get("tags") or []) + ["lesson"],
            importance=float(p.get("importance") if p.get("importance") is not None else 0.8),
            triples=triples,
        )
        return text_result(f"Learned procedural lesson #{res['id']}: {lesson}", res)

    return {
        "memory_retain": ToolDef(
            name="memory_retain",
            label="Memory Retain",
            description="Store an episodic memory, fact, or SPO semantic triples in mnemopi.",
            parameters={"type": "object", "properties": {
                "content": {"type": "string"},
                "kind": {"type": "string", "enum": list(KINDS)},
                "tags": {"type": "array", "items": {"type": "string"}},
                "importance": {"type": "number"},
                "subject": {"type": "string"},
                "predicate": {"type": "string"},
                "object": {"type": "string"},
                "triples": {"type": "array"},
            }},
            execute=do_retain,
            prompt_snippet="Store durable episodes, facts, and semantic triples in mnemopi",
        ),
        "memory_recall": ToolDef(
            name="memory_recall",
            label="Memory Recall",
            description="Hybrid BM25 + TF-IDF/SimHash + Weibull decay + MMR recall from mnemopi.",
            parameters={"type": "object", "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "kind": {"type": "string", "enum": list(KINDS)},
                "mmr_lambda": {"type": "number"},
            }, "required": ["query"]},
            execute=do_recall,
            read_only=True,
            prompt_snippet="Recall relevant memories and semantic triples",
        ),
        "memory_reflect": ToolDef(
            name="memory_reflect",
            label="Memory Reflect",
            description="Synthesize and consolidate recent mnemopi memories into patterns.",
            parameters={"type": "object", "properties": {
                "topic": {"type": "string"},
                "limit": {"type": "integer"},
                "consolidate": {"type": "boolean"},
            }},
            execute=do_reflect,
        ),
        "memory_edit": ToolDef(
            name="memory_edit",
            label="Memory Edit",
            description="Update or delete a mnemopi memory entry by id.",
            parameters={"type": "object", "properties": {
                "id": {"type": "integer"},
                "action": {"type": "string", "enum": ["update", "delete"]},
                "content": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "importance": {"type": "number"},
                "kind": {"type": "string", "enum": list(KINDS)},
            }, "required": ["id"]},
            execute=do_edit,
        ),
        "learn": ToolDef(
            name="learn",
            label="Learn",
            description="Record a reusable procedural lesson in mnemopi.",
            parameters={"type": "object", "properties": {
                "lesson": {"type": "string"},
                "context": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "importance": {"type": "number"},
            }, "required": ["lesson"]},
            execute=do_learn,
            prompt_snippet="Record reusable procedural lessons",
        ),
    }


def _command(session: Any, args: str) -> str:
    parts = args.strip().split(" ", 1)
    sub = parts[0].lower() if parts and parts[0] else "stats"
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub == "stats":
        st = stats(session)
        return f"mnemopi: {st['memories']} memories, {st['triples']} triples ({st['by_kind'] or {}}) at {st['db_path']}"
    if sub == "search":
        if not rest:
            return "Usage: /mnemopi search <query>"
        hits = recall(session, rest, limit=8)
        if not hits:
            return f"No memories match '{rest}'."
        return "\n".join(f"#{h['id']} [{h['kind']}] score={h['score']:.3f} {h['content']}" for h in hits)
    if sub == "clear":
        n = clear_all(session)
        return f"Cleared {n} mnemopi memory record(s)."
    return "Usage: /mnemopi [stats|search <query>|clear]"


CAPABILITIES = [
    Capability(
        id="mnemopi",
        title="Mnemopi semantic memory",
        description="Episodic + SPO triple graph with TF-IDF/SimHash vectors, Weibull decay, and MMR recall.",
        inspired_by="Oh My Pi mnemopi",
        tools=_tools,
        commands=lambda s: {"mnemopi": ("Inspect, search, or clear mnemopi semantic memory", lambda a: _command(s, a))},
    )
]
