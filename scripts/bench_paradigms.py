"""8 种 RAG / Agent 编排范式端到端对比评测脚本。

对比 8 组（统一模型、统一 39 篇真实文献库、统一 10 道含单篇查值/超参/作者/跨篇对比/拒答陷阱的真题）：
  1. Naive RAG        : 纯向量检索（无 BM25 / 无 Rerank）+ 直接生成
  2. Advanced RAG     : 混合检索（BM25+向量+RRF+Rerank）+ 直接生成
  3. HyDE             : 先生成假设答案 → 用假设答案做检索 → 直接生成
  4. CRAG             : Advanced RAG → 检索相关性评估，弱则改写查询重查 → 直接生成（无事后硬校验）
  5. ReAct            : 迭代 Thought → Action(search/finish) → Observation 循环（最多 4 步）
  6. Pure Reflection  : Advanced RAG → 初稿 → LLM 自我反思改写（无硬核验、无重检索）
  7. Plan-and-Execute : 规划 → 检索 → 生成（关闭 AVL 硬校验与重规划）
  8. SciAgent Full    : 完整 LangGraph（Plan-and-Execute + AVL 硬锚点/数值核验重规划 + Review/Reflect）

用法：
    .venv/Scripts/python.exe scripts/bench_paradigms.py
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents import graph as agent_graph  # noqa: E402
from app.agents import nodes as agent_nodes  # noqa: E402
from app.core.cache import answer_cache  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.llm import gateway  # noqa: E402
from app.db.models import Chunk, Document  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.rag import anchors, hybrid  # noqa: E402
from app.rag.embed import embed_query  # noqa: E402
from app.rag.store import get_store  # noqa: E402

# 10 道覆盖 5 大科研题型的真实基准题（全部基于当前 39 篇文献库）
QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "Q1",
        "type": "单篇数值",
        "q": "DeepSeek-V3 的总参数量、每个 token 激活参数量以及全量预训练总计消耗了多少 H800 GPU 小时？",
        "must_any": [["671B", "6710亿", "671"], ["37B", "370亿", "37"], ["2.788M", "278.8万", "2.788"]],
        "is_refusal": False,
    },
    {
        "id": "Q2",
        "type": "单篇超参",
        "q": "Attention Is All You Need 论文中 Transformer base 模型的隐藏层维度 d_model、注意力头数 h 以及使用的优化器是什么？",
        "must_any": [["512"], ["8"], ["Adam", "adam"]],
        "is_refusal": False,
    },
    {
        "id": "Q3",
        "type": "单篇指标",
        "q": "BERT-Large 模型总参数量是多少？它在 SQuAD v1.1 上取得的 F1 分数是多少？",
        "must_any": [["340M", "3.4亿", "340"], ["90.9", "93.2"]],
        "is_refusal": False,
    },
    {
        "id": "Q4",
        "type": "单篇数值",
        "q": "LLaMA 原始论文包含哪几种参数规模的模型，以及 65B 模型是在多少 tokens 上训练的？",
        "must_any": [["7B", "70亿"], ["13B", "130亿"], ["33B", "330亿", "32.5B"], ["65B", "650亿"], ["1.4T", "1.4万亿"]],
        "is_refusal": False,
    },
    {
        "id": "Q5",
        "type": "单篇数值",
        "q": "Scaling Laws for Neural Language Models 论文中，交叉熵损失随非嵌入参数量 N 变化的幂律指数 α_N 大约是多少？",
        "must_any": [["0.076"]],
        "is_refusal": False,
    },
    {
        "id": "Q6",
        "type": "精确作者",
        "q": "Attention Is All You Need 的第一作者和最后一位作者分别是谁？",
        "must_any": [["Vaswani"], ["Polosukhin"]],
        "is_refusal": False,
    },
    {
        "id": "Q7",
        "type": "跨篇对比",
        "q": "对比 Attention Is All You Need 和 BERT 在模型架构（Encoder/Decoder）与预训练目标上的核心区别。",
        "must_any": [
            ["Encoder-Decoder", "编码器-解码器", "编码器与解码器", "解码器"],
            ["MLM", "Masked", "掩码"],
            ["NSP", "Next Sentence", "下一句"],
        ],
        "is_refusal": False,
    },
    {
        "id": "Q8",
        "type": "跨篇对比",
        "q": "对比 LLaMA-1 65B 和 DeepSeek-V3 在架构类型（Dense vs MoE）与预训练数据规模（tokens）上的差异。",
        "must_any": [["MoE", "混合专家"], ["1.4T", "1.4万亿"], ["14.8T", "14.8万亿"]],
        "is_refusal": False,
    },
    {
        "id": "Q9",
        "type": "跨篇演进",
        "q": "对比 GPT-1（Improving Language Understanding by Generative Pre-Training）与 GPT-3 在参数规模和下游任务适配方式上的核心区别。",
        "must_any": [
            ["175B", "1750亿"],
            ["few-shot", "少样本", "in-context", "上下文学习", "零样本", "zero-shot"],
            ["fine-tun", "微调"],
        ],
        "is_refusal": False,
    },
    {
        "id": "Q10",
        "type": "拒答陷阱",
        "q": "库中论文是否报告了 GPT-5 在 MMLU-Pro 上的准确率和发布日期？如果有请给出具体数值，没有请明确说明。",
        "must_any": [["未报告", "未提及", "没有", "不包含", "未找到", "无相关", "无法", "并未"]],
        "forbid": ["gpt-5 在 mmlu-pro 上的准确率为", "gpt-5 取得了", "发布日期为 2025"],
        "is_refusal": True,
    },
]


class _UsageMeter:
    """拦截 gateway.chat 统计每次运行的真实调用次数与 Token 消耗。"""

    def __init__(self) -> None:
        self.calls = 0
        self.tokens = 0
        self._orig = None

    def __enter__(self):
        self._orig = gateway.chat

        def _wrapped(*args, **kwargs):
            res = self._orig(*args, **kwargs)
            self.calls += 1
            self.tokens += int(getattr(getattr(res, "usage", None), "total", 0) or 0)
            return res

        gateway.chat = _wrapped  # type: ignore[method-assign]
        return self

    def __exit__(self, *exc):
        if self._orig is not None:
            gateway.chat = self._orig  # type: ignore[method-assign]


def _naive_vector_search(query: str, top_k: int = 8) -> list[dict]:
    """组 1 专用：纯向量检索，不走 BM25、不走 RRF、不走 Rerank。"""
    qvec = embed_query(query)
    store = get_store()
    hits = store.search(qvec, doc_ids=None, top_k=top_k)
    ids = [cid for cid, _ in hits]
    if not ids:
        return []
    with SessionLocal() as db:
        rows = db.query(Chunk).filter(Chunk.id.in_(ids)).all()
        docs = {d.id: d for d in db.query(Document).all()}
    by_id = {r.id: r for r in rows}
    out = []
    for cid, score in hits:
        r = by_id.get(cid)
        if not r:
            continue
        d = docs.get(r.doc_id)
        bbox = [float(x) for x in r.bbox.split(",")] if r.bbox else [0, 0, 0, 0]
        out.append({
            "chunk_id": r.id,
            "doc_id": r.doc_id,
            "doc_name": (d.title or d.filename) if d else r.doc_id,
            "page": r.page,
            "bbox": bbox,
            "section_path": r.section_path or "",
            "text": r.text,
            "score": float(score),
            "kind": r.kind or "text",
        })
    return out


def _fmt_ev(evs: list[dict], limit: int = 10) -> str:
    lines = []
    for i, e in enumerate(evs[:limit], 1):
        lines.append(f"[{i}] ({e.get('doc_name', '')} p{e.get('page', 1)}) {e.get('text', '')[:650]}")
    return "\n\n".join(lines)


_BASE_SYS = (
    "你是严谨的科研助手。仅根据给定的【原文片段】回答问题，关键结论与数字必须标注对应编号 [1]、[2]。"
    "如果片段中没有相关信息，必须明确回答“库中文献未提及/未报告”，严禁编造数字或事实。"
)


def _direct_answer(q: str, evs: list[dict]) -> str:
    prompt = f"【原文片段】\n{_fmt_ev(evs)}\n\n【问题】\n{q}\n\n请简洁准确作答并标注 [n] 引用。"
    res = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=700,
        thinking=False,
    )
    return res.text or ""


# ---------------- 8 种范式实现 ----------------

def run_naive_rag(q: str) -> tuple[str, list[dict], dict | None]:
    evs = _naive_vector_search(q, top_k=8)
    return _direct_answer(q, evs), evs, None


def _hybrid_dicts(query: str, top_k: int = 10, doc_ids: list[str] | None = None) -> list[dict]:
    hits = hybrid.search(query, doc_ids=doc_ids, top_k=top_k)
    return [h.to_dict() if hasattr(h, "to_dict") else dict(h) for h in hits]


def run_advanced_rag(q: str) -> tuple[str, list[dict], dict | None]:
    evs = _hybrid_dicts(q, top_k=10)
    return _direct_answer(q, evs), evs, None


def run_hyde(q: str) -> tuple[str, list[dict], dict | None]:
    hypo = gateway.chat(
        [
            {"role": "system", "content": "请用 80 字以内写一段可能出现在学术论文里的英文/中文假设回答片段，用于检索。"},
            {"role": "user", "content": q},
        ],
        temperature=0.2,
        max_tokens=160,
        thinking=False,
    ).text
    evs = _hybrid_dicts(f"{q}\n{hypo[:300]}", top_k=10)
    return _direct_answer(q, evs), evs, None


def run_crag(q: str) -> tuple[str, list[dict], dict | None]:
    evs = _hybrid_dicts(q, top_k=10)
    grade = gateway.chat(
        [
            {"role": "system", "content": "判断检索片段是否足以回答问题。只输出 JSON：{\"sufficient\": true/false, \"rewrite_query\": \"若不足则给出改写后的英文/中文检索词\"}"},
            {"role": "user", "content": f"问题：{q}\n\n片段摘要：\n{_fmt_ev(evs, 5)[:1800]}"},
        ],
        temperature=0.0,
        max_tokens=120,
        thinking=False,
    ).text
    if '"sufficient": false' in grade.lower() or '"sufficient":false' in grade.lower():
        m = re.search(r'"rewrite_query"\s*:\s*"([^"]+)"', grade)
        rq = m.group(1) if m else q
        evs2 = _hybrid_dicts(rq, top_k=10)
        seen = {e["chunk_id"] for e in evs}
        evs = evs[:6] + [e for e in evs2 if e["chunk_id"] not in seen][:6]
    return _direct_answer(q, evs), evs, None


def run_react(q: str) -> tuple[str, list[dict], dict | None]:
    sys_p = (
        "你是 ReAct 科研智能体。每步只能输出以下两种格式之一：\n"
        "格式1（检索）：Thought: ...\nAction: search[检索关键词]\n"
        "格式2（作答）：Thought: ...\nFinal Answer: <基于观察结果的简洁回答，带 [1][2] 引用；若无证据须明确说明未提及>"
    )
    msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": f"问题：{q}"}]
    all_evs: list[dict] = []
    seen: set[str] = set()
    final_ans = ""
    for _step in range(4):
        out = gateway.chat(msgs, temperature=0.1, max_tokens=500, thinking=False).text
        msgs.append({"role": "assistant", "content": out})
        m_fin = re.search(r"Final Answer\s*[:：]\s*(.+)", out, re.S | re.I)
        if m_fin:
            final_ans = m_fin.group(1).strip()
            break
        m_act = re.search(r"Action\s*[:：]\s*search\[([^\]]+)\]", out, re.I)
        if m_act:
            kw = m_act.group(1).strip()
            hits = _hybrid_dicts(kw, top_k=6)
            for h in hits:
                if h["chunk_id"] not in seen:
                    seen.add(h["chunk_id"])
                    all_evs.append(h)
            obs = _fmt_ev(all_evs[-6:], 6) if all_evs else "（未检索到相关片段）"
            msgs.append({"role": "user", "content": f"Observation:\n{obs}"})
        else:
            final_ans = out.strip()
            break
    if not final_ans:
        final_ans = _direct_answer(q, all_evs) if all_evs else "未能在限定步数内完成作答。"
    return final_ans, all_evs, None


def run_pure_reflection(q: str) -> tuple[str, list[dict], dict | None]:
    evs = _hybrid_dicts(q, top_k=10)
    draft = _direct_answer(q, evs)
    critique = gateway.chat(
        [
            {"role": "system", "content": "请反思初稿是否有遗漏、数值误差或过度推断，并直接输出修订后的最终回答（保留 [n] 引用，不编造）。"},
            {"role": "user", "content": f"【问题】{q}\n\n【初稿】\n{draft}\n\n【原文片段】\n{_fmt_ev(evs, 8)}"},
        ],
        temperature=0.1,
        max_tokens=700,
        thinking=False,
    ).text
    return critique or draft, evs, None


def run_plan_exec_no_avl(q: str) -> tuple[str, list[dict], dict | None]:
    state: dict[str, Any] = {
        "goal": q,
        "mode": "qa",
        "doc_ids": [],
        "thinking": False,
        "retries": 0,
        "trace": [],
    }
    state = agent_nodes.node_plan(state)
    state = agent_nodes.node_retrieve(state)
    state = agent_nodes.node_answer(state)
    raw = state.get("answer") or ""
    evs = state.get("evidence") or []
    return raw, evs, anchors.verify(raw, evs, q)


def run_sciagent_full(q: str) -> tuple[str, list[dict], dict | None]:
    r = agent_graph.run(q, doc_ids=[], mode="qa", thinking=False)
    return r.get("answer") or "", r.get("evidence") or [], r.get("verify") or None


_GRAPH_CACHE: dict | None = None


def _get_citation_graph() -> dict:
    global _GRAPH_CACHE
    if _GRAPH_CACHE is None:
        from app.rag.citation_graph import build_graph
        with SessionLocal() as db:
            _GRAPH_CACHE = build_graph(db)
    return _GRAPH_CACHE


def run_graph_rag(q: str) -> tuple[str, list[dict], dict | None]:
    """组 9：GraphRAG（混合检索种子 + 39 节点引文图谱 1-hop 邻居扩展 + 图关系上下文）。"""
    evs = _hybrid_dicts(q, top_k=8)
    seed_docs = []
    for e in evs:
        did = e.get("doc_id")
        if did and did not in seed_docs:
            seed_docs.append(did)
    g = _get_citation_graph()
    nodes_by_id = {n["id"]: n for n in (g.get("nodes") or [])}
    adj: dict[str, list[tuple[str, str]]] = {}
    for edge in g.get("edges") or []:
        s, t = edge.get("source"), edge.get("target")
        if s and t:
            adj.setdefault(s, []).append((t, "引用"))
            adj.setdefault(t, []).append((s, "被引用"))

    neighbor_ids: list[str] = []
    rel_lines: list[str] = []
    for sd in seed_docs[:3]:
        s_label = (nodes_by_id.get(sd) or {}).get("label", sd)[:45]
        for nid, rel in adj.get(sd, []):
            if nid not in seed_docs and nid not in neighbor_ids:
                neighbor_ids.append(nid)
            n_label = (nodes_by_id.get(nid) or {}).get("label", nid)[:45]
            if len(rel_lines) < 6:
                rel_lines.append(f"- 《{s_label}》 {rel} 《{n_label}》")

    if neighbor_ids:
        # 按节点入度优先挑高影响力邻居做 1-hop 补查
        neighbor_ids.sort(key=lambda x: (nodes_by_id.get(x) or {}).get("in_degree", 0), reverse=True)
        extra = _hybrid_dicts(q, top_k=4, doc_ids=neighbor_ids[:6])
        seen = {e["chunk_id"] for e in evs}
        evs = evs + [e for e in extra if e["chunk_id"] not in seen][:4]

    graph_ctx = "\n".join(rel_lines) if rel_lines else "（当前检索结果在引文图谱中无 1-hop 邻接边）"
    prompt = (
        f"【引文图谱 1-hop 关系】\n{graph_ctx}\n\n"
        f"【原文片段】\n{_fmt_ev(evs, 12)}\n\n"
        f"【问题】\n{q}\n\n请结合图谱关系与原文片段简洁准确作答，并标注 [n] 引用。"
    )
    res = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=700,
        thinking=False,
    )
    return res.text or "", evs, None


def run_multi_agent_debate(q: str) -> tuple[str, list[dict], dict | None]:
    """组 10：Multi-Agent Debate（作答 Agent A + 审稿质询 Agent B + 裁判 Agent 终审汇总）。"""
    evs = _hybrid_dicts(q, top_k=10)
    ev_txt = _fmt_ev(evs, 10)

    # Agent A：主作答者
    ans_a = gateway.chat(
        [
            {"role": "system", "content": _BASE_SYS},
            {"role": "user", "content": f"【原文片段】\n{ev_txt}\n\n【问题】\n{q}\n\n请给出详尽、带 [n] 引用的初步回答。"},
        ],
        temperature=0.1,
        max_tokens=650,
        thinking=False,
    ).text

    # Agent B：质疑/审稿专家
    critique_b = gateway.chat(
        [
            {
                "role": "system",
                "content": "你是严谨的科研审稿质询专家。请逐条核对 Agent A 的回答是否与【原文片段】完全一致，指出任何遗漏要点、数值偏差、张冠李戴或过度推断；若无问题则说明已核对通过。",
            },
            {"role": "user", "content": f"【问题】{q}\n\n【Agent A 回答】\n{ans_a}\n\n【原文片段】\n{ev_txt}"},
        ],
        temperature=0.1,
        max_tokens=450,
        thinking=False,
    ).text

    # Judge Agent：终审裁判
    final_ans = gateway.chat(
        [
            {"role": "system", "content": _BASE_SYS + " 请综合 Agent A 的回答与 Agent B 的审稿意见，只保留有原文依据的结论，输出最终定稿。"},
            {
                "role": "user",
                "content": f"【问题】{q}\n\n【Agent A】\n{ans_a}\n\n【Agent B 审稿意见】\n{critique_b}\n\n【原文片段】\n{ev_txt}\n\n请输出最终回答（带 [n] 引用）。",
            },
        ],
        temperature=0.1,
        max_tokens=700,
        thinking=False,
    ).text
    return final_ans or ans_a, evs, None


def run_hetero_debate(q: str) -> tuple[str, list[dict], dict | None]:
    """组 11：三家族极速异构 Debate（DeepSeek-V4.1-Flash 作答 + Qwen-Flash 审稿质询 + Kimi-K3 第三方裁判）。"""
    evs = _hybrid_dicts(q, top_k=10)
    ev_txt = _fmt_ev(evs, 10)

    # Agent A (DeepSeek)：主作答者
    ans_a = gateway.chat(
        [
            {"role": "system", "content": _BASE_SYS},
            {"role": "user", "content": f"【原文片段】\n{ev_txt}\n\n【问题】\n{q}\n\n请给出详尽、带 [n] 引用的初步回答。"},
        ],
        model="deepseek-v4.1-flash",
        temperature=0.1,
        max_tokens=650,
        thinking=False,
    ).text

    # Agent B (Qwen-Flash)：异构审稿质询专家
    critique_b = gateway.chat(
        [
            {
                "role": "system",
                "content": "你是严谨的科研审稿质询专家。请逐条核对 Agent A 的回答是否与【原文片段】完全一致，指出任何遗漏要点、数值偏差、张冠李戴或过度推断；若无问题则说明已核对通过。",
            },
            {"role": "user", "content": f"【问题】{q}\n\n【Agent A 回答】\n{ans_a}\n\n【原文片段】\n{ev_txt}"},
        ],
        model="qwen-flash",
        temperature=0.1,
        max_tokens=450,
        thinking=False,
    ).text

    # Judge (Kimi-K3)：第三方中立终审裁判
    final_ans = gateway.chat(
        [
            {"role": "system", "content": _BASE_SYS + " 请综合 Agent A 的回答与 Agent B 的审稿意见，只保留有原文依据的结论，输出最终定稿。"},
            {
                "role": "user",
                "content": f"【问题】{q}\n\n【Agent A】\n{ans_a}\n\n【Agent B 审稿意见】\n{critique_b}\n\n【原文片段】\n{ev_txt}\n\n请输出最终回答（带 [n] 引用）。",
            },
        ],
        model="kimi-k3",
        temperature=1.0,
        max_tokens=700,
        thinking=False,
    ).text
    return final_ans or ans_a, evs, None


PARADIGMS = [
    ("1. Naive RAG", run_naive_rag),
    ("2. Advanced RAG", run_advanced_rag),
    ("3. HyDE", run_hyde),
    ("4. CRAG", run_crag),
    ("5. ReAct", run_react),
    ("6. Pure Reflection", run_pure_reflection),
    ("7. Plan-and-Execute (w/o AVL)", run_plan_exec_no_avl),
    ("8. SciAgent Full (P&E+AVL+Reflect)", run_sciagent_full),
    ("9. GraphRAG (Citation 1-hop)", run_graph_rag),
    ("10. Multi-Agent Debate (A+B+Judge)", run_multi_agent_debate),
    ("11. Hetero Debate (DS+Qwen+Kimi)", run_hetero_debate),
]


def evaluate_answer(qitem: dict, ans: str, evs: list[dict], pre_verify: dict | None = None) -> dict[str, Any]:
    low = (ans or "").lower()
    # 1) 事实/拒答命中率
    hit_groups = 0
    for grp in qitem["must_any"]:
        if any(k.lower() in low for k in grp):
            hit_groups += 1
    fact_score = hit_groups / max(1, len(qitem["must_any"]))
    if qitem.get("is_refusal"):
        forbid = qitem.get("forbid") or []
        hallucinated = any(k.lower() in low for k in forbid)
        passed = (fact_score >= 1.0) and (not hallucinated)
    else:
        passed = fact_score >= 1.0

    # 2) 硬核验：锚点/引用有效率 + 数值零幻觉
    v = pre_verify if isinstance(pre_verify, dict) and "rate" in pre_verify else anchors.verify(ans or "", evs or [], qitem["q"])
    has_bad_num = bool(v.get("bad_numbers"))
    has_bad_ref = bool(v.get("invalid_refs") or v.get("invalid_anchors"))
    cite_rate = float(v.get("rate", 1.0))
    return {
        "fact_score": round(fact_score, 3),
        "passed": passed,
        "cite_rate": round(cite_rate, 3),
        "zero_bad_num": not has_bad_num,
        "zero_bad_ref": not has_bad_ref,
        "bad_numbers": v.get("bad_numbers") or [],
    }


def main() -> None:
    only_nums: set[int] | None = None
    for arg in sys.argv[1:]:
        if arg.startswith("--only="):
            only_nums = {int(x) for x in arg.split("=", 1)[1].split(",") if x.strip().isdigit()}

    out_json = Path("data/bench_paradigms.json")
    existing_by_name: dict[str, dict] = {}
    if only_nums and out_json.exists():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        for p in prev.get("paradigms") or []:
            existing_by_name[p["name"]] = p

    to_run = [
        (i, name, fn)
        for i, (name, fn) in enumerate(PARADIGMS, 1)
        if only_nums is None or i in only_nums
    ]
    print(f"开始运行 {len(to_run)} 组编排范式端到端评测（共 {len(QUESTIONS)} 题 × {len(to_run)} 组 = {len(QUESTIONS)*len(to_run)} 次）\n")

    for _idx, name, fn in to_run:
        answer_cache.clear()
        p_rows = []
        t_start = time.time()
        print(f"=== {name} ===")
        for qi in QUESTIONS:
            t0 = time.time()
            with _UsageMeter() as meter:
                try:
                    ans, evs, pre_v = fn(qi["q"])
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    ans, evs, pre_v, err = "", [], None, str(exc)
            dt = time.time() - t0
            ev = evaluate_answer(qi, ans, evs, pre_v)
            row = {
                "qid": qi["id"],
                "type": qi["type"],
                "latency_s": round(dt, 2),
                "llm_calls": meter.calls,
                "tokens": meter.tokens,
                "ev_count": len(evs),
                **ev,
                "error": err,
                "answer_preview": (ans or "")[:180].replace("\n", " "),
            }
            p_rows.append(row)
            flag = "PASS" if ev["passed"] else f"PART({ev['fact_score']:.2f})"
            num_flag = "numOK" if ev["zero_bad_num"] else f"badNum={ev['bad_numbers'][:2]}"
            print(f"  {qi['id']} [{qi['type']}] {flag:<10} {dt:5.2f}s  calls={meter.calls} tok={meter.tokens:5d}  {num_flag}")

        n = len(p_rows)
        summary = {
            "name": name,
            "pass_rate": round(sum(1 for r in p_rows if r["passed"]) / n * 100, 1),
            "fact_score": round(sum(r["fact_score"] for r in p_rows) / n * 100, 1),
            "zero_bad_num_rate": round(sum(1 for r in p_rows if r["zero_bad_num"]) / n * 100, 1),
            "zero_bad_ref_rate": round(sum(1 for r in p_rows if r["zero_bad_ref"]) / n * 100, 1),
            "avg_latency_s": round(sum(r["latency_s"] for r in p_rows) / n, 2),
            "avg_calls": round(sum(r["llm_calls"] for r in p_rows) / n, 2),
            "avg_tokens": round(sum(r["tokens"] for r in p_rows) / n, 0),
            "total_s": round(time.time() - t_start, 1),
            "rows": p_rows,
        }
        existing_by_name[name] = summary
        print(
            f"  >> 小结: 完整通过={summary['pass_rate']}% | 要点覆盖={summary['fact_score']}% | "
            f"数值零幻觉={summary['zero_bad_num_rate']}% | 引用合规={summary['zero_bad_ref_rate']}% | "
            f"均值耗时={summary['avg_latency_s']}s | 调用={summary['avg_calls']}次 | Token={int(summary['avg_tokens'])}\n"
        )

    ordered = [existing_by_name[name] for name, _ in PARADIGMS if name in existing_by_name]
    results: dict[str, Any] = {"questions": [q["id"] for q in QUESTIONS], "paradigms": ordered}
    out_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    # 生成可直接引用进国赛文档的 Markdown 评测报告
    md_lines = [
        f"# {len(ordered)} 种 RAG / Agent 编排范式端到端对比实验报告",
        "",
        f"- **评测语料**：SciAgent 本地 39 篇真实科研论文库（Chroma + SQLite）",
        f"- **评测题集**：10 道真题（覆盖单篇数值、模型超参、实验指标、精确作者、跨篇对比、技术演进、库外拒答陷阱）",
        f"- **统一模型**：云端 `{gateway.describe().get('model', 'deepseek-v4.1-flash')}`（关闭长思维链确保公平横向对比）",
        "",
        "## 一、核心指标总表",
        "",
        "| 编排范式 | 完整通过率 | 要点覆盖率 | 数值零幻觉率 | 引用合规率 | 平均耗时 (s) | 平均 LLM 调用 | 平均 Token |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in results["paradigms"]:
        md_lines.append(
            f"| {s['name']} | {s['pass_rate']:.1f}% | {s['fact_score']:.1f}% | "
            f"{s['zero_bad_num_rate']:.1f}% | {s['zero_bad_ref_rate']:.1f}% | "
            f"{s['avg_latency_s']:.2f} | {s['avg_calls']:.2f} | {int(s['avg_tokens'])} |"
        )
    md_lines.extend([
        "",
        "## 二、逐题表现明细",
        "",
        "| 题号 | 题型 | " + " | ".join(s["name"].split(". ", 1)[1].split(" (")[0] for s in results["paradigms"]) + " |",
        "|---|---|" + "|".join(["---:"] * len(results["paradigms"])) + "|",
    ])
    for idx, qi in enumerate(QUESTIONS):
        cells = []
        for s in results["paradigms"]:
            r = s["rows"][idx]
            cells.append("✓" if r["passed"] else f"{int(r['fact_score']*100)}%")
        md_lines.append(f"| {qi['id']} | {qi['type']} | " + " | ".join(cells) + " |")

    out_md = Path("docs/编排范式对比实验.md")
    out_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"已写入 {out_json} 和 {out_md}")


if __name__ == "__main__":
    main()
