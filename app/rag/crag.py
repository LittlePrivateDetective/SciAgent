"""CRAG（Corrective RAG）证据充足性门控。

在检索完成后、进入大模型生成前，对召回证据进行三态判定：
- sufficient   : 证据充分，0 额外延迟直接放行；
- ambiguous    : 证据相关度偏弱，触发一次去噪/扩搜补召（1-shot corrective retrieval）；
- insufficient : 补召后仍无有效证据，直接短路返回无引用拒答（符合 v4/v5 拒答契约，避免幻觉）。
"""
from __future__ import annotations

import re
from typing import Any

from app.rag.hybrid import tokenize

_STOPWORDS = {
    "什么", "如何", "怎么", "为什么", "哪些", "多少", "是否", "有没有", "请问",
    "这篇", "论文", "文献", "本文", "作者", "文章", "提出", "使用", "采用",
    "以及", "或者", "对比", "比较", "一下", "具体", "详细", "介绍", "说明",
    "what", "how", "why", "which", "does", "the", "and", "for", "with", "that", "this",
    "paper", "authors", "method", "model", "using", "used", "from", "into",
}
_ENTITY_RE = re.compile(r"\b[A-Z][A-Za-z0-9\-]{1,}\b|\b\d+(?:\.\d+)?%?\b")


def _extract_core_tokens(goal: str) -> set[str]:
    toks = [t for t in tokenize(goal or "") if len(t) >= 2 and t not in _STOPWORDS]
    return set(toks)


def _extract_entities(goal: str) -> set[str]:
    return {m.group(0).lower() for m in _ENTITY_RE.finditer(goal or "")}


def _hit_text(h: Any) -> str:
    if isinstance(h, dict):
        return f"{h.get('doc_name', '')} {h.get('section_path', '')} {h.get('text', '')}"
    return f"{getattr(h, 'doc_name', '')} {getattr(h, 'section_path', '')} {getattr(h, 'text', '')}"


def _hit_score(h: Any) -> float:
    if isinstance(h, dict):
        return float(h.get("score") or 0.0)
    return float(getattr(h, "score", 0.0) or 0.0)


def assess_evidence(
    goal: str,
    hits: list[Any],
    *,
    low_score: float = 0.14,
    ambiguous_score: float = 0.32,
) -> dict[str, Any]:
    """评估召回证据对当前问题的充足度。

    同时兼顾：
    1. 重排/混合最高分（top1 / top3 均值）；
    2. 问题核心词元在 Top-3 证据中的词法覆盖率；
    3. 显式专有名词/数字（如 TPU / ImageNet / 28.4）在证据中的命中率。
    """
    if not hits:
        return {
            "status": "insufficient",
            "confidence": 0.0,
            "top_score": 0.0,
            "overlap": 0.0,
            "entity_hit": 0.0,
            "reason": "未召回任何候选证据",
        }

    scores = [_hit_score(h) for h in hits[:3]]
    top_score = max(scores)
    avg3 = sum(scores) / len(scores)
    # 兼容 RRF 低量纲分数（~0.012–0.035）与 cross-encoder/local 分数（0–1）
    norm_top = min(top_score / 0.035, 1.0) if 0 < top_score <= 0.035 else min(top_score, 1.0)

    top_text = " ".join(_hit_text(h) for h in hits[:3])
    top_toks = set(tokenize(top_text))
    core_toks = _extract_core_tokens(goal)
    overlap = len(core_toks & top_toks) / max(len(core_toks), 1) if core_toks else 0.5

    ents = _extract_entities(goal)
    low_text = top_text.lower()
    entity_hit = (sum(1 for e in ents if e in low_text) / len(ents)) if ents else 1.0

    # 综合置信度
    conf = round(0.45 * norm_top + 0.35 * overlap + 0.20 * entity_hit, 4)

    # 判定规则：保守不误杀正常题，重点拦“既无实体命中又无词法覆盖”的纯噪声
    if ents and entity_hit == 0.0 and overlap < 0.20:
        return {
            "status": "insufficient",
            "confidence": conf,
            "top_score": round(top_score, 4),
            "overlap": round(overlap, 3),
            "entity_hit": round(entity_hit, 3),
            "reason": f"问题核心实体（{', '.join(sorted(ents)[:3])}）在召回证据中全部缺席且词法覆盖极低",
        }

    if norm_top < low_score and overlap < 0.15:
        return {
            "status": "insufficient",
            "confidence": conf,
            "top_score": round(top_score, 4),
            "overlap": round(overlap, 3),
            "entity_hit": round(entity_hit, 3),
            "reason": "召回得分与词法覆盖均低于阈值",
        }

    if (norm_top < ambiguous_score and overlap < 0.35) or (ents and entity_hit < 0.5 and overlap < 0.30):
        return {
            "status": "ambiguous",
            "confidence": conf,
            "top_score": round(top_score, 4),
            "overlap": round(overlap, 3),
            "entity_hit": round(entity_hit, 3),
            "reason": "证据相关度偏弱，触发扩搜补召",
        }

    return {
        "status": "sufficient",
        "confidence": conf,
        "top_score": round(top_score, 4),
        "overlap": round(overlap, 3),
        "entity_hit": round(entity_hit, 3),
        "reason": "证据充分",
    }


def build_corrective_query(goal: str) -> str:
    """为 ambiguous 状态构造去噪关键词补召查询。"""
    ents = sorted(_extract_entities(goal))
    toks = [t for t in tokenize(goal) if len(t) >= 2 and t not in _STOPWORDS]
    merged: list[str] = []
    for w in ents + toks:
        if w not in merged:
            merged.append(w)
    return " ".join(merged[:10]) or goal


def abstain_answer(goal: str, hits: list[Any] | None = None) -> str:
    """生成符合 v4/v5 拒答契约的无引用拒答句（严禁附带 [n] 编号）。"""
    ents = sorted(_extract_entities(goal))
    if ents:
        ent_str = "、".join(ents[:3])
        return f"现有文献证据中未提及与「{ent_str}」直接相关的信息，无法给出确切结论。"
    if hits:
        sec = ""
        h0 = hits[0]
        sec = (h0.get("section_path") if isinstance(h0, dict) else getattr(h0, "section_path", "")) or ""
        if sec:
            return f"现有检索片段（主要涉及「{sec.split('>')[-1].strip()[:32]}」）未提及该问题，无法确认。"
    return "现有文献证据中未提及该问题，无法给出确切答案。"
