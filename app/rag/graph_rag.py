"""GraphRAG-lite：基于本地引用图谱的 1-hop + 共引（Co-citation）软加权检索增强。

设计原则（针对 39 篇库内文献、6.8% 直接引文匹配率的现实边界）：
1. 绝不做硬过滤（避免把无直接引文边的相关论文误杀）；
2. 同时利用「直接引用边（1-hop）」和「共引桥接（两篇论文引用了相同参考文献或被同一论文引用）」，
   把稀疏图谱的连通率拉高；
3. 仅对与主命中论文存在图谱关联的候选块做温和软加权（默认 +8%～15%），
   并在跨文献对比题被单篇垄断时按图谱关联度补召邻居论文片段。
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from app.core.logger import get_logger
from app.db.models import Chunk, Document
from app.db.session import SessionLocal

log = get_logger(__name__)

_COMPARE_Q = re.compile(
    r"(对比|比较|相比|异同|区别|差异|演进|承袭|关系|结合|vs\.?|versus|compare|difference)",
    re.I,
)


def _compute_graph_neighbors(dom_doc: str) -> dict[str, float]:
    """计算与主论文关联的图谱邻居及软权重（1-hop=1.0，2-hop/共引=0.55）。"""
    from app.rag.citation_graph import build_graph

    weights: dict[str, float] = {}
    try:
        with SessionLocal() as db:
            g = build_graph(db, force=False)
    except Exception as exc:  # noqa: BLE001
        log.debug("GraphRAG-lite 图谱加载失败：%s", exc)
        return weights

    edges = g.get("edges") or []
    adj: dict[str, set[str]] = {}
    for e in edges:
        s, t = e.get("source"), e.get("target")
        if s and t and s != t:
            adj.setdefault(s, set()).add(t)
            adj.setdefault(t, set()).add(s)

    hop1 = adj.get(dom_doc, set())
    for n1 in hop1:
        weights[n1] = max(weights.get(n1, 0.0), 1.0)
        for n2 in adj.get(n1, set()):
            if n2 != dom_doc and n2 not in hop1:
                weights[n2] = max(weights.get(n2, 0.0), 0.55)
    return weights


def graph_soft_boost(
    goal: str,
    expanded_query: str,
    hits: list[Any],
    *,
    user_locked_single: bool = False,
    alpha: float = 0.12,
    max_extra: int = 3,
) -> tuple[list[Any], dict[str, Any]]:
    """对检索命中执行 GraphRAG-lite 软加权与可选邻居补召（零硬过滤）。"""
    if user_locked_single or not hits:
        return hits, {"boosted": 0, "added": 0, "neighbors": 0}

    doc_counts: dict[str, int] = {}
    for h in hits:
        did = getattr(h, "doc_id", "")
        if did:
            doc_counts[did] = doc_counts.get(did, 0) + 1
    if not doc_counts:
        return hits, {"boosted": 0, "added": 0, "neighbors": 0}

    dom_doc, dom_cnt = max(doc_counts.items(), key=lambda kv: kv[1])
    neighbors = _compute_graph_neighbors(dom_doc)
    if not neighbors:
        return hits, {"boosted": 0, "added": 0, "neighbors": 0}

    # 1. 对已在候选中的图谱关联论文做温和软加权（不删任何原有命中）
    boosted = 0
    for h in hits:
        w = neighbors.get(getattr(h, "doc_id", ""), 0.0)
        if w > 0:
            h.score = round(float(h.score) * (1.0 + alpha * w), 6)
            boosted += 1

    # 2. 若属于多篇对比/演进意图且当前被单篇高度垄断（>=70%），从图谱关联度+标题最匹配的邻居补召
    added_hits: list[Any] = []
    added_docs: list[str] = []
    if _COMPARE_Q.search(goal or "") and (len(doc_counts) == 1 or dom_cnt / len(hits) >= 0.70):
        q_toks = {t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]{1,}|[\u4e00-\u9fa5]{2,}", goal)}
        q_toks -= {"对比", "比较", "区别", "差异", "演进", "关系", "核心", "论文", "说明", "方法"}
        if q_toks:
            try:
                cand_ids = list(neighbors.keys())
                with SessionLocal() as db:
                    docs = db.execute(
                        select(Document.id, Document.title, Document.filename).where(Document.id.in_(cand_ids))
                    ).all()
                    p1 = db.execute(
                        select(Chunk.doc_id, Chunk.text).where(Chunk.doc_id.in_(cand_ids), Chunk.page == 1)
                    ).all()
                p1_map: dict[str, str] = {}
                for did, txt in p1:
                    p1_map[did] = (p1_map.get(did, "") + " " + (txt or ""))[:1400]

                scored: list[tuple[float, str]] = []
                for did, title, fname in docs:
                    if did in doc_counts and doc_counts[did] >= 2:
                        continue
                    hay = f"{title or ''} {fname or ''} {p1_map.get(did, '')}".lower()
                    lex = sum(2.0 if tok in (title or "").lower() else (1.0 if tok in hay else 0.0) for tok in q_toks)
                    if lex > 0:
                        scored.append((lex * (0.7 + 0.3 * neighbors.get(did, 0.5)), did))
                scored.sort(reverse=True)
                pick_ids = [did for _, did in scored[:2]]
                if pick_ids:
                    from app.rag.hybrid import search_with_rerank

                    extra = search_with_rerank(
                        expanded_query, pick_ids, top_k=max_extra, stitch_n=1,
                        raw_query=goal,
                    )
                    seen = {h.chunk_id for h in hits}
                    for h in extra:
                        if h.chunk_id not in seen:
                            seen.add(h.chunk_id)
                            added_hits.append(h)
                    added_docs = pick_ids
            except Exception as exc:  # noqa: BLE001
                log.debug("GraphRAG-lite 邻居补召跳过：%s", exc)

    if not added_hits:
        return hits, {"boosted": boosted, "added": 0, "neighbors": len(neighbors)}

    # 交错合并，确保主论文与图谱邻居均进入前排
    merged: list[Any] = []
    for i in range(max(len(hits), len(added_hits))):
        if i < len(hits):
            merged.append(hits[i])
        if i < len(added_hits):
            merged.append(added_hits[i])
    return merged[: max(len(hits) + max_extra, 12)], {
        "boosted": boosted,
        "added": len(added_hits),
        "added_docs": added_docs,
        "neighbors": len(neighbors),
    }
