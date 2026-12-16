"""TOC-Guided Long-Document Retrieval（目录树引导长文档检索 · 类 PageIndex 架构）。

针对 >=80 页的超长技术报告、综述与专著教材（切块常达 1,000–4,500 条），
纯平铺向量召回容易丢失章节全局结构、漏掉目标章节内的核心段落。
本模块复用 SQLite 中已解析的层级 `sections` 目录树（零额外建库开销）：

1. 确定性章节号匹配（如「第 12 章」「Chapter 6」「Section 6.2」「Appendix C」→ 0 次 LLM 调用）；
2. 轻量 LLM 目录树剪枝（`trans_model`, `thinking=False`, ~0.4s，离线自动退回词法打分）锁定 1–3 个目标章节页码区间；
3. 章节页码区间内 BM25 粗筛 + Cross-Encoder 重排，定向捞回高相关章节证据并与全局检索融合。

对 <80 页的常规会议论文 0ms 额外开销。
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select

from app.core.config import settings
from app.core.llm import LLMError, gateway
from app.core.logger import get_logger
from app.db.models import Chunk, Document, Section
from app.db.session import SessionLocal
from app.rag.hybrid import BM25, Hit, _api_rerank, tokenize

log = get_logger(__name__)

MIN_LONG_DOC_PAGES = 80
MIN_SECTIONS = 6
MAX_TOC_ITEMS = 90
MAX_SPAN_PAGES = 28

_RE_EXPLICIT_CHAP = re.compile(
    r"(?:第\s*([0-9]+(?:\.[0-9]+)*|[一二三四五六七八九十]+)\s*[章节节回]"
    r"|(?:chapter|chap\.?|section|sec\.?|part)\s*([0-9]+(?:\.[0-9]+)*)"
    r"|(?:附录|appendix)\s*([A-Z](?:\.[0-9]+)?))",
    re.IGNORECASE,
)
_CN_NUM = {
    "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
    "十一": "11", "十二": "12", "十三": "13", "十四": "14", "十五": "15",
    "十六": "16", "十七": "17", "十八": "18", "十九": "19", "二十": "20",
}


def build_toc_entries(sections: list[dict[str, Any]], page_count: int) -> list[dict[str, Any]]:
    """把平铺的 Section 行转成带 [start_page, end_page] 页码区间的紧凑目录表。"""
    if not sections:
        return []
    ordered = sorted(sections, key=lambda s: (int(s.get("order_idx") or 0), int(s.get("page") or 1)))
    # 超长教材（如 541 页 501 节）优先取 level <= 2，保证目录树紧凑可一次送入模型
    if len(ordered) > MAX_TOC_ITEMS:
        lvl2 = [s for s in ordered if int(s.get("level") or 1) <= 2]
        if len(lvl2) >= MIN_SECTIONS:
            ordered = lvl2
    if len(ordered) > MAX_TOC_ITEMS:
        lvl1 = [s for s in ordered if int(s.get("level") or 1) <= 1]
        if len(lvl1) >= 4:
            ordered = lvl1
    ordered = ordered[:MAX_TOC_ITEMS]

    entries: list[dict[str, Any]] = []
    n = len(ordered)
    for i, s in enumerate(ordered):
        lvl = int(s.get("level") or 1)
        p_start = max(1, int(s.get("page") or 1))
        p_end = page_count
        for j in range(i + 1, n):
            nxt_lvl = int(ordered[j].get("level") or 1)
            nxt_p = max(1, int(ordered[j].get("page") or 1))
            if nxt_lvl <= lvl and nxt_p >= p_start:
                p_end = max(p_start, nxt_p)
                break
        p_end = min(page_count, p_start + MAX_SPAN_PAGES, max(p_start, p_end))
        entries.append({
            "idx": i + 1,
            "level": lvl,
            "title": str(s.get("title") or "").strip()[:120],
            "start": p_start,
            "end": p_end,
        })
    return entries


def _match_explicit_chapters(goal: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """确定性匹配问题里显式点名的章节号（第 12 章 / Section 6.2 / Appendix C）。"""
    matches = list(_RE_EXPLICIT_CHAP.finditer(goal or ""))
    if not matches:
        return []
    picked: list[dict[str, Any]] = []
    seen: set[int] = set()
    for m in matches:
        raw_num = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        num = _CN_NUM.get(raw_num, raw_num).upper()
        if not num:
            continue
        pat = re.compile(rf"^(?:chapter\s+|section\s+|appendix\s+)?{re.escape(num)}(?:[\s.:：\-]|$)", re.I)
        for e in entries:
            if e["idx"] in seen:
                continue
            if pat.search(e["title"]):
                seen.add(e["idx"])
                picked.append(e)
                if len(picked) >= 3:
                    return picked
    return picked


def _lexical_pick_entries(query: str, entries: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    """离线/兜底词法匹配：用问题词元与目录标题重叠度选出最相关章节。"""
    q_toks = set(tokenize(query))
    if not q_toks:
        return []
    scored: list[tuple[int, dict[str, Any]]] = []
    for e in entries:
        t_toks = set(tokenize(e["title"]))
        overlap = len(q_toks & t_toks)
        if overlap > 0:
            scored.append((overlap, e))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [e for _, e in scored[:limit]]


def select_toc_sections(goal: str, expanded_query: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为长文档问题定位 1–3 个最相关目录章节。"""
    if not entries:
        return []
    explicit = _match_explicit_chapters(goal, entries)
    if explicit:
        return explicit

    if gateway.route() == "cloud":
        toc_lines = [
            f"[{e['idx']}] L{e['level']} p{e['start']}-{e['end']}: {e['title']}"
            for e in entries
        ]
        try:
            data = gateway.chat_json(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是超长学术专著的目录导航器。根据用户问题，从目录树中挑选 1–3 个最可能包含答案的章节编号。"
                            "如果目录里没有任何章节与问题相关，返回空列表 []。只输出 JSON。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"【问题】{goal}\n"
                            f"【英文检索词】{expanded_query[:160]}\n\n"
                            f"【目录树】\n" + "\n".join(toc_lines) + "\n\n"
                            '输出 JSON：{"indices": [章节编号整数列表，最多3个]}'
                        ),
                    },
                ],
                temperature=0.0,
                max_tokens=100,
                model=settings.trans_model,
                thinking=False,
            )
            raw_idxs = data.get("indices") or []
            if isinstance(raw_idxs, list):
                by_idx = {e["idx"]: e for e in entries}
                picked: list[dict[str, Any]] = []
                seen: set[int] = set()
                for x in raw_idxs:
                    try:
                        xi = int(x)
                    except (TypeError, ValueError):
                        continue
                    if xi in by_idx and xi not in seen:
                        seen.add(xi)
                        picked.append(by_idx[xi])
                        if len(picked) >= 3:
                            break
                if picked:
                    return picked
        except LLMError as exc:
            log.debug("目录树 LLM 路由降级词法：%s", exc)

    return _lexical_pick_entries(f"{goal} {expanded_query}", entries, limit=3)


def toc_guided_hits(
    doc_id: str,
    goal: str,
    expanded_query: str,
    *,
    top_k: int = 5,
) -> tuple[list[Hit], dict[str, Any]]:
    """对单篇超长文档（>=80 页）执行目录树引导的章节定向检索。"""
    if not doc_id:
        return [], {}
    with SessionLocal() as db:
        doc = db.get(Document, doc_id)
        if not doc or (doc.page_count or 0) < MIN_LONG_DOC_PAGES:
            return [], {}
        sec_rows = db.execute(
            select(Section.level, Section.title, Section.page, Section.order_idx)
            .where(Section.doc_id == doc_id)
            .order_by(Section.order_idx, Section.page)
        ).all()
        if len(sec_rows) < MIN_SECTIONS:
            return [], {}
        sections = [
            {"level": r[0], "title": r[1], "page": r[2], "order_idx": r[3]}
            for r in sec_rows
        ]
        entries = build_toc_entries(sections, doc.page_count)
        picked = select_toc_sections(goal, expanded_query, entries)
        if not picked:
            return [], {}

        # 在锁定的章节页码区间内精准捞取原文片段
        page_conds = [Chunk.page.between(e["start"], e["end"]) for e in picked]
        chunk_rows = db.execute(
            select(Chunk.id, Chunk.doc_id, Chunk.idx, Chunk.page, Chunk.bbox, Chunk.text, Chunk.section_path, Chunk.kind)
            .where(Chunk.doc_id == doc_id, or_(*page_conds))
            .order_by(Chunk.page, Chunk.idx)
        ).all()
        doc_name = doc.filename or doc.title or doc_id
        doc_pages = doc.page_count

    if not chunk_rows:
        return [], {}

    # 章节内 BM25 粗筛到 Top-24，再走 Cross-Encoder 重排到 Top-K
    q_toks = tokenize(f"{goal} {expanded_query}")
    corpus = [tokenize((r[5] or "") + " " + (r[6] or "")) for r in chunk_rows]
    bm25 = BM25(corpus)
    scores = bm25.scores(q_toks) if q_toks else [0.0] * len(chunk_rows)
    ranked_idx = sorted(range(len(chunk_rows)), key=lambda i: scores[i], reverse=True)[:24]
    cands = [
        Hit(
            chunk_id=chunk_rows[i][0],
            doc_id=chunk_rows[i][1],
            doc_name=doc_name,
            page=chunk_rows[i][3],
            bbox=chunk_rows[i][4] or "0,0,0,0",
            text=chunk_rows[i][5] or "",
            section_path=chunk_rows[i][6] or "",
            kind=chunk_rows[i][7] or "text",
            score=float(scores[i]),
            sparse_score=float(scores[i]),
            idx=chunk_rows[i][2],
        )
        for i in ranked_idx
        if (chunk_rows[i][5] or "").strip()
    ]
    if not cands:
        return [], {}

    reranked = _api_rerank(expanded_query or goal, cands, top_k=top_k)
    final_hits = reranked if reranked else cands[:top_k]
    page_summary = ", ".join(f"p{e['start']}-{e['end']}" for e in picked)
    return final_hits, {
        "doc_pages": doc_pages,
        "sections": [e["title"][:48] for e in picked],
        "pages": page_summary,
        "added": len(final_hits),
    }
