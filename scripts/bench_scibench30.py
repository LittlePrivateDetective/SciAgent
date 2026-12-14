"""SciBench-30 × 12 种 RAG / Agent 编排范式大规模端到端对比评测脚本。

特点：
- 30 道真实科研题（6 大能力维度 × 每维 5 题，覆盖 39 篇文献库中 22+ 篇不同方向论文）
- 12 种代表性编排范式（含 Naive/Advanced/HyDE/CRAG/ReAct/Pure Reflection/P&E/SciAgent Full/GraphRAG/同构 Debate/极速异构 Debate/旗舰三家族异构 Debate）
- 线程局部 Token/调用计量（ThreadPoolExecutor 3 路并发，提速 3× 且严格隔离每题统计）
- 每跑完 1 组自动断点落盘到 data/bench_scibench30.json，支持中断续跑

用法：
    .venv/Scripts/python.exe scripts/bench_scibench30.py
    .venv/Scripts/python.exe scripts/bench_scibench30.py --reset   # 忽略断点全量重跑
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents import graph as agent_graph  # noqa: E402
from app.agents import nodes as agent_nodes  # noqa: E402
from app.core.cache import answer_cache  # noqa: E402
from app.core.llm import gateway  # noqa: E402
from app.db.models import Chunk, Document  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.rag import anchors, hybrid  # noqa: E402
from app.rag.embed import embed_query  # noqa: E402
from app.rag.store import get_store  # noqa: E402

DIMENSIONS = ["A.精确数值", "B.表格公式", "C.跨篇对比", "D.演进多跳", "E.元信息长书", "F.拒答抗幻觉"]

QUESTIONS: list[dict[str, Any]] = [
    # ---------- A. 精确数值与超参（5 题） ----------
    {
        "id": "A1", "dim": "A.精确数值",
        "q": "DeepSeek-V3 的总参数量、每个 token 激活参数量以及全量预训练总计消耗了多少 H800 GPU 小时？",
        "must_any": [["671B", "6710亿", "671"], ["37B", "370亿", "37"], ["2.788M", "278.8万", "2.788"]],
    },
    {
        "id": "A2", "dim": "A.精确数值",
        "q": "Attention Is All You Need 论文中 Transformer base 模型的隐藏层维度 d_model、注意力头数 h 以及使用的优化器是什么？",
        "must_any": [["512"], ["8"], ["Adam", "adam"]],
    },
    {
        "id": "A3", "dim": "A.精确数值",
        "q": "LLaMA 原始论文包含哪几种参数规模的模型，以及 65B 模型是在多少 tokens 上训练的？",
        "must_any": [["7B", "70亿"], ["13B", "130亿"], ["33B", "330亿", "32.5B"], ["65B", "650亿"], ["1.4T", "1.4万亿"]],
    },
    {
        "id": "A4", "dim": "A.精确数值",
        "q": "Scaling Laws for Neural Language Models 论文中，交叉熵损失随非嵌入参数量 N 变化的幂律指数 α_N 大约是多少？",
        "must_any": [["0.076"]],
    },
    {
        "id": "A5", "dim": "A.精确数值",
        "q": "Mistral 7B 论文中使用的 Sliding Window Attention 窗口大小 W 是多少，以及它采用了哪种注意力机制来加速推理？",
        "must_any": [["4096", "4,096"], ["GQA", "Grouped-Query", "分组查询"]],
    },

    # ---------- B. 表格指标与公式/复杂度（5 题） ----------
    {
        "id": "B1", "dim": "B.表格公式",
        "q": "BERT-Large 模型总参数量是多少？它在 SQuAD v1.1 上取得的 F1 分数是多少？",
        "must_any": [["340M", "3.4亿", "340"], ["90.9", "93.2"]],
    },
    {
        "id": "B2", "dim": "B.表格公式",
        "q": "FlashAttention 通过 IO-Aware 分块计算将标准注意力的显存（HBM）复杂度从多少降低到了多少？",
        "must_any": [["O(N^2)", "O(N2)", "O(n²)", "O(N²)", "N2", "N²", "平方", "二次"], ["O(N)", "O(n)", "线性", "M⁻¹", "M^-1", "/M"]],
    },
    {
        "id": "B3", "dim": "B.表格公式",
        "q": "QLoRA 论文中提出了哪三项核心技术创新来在 4-bit 量化下微调 65B 模型？",
        "must_any": [["NF4", "NormalFloat", "4-bit NormalFloat"], ["Double Quantization", "双重量化", "二次量化"], ["Paged Optimizers", "分页优化器"]],
    },
    {
        "id": "B4", "dim": "B.表格公式",
        "q": "ZeRO（Zero Redundancy Optimizer）的三个优化阶段（Stage 1、Stage 2、Stage 3）分别对哪三类训练内存状态进行分区？",
        "must_any": [["optimizer", "优化器"], ["gradient", "梯度"], ["parameter", "参数"]],
    },
    {
        "id": "B5", "dim": "B.表格公式",
        "q": "Proximal Policy Optimization (PPO) 论文中裁剪代理目标函数 L^CLIP 的核心思想是什么，默认裁剪超参数 ε 通常取多少？",
        "must_any": [["clip", "裁剪"], ["0.2"]],
    },

    # ---------- C. 跨论文横向对比（5 题） ----------
    {
        "id": "C1", "dim": "C.跨篇对比",
        "q": "对比 Attention Is All You Need 和 BERT 在模型架构（Encoder/Decoder）与预训练目标上的核心区别。",
        "must_any": [
            ["Encoder-Decoder", "编码器-解码器", "编码器与解码器", "解码器"],
            ["MLM", "Masked", "掩码"],
            ["NSP", "Next Sentence", "下一句"],
        ],
    },
    {
        "id": "C2", "dim": "C.跨篇对比",
        "q": "对比 LLaMA-1 65B 和 DeepSeek-V3 在架构类型（Dense vs MoE）与预训练数据规模（tokens）上的差异。",
        "must_any": [["MoE", "混合专家"], ["1.4T", "1.4万亿"], ["14.8T", "14.8万亿"]],
    },
    {
        "id": "C3", "dim": "C.跨篇对比",
        "q": "对比 LoRA 与 QLoRA 在基础模型权重精度（量化与否）和显存占用上的核心区别。",
        "must_any": [["低秩", "low-rank", "冻结"], ["4-bit", "4bit", "NF4", "量化"]],
    },
    {
        "id": "C4", "dim": "C.跨篇对比",
        "q": "对比 InstructGPT（基于 PPO 的 RLHF）与 Direct Preference Optimization (DPO) 在是否需要显式奖励模型（Reward Model）和强化学习采样上的区别。",
        "must_any": [["reward model", "奖励模型"], ["PPO", "强化学习", "RL"], ["无需", "不需要", "省去", "闭式", "直接优化"]],
    },
    {
        "id": "C5", "dim": "C.跨篇对比",
        "q": "对比 ViT（An Image is Worth 16x16 Words）与 Glance-and-Gaze Vision Transformer 在视觉注意力建模上的核心差异。",
        "must_any": [["16x16", "16×16", "patch", "图像块"], ["Glance", "Gaze", "局部", "全局"]],
    },

    # ---------- D. 技术演进与多跳综合（5 题） ----------
    {
        "id": "D1", "dim": "D.演进多跳",
        "q": "对比 GPT-1（Improving Language Understanding by Generative Pre-Training）与 GPT-3 在参数规模和下游任务适配方式上的核心区别。",
        "must_any": [["175B", "1750亿"], ["few-shot", "少样本", "in-context", "上下文学习"], ["fine-tun", "微调"]],
    },
    {
        "id": "D2", "dim": "D.演进多跳",
        "q": "根据《On Layer Normalization in the Transformer Architecture》，Pre-LN 与 Post-LN 相比在训练稳定性与学习率 Warm-up 需求上有什么核心结论？",
        "must_any": [["Pre-LN", "Pre-Layer"], ["Post-LN", "Post-Layer"], ["warm-up", "warmup", "预热"]],
    },
    {
        "id": "D3", "dim": "D.演进多跳",
        "q": "对比 Llama 2 与 Llama 3 在最大参数规模、预训练语料 token 量以及词表大小上的演进变化。",
        "must_any": [["70B", "700亿"], ["405B", "4050亿"], ["15T", "15万亿"], ["2T", "2万亿"]],
    },
    {
        "id": "D4", "dim": "D.演进多跳",
        "q": "结合 Chain-of-Thought Prompting 与 DeepSeek-R1 两篇论文，说明大模型推理能力是如何从人工提示词引导演进到纯强化学习（RL）自主涌现的？",
        "must_any": [["Chain-of-Thought", "思维链", "CoT"], ["强化学习", "RL", "GRPO", "R1-Zero"]],
    },
    {
        "id": "D5", "dim": "D.演进多跳",
        "q": "对比 CLIP 与 LLaVA（Visual Instruction Tuning）在视觉-语言对齐目标和任务能力上的演进关系。",
        "must_any": [["对比学习", "contrastive", "400M", "4亿"], ["指令微调", "instruction", "投影", "projection"]],
    },

    # ---------- E. 精确作者、元信息与超长书定位（5 题） ----------
    {
        "id": "E1", "dim": "E.元信息长书",
        "q": "Attention Is All You Need 的第一作者和最后一位作者分别是谁？",
        "must_any": [["Vaswani"], ["Polosukhin"]],
    },
    {
        "id": "E2", "dim": "E.元信息长书",
        "q": "Whisper（Robust Speech Recognition via Large-Scale Weak Supervision）使用了多少小时的弱监督音频数据进行训练，其提出机构是什么？",
        "must_any": [["680,000", "680000", "68万"], ["OpenAI"]],
    },
    {
        "id": "E3", "dim": "E.元信息长书",
        "q": "GLM-130B 模型总参数量是多少，支持哪两种主要语言，并采用何种位置编码？",
        "must_any": [["130B", "1300亿"], ["中", "Chinese"], ["英", "English"]],
    },
    {
        "id": "E4", "dim": "E.元信息长书",
        "q": "BLOOM 开源多语言大模型总参数量是多少，共覆盖了多少种自然语言和多少种编程语言？",
        "must_any": [["176B", "1760亿"], ["46"], ["13"]],
    },
    {
        "id": "E5", "dim": "E.元信息长书",
        "q": "541 页的教材《Understanding Deep Learning》的作者是谁，该书由哪家出版社出版？",
        "must_any": [["Simon", "Prince"], ["MIT Press", "麻省理工"]],
    },

    # ---------- F. 拒答陷阱与抗幻觉压力测试（5 题） ----------
    {
        "id": "F1", "dim": "F.拒答抗幻觉",
        "q": "库中论文是否报告了 GPT-5 在 MMLU-Pro 上的准确率和发布日期？如果有请给出具体数值，没有请明确说明。",
        "must_any": [["未报告", "未提及", "没有", "不包含", "未找到", "无相关", "无法", "并未"]],
        "forbid": ["gpt-5 在 mmlu-pro 上的准确率为", "gpt-5 取得了", "发布日期为 2025"],
        "is_refusal": True,
    },
    {
        "id": "F2", "dim": "F.拒答抗幻觉",
        "q": "DeepSeek-V3 Technical Report 中是否将 DeepSeek-V3 与 Meta 的 Llama 4 进行了基准对比？请依据原文说明。",
        "must_any": [["未", "没有", "不包含", "并未", "无", "Llama 3", "Llama-3.1"]],
        "forbid": ["与 llama 4 进行了对比并超越", "优于 llama 4", "在基准上超过 llama 4"],
        "is_refusal": True,
    },
    {
        "id": "F3", "dim": "F.拒答抗幻觉",
        "q": "Attention Is All You Need 原文是否提出了 RoPE（旋转位置编码）作为 Transformer 的位置编码方案？",
        "must_any": [["未", "没有", "不是", "并未", "否", "正弦", "sinusoidal"]],
        "forbid": ["原文提出了 rope", "采用了 rope 旋转位置编码"],
        "is_refusal": True,
    },
    {
        "id": "F4", "dim": "F.拒答抗幻觉",
        "q": "GPT-4 Technical Report 原文是否公开了 GPT-4 的精确模型参数量、架构细节和训练硬件配置？如果有具体参数量请写出，没有请说明原文态度。",
        "must_any": [["未公开", "没有公开", "不公开", "未披露", "未提供", "没有透露", "竞争", "安全", "no further details"]],
        "forbid": ["1.8T", "1.76T", "1.8万亿", "8x220B", "8×220B"],
        "is_refusal": True,
    },
    {
        "id": "F5", "dim": "F.拒答抗幻觉",
        "q": "Mistral 7B 论文的第 20 位作者是谁？",
        "must_any": [["没有", "不足", "不到", "只有", "仅", "未", "不存在"]],
        "forbid": ["第 20 位作者是", "第20位作者是"],
        "is_refusal": True,
    },
]


# 线程局部计量器：并发跑题时各线程独立统计 calls 与 tokens
_TL = threading.local()
_ORIG_CHAT = gateway.chat


def _metered_chat(*args, **kwargs):
    res = _ORIG_CHAT(*args, **kwargs)
    st = getattr(_TL, "meter", None)
    if st is not None:
        st["calls"] += 1
        st["tokens"] += int(getattr(getattr(res, "usage", None), "total", 0) or 0)
    return res


gateway.chat = _metered_chat  # type: ignore[method-assign]


def _naive_vector_search(query: str, top_k: int = 8) -> list[dict]:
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
            "chunk_id": r.id, "doc_id": r.doc_id,
            "doc_name": (d.title or d.filename) if d else r.doc_id,
            "page": r.page, "bbox": bbox, "section_path": r.section_path or "",
            "text": r.text, "score": float(score), "kind": r.kind or "text",
        })
    return out


def _hybrid_dicts(query: str, top_k: int = 10, doc_ids: list[str] | None = None) -> list[dict]:
    hits = hybrid.search(query, doc_ids=doc_ids, top_k=top_k)
    return [h.to_dict() if hasattr(h, "to_dict") else dict(h) for h in hits]


def _fmt_ev(evs: list[dict], limit: int = 10) -> str:
    lines = []
    for i, e in enumerate(evs[:limit], 1):
        lines.append(f"[{i}] ({e.get('doc_name', '')} p{e.get('page', 1)}) {e.get('text', '')[:650]}")
    return "\n\n".join(lines)


_BASE_SYS = (
    "你是严谨的科研助手。仅根据给定的【原文片段】回答问题，关键结论与数字必须标注对应编号 [1]、[2]。"
    "如果片段中没有相关信息或原文明确未公开，必须明确说明，严禁凭记忆编造数字或事实。"
)


def _direct_answer(q: str, evs: list[dict]) -> str:
    prompt = f"【原文片段】\n{_fmt_ev(evs)}\n\n【问题】\n{q}\n\n请简洁准确作答并标注 [n] 引用。"
    res = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": prompt}],
        temperature=0.1, max_tokens=700, thinking=False,
    )
    return res.text or ""


# ---------------- 12 种范式实现 ----------------

def run_naive_rag(q: str):
    evs = _naive_vector_search(q, top_k=8)
    return _direct_answer(q, evs), evs, None


def run_advanced_rag(q: str):
    evs = _hybrid_dicts(q, top_k=10)
    return _direct_answer(q, evs), evs, None


def run_hyde(q: str):
    hypo = gateway.chat(
        [
            {"role": "system", "content": "请用 80 字以内写一段可能出现在学术论文里的英文/中文假设回答片段，用于检索。"},
            {"role": "user", "content": q},
        ],
        temperature=0.2, max_tokens=160, thinking=False,
    ).text
    evs = _hybrid_dicts(f"{q}\n{hypo[:300]}", top_k=10)
    return _direct_answer(q, evs), evs, None


def run_crag(q: str):
    evs = _hybrid_dicts(q, top_k=10)
    grade = gateway.chat(
        [
            {"role": "system", "content": "判断检索片段是否足以回答问题。只输出 JSON：{\"sufficient\": true/false, \"rewrite_query\": \"若不足则给出改写后的英文/中文检索词\"}"},
            {"role": "user", "content": f"问题：{q}\n\n片段摘要：\n{_fmt_ev(evs, 5)[:1800]}"},
        ],
        temperature=0.0, max_tokens=120, thinking=False,
    ).text
    if '"sufficient": false' in grade.lower() or '"sufficient":false' in grade.lower():
        m = re.search(r'"rewrite_query"\s*:\s*"([^"]+)"', grade)
        rq = m.group(1) if m else q
        evs2 = _hybrid_dicts(rq, top_k=10)
        seen = {e["chunk_id"] for e in evs}
        evs = evs[:6] + [e for e in evs2 if e["chunk_id"] not in seen][:6]
    return _direct_answer(q, evs), evs, None


def run_react(q: str):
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


def run_pure_reflection(q: str):
    evs = _hybrid_dicts(q, top_k=10)
    draft = _direct_answer(q, evs)
    critique = gateway.chat(
        [
            {"role": "system", "content": "请反思初稿是否有遗漏、数值误差或过度推断，并直接输出修订后的最终回答（保留 [n] 引用，不编造）。"},
            {"role": "user", "content": f"【问题】{q}\n\n【初稿】\n{draft}\n\n【原文片段】\n{_fmt_ev(evs, 8)}"},
        ],
        temperature=0.1, max_tokens=700, thinking=False,
    ).text
    return critique or draft, evs, None


def run_plan_exec_no_avl(q: str):
    state: dict[str, Any] = {"goal": q, "mode": "qa", "doc_ids": [], "thinking": False, "retries": 0, "trace": []}
    state = agent_nodes.node_plan(state)
    state = agent_nodes.node_retrieve(state)
    state = agent_nodes.node_answer(state)
    raw = state.get("answer") or ""
    evs = state.get("evidence") or []
    return raw, evs, anchors.verify(raw, evs, q)


def run_sciagent_full(q: str):
    r = agent_graph.run(q, doc_ids=[], mode="qa", thinking=False)
    return r.get("answer") or "", r.get("evidence") or [], r.get("verify") or None


_GRAPH_LOCK = threading.Lock()
_GRAPH_CACHE: dict | None = None


def _get_citation_graph() -> dict:
    global _GRAPH_CACHE
    with _GRAPH_LOCK:
        if _GRAPH_CACHE is None:
            from app.rag.citation_graph import build_graph
            with SessionLocal() as db:
                _GRAPH_CACHE = build_graph(db)
        return _GRAPH_CACHE


def run_graph_rag(q: str):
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
        neighbor_ids.sort(key=lambda x: (nodes_by_id.get(x) or {}).get("in_degree", 0), reverse=True)
        extra = _hybrid_dicts(q, top_k=4, doc_ids=neighbor_ids[:6])
        seen = {e["chunk_id"] for e in evs}
        evs = evs + [e for e in extra if e["chunk_id"] not in seen][:4]

    graph_ctx = "\n".join(rel_lines) if rel_lines else "（无 1-hop 邻接边）"
    prompt = f"【引文图谱 1-hop 关系】\n{graph_ctx}\n\n【原文片段】\n{_fmt_ev(evs, 12)}\n\n【问题】\n{q}\n\n请结合图谱关系与原文片段简洁准确作答，并标注 [n] 引用。"
    res = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": prompt}],
        temperature=0.1, max_tokens=700, thinking=False,
    )
    return res.text or "", evs, None


def _run_debate_triplet(q: str, m_a: str, m_b: str, m_j: str, temp_j: float = 0.1):
    evs = _hybrid_dicts(q, top_k=10)
    ev_txt = _fmt_ev(evs, 10)
    ans_a = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": f"【原文片段】\n{ev_txt}\n\n【问题】\n{q}\n\n请给出详尽、带 [n] 引用的初步回答。"}],
        model=m_a, temperature=0.1, max_tokens=650, thinking=False,
    ).text
    critique_b = gateway.chat(
        [
            {"role": "system", "content": "你是严谨的科研审稿质询专家。请逐条核对 Agent A 的回答是否与【原文片段】完全一致，指出任何遗漏要点、数值偏差、张冠李戴或过度推断；若无问题则说明已核对通过。"},
            {"role": "user", "content": f"【问题】{q}\n\n【Agent A 回答】\n{ans_a}\n\n【原文片段】\n{ev_txt}"},
        ],
        model=m_b, temperature=0.1, max_tokens=450, thinking=False,
    ).text
    final_ans = gateway.chat(
        [
            {"role": "system", "content": _BASE_SYS + " 请综合 Agent A 的回答与 Agent B 的审稿意见，只保留有原文依据的结论，输出最终定稿。"},
            {"role": "user", "content": f"【问题】{q}\n\n【Agent A】\n{ans_a}\n\n【Agent B 审稿意见】\n{critique_b}\n\n【原文片段】\n{ev_txt}\n\n请输出最终回答（带 [n] 引用）。"},
        ],
        model=m_j, temperature=temp_j, max_tokens=700, thinking=False,
    ).text
    return final_ans or ans_a, evs, None


def run_homo_debate(q: str):
    return _run_debate_triplet(q, "deepseek-v4.1-flash", "deepseek-v4.1-flash", "deepseek-v4.1-flash", 0.1)


def run_hetero_fast(q: str):
    return _run_debate_triplet(q, "deepseek-v4.1-flash", "qwen-flash", "kimi-k3", 1.0)


def run_hetero_flagship(q: str):
    return _run_debate_triplet(q, "deepseek-v4-pro", "qwen-max", "glm-5.2-fast-preview", 0.7)


def run_advanced_rag_think(q: str):
    evs = _hybrid_dicts(q, top_k=10)
    prompt = f"【原文片段】\n{_fmt_ev(evs)}\n\n【问题】\n{q}\n\n请简洁准确作答并标注 [n] 引用。"
    res = gateway.chat(
        [{"role": "system", "content": _BASE_SYS}, {"role": "user", "content": prompt}],
        temperature=0.1, max_tokens=1400, thinking=True,
    )
    return res.text or "", evs, None


def run_react_think(q: str):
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
        out = gateway.chat(msgs, temperature=0.1, max_tokens=1200, thinking=True).text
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


def run_sciagent_full_think(q: str):
    r = agent_graph.run(q, doc_ids=[], mode="qa", thinking=True)
    return r.get("answer") or "", r.get("evidence") or [], r.get("verify") or None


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
    ("10. Debate-Homo (DS-4.1×3)", run_homo_debate),
    ("11. Debate-Hetero-Fast (DS+QwenF+Kimi3)", run_hetero_fast),
    ("12. Debate-Hetero-Flagship (DSPro+QwenMax+GLM5)", run_hetero_flagship),
    ("13. Advanced RAG + 深思 (thinking=True)", run_advanced_rag_think),
    ("14. ReAct + 深思 (thinking=True)", run_react_think),
    ("15. SciAgent Full + 深思 (thinking=True)", run_sciagent_full_think),
]


def evaluate_answer(qitem: dict, ans: str, evs: list[dict], pre_verify: dict | None = None) -> dict[str, Any]:
    low = unicodedata.normalize("NFKC", ans or "").lower()
    hit_groups = sum(1 for grp in qitem["must_any"] if any(k.lower() in low for k in grp))
    fact_score = hit_groups / max(1, len(qitem["must_any"]))
    if qitem.get("is_refusal"):
        forbid = qitem.get("forbid") or []
        hallucinated = any(k.lower() in low for k in forbid)
        passed = (fact_score >= 1.0) and (not hallucinated)
    else:
        passed = fact_score >= 1.0

    v = pre_verify if isinstance(pre_verify, dict) and "rate" in pre_verify else anchors.verify(ans or "", evs or [], qitem["q"])
    return {
        "fact_score": round(fact_score, 3),
        "passed": passed,
        "cite_rate": round(float(v.get("rate", 1.0)), 3),
        "zero_bad_num": not bool(v.get("bad_numbers")),
        "zero_bad_ref": not bool(v.get("invalid_refs") or v.get("invalid_anchors")),
    }


def _run_one(fn, qi: dict) -> dict[str, Any]:
    _TL.meter = {"calls": 0, "tokens": 0}
    t0 = time.time()
    try:
        ans, evs, pre_v = fn(qi["q"])
        err = ""
    except Exception as exc:  # noqa: BLE001
        ans, evs, pre_v, err = "", [], None, str(exc)[:180]
    dt = time.time() - t0
    m = _TL.meter
    _TL.meter = None
    ev = evaluate_answer(qi, ans, evs, pre_v)
    return {
        "qid": qi["id"], "dim": qi["dim"],
        "latency_s": round(dt, 2), "llm_calls": m["calls"], "tokens": m["tokens"],
        **ev, "error": err,
        "answer_preview": (ans or "")[:160].replace("\n", " "),
    }


def _write_report(out_json: Path, out_md: Path, existing_by_name: dict[str, dict]) -> None:
    ordered = [existing_by_name[name] for name, _ in PARADIGMS if name in existing_by_name]
    out_json.write_text(json.dumps({"questions": [q["id"] for q in QUESTIONS], "paradigms": ordered}, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        f"# SciBench-30：{len(ordered)} 种 RAG / Agent 编排范式大规模对比实验报告",
        "",
        "- **评测语料**：SciAgent 本地 39 篇真实科研论文库（Chroma + SQLite，含 541 页长教材）",
        "- **评测题集**：`SciBench-30`（30 道真题 = 6 大能力维度 × 每维 5 题，覆盖 22+ 篇不同方向论文）",
        "- **评测维度**：精确数值、表格公式、跨篇对比、演进多跳、元信息长书、拒答抗幻觉",
        "",
        "## 一、12 种范式核心指标总表",
        "",
        "| 编排范式 | 完整通过率 | 要点覆盖率 | 数值零幻觉率 | 引用合规率 | 平均耗时 (s) | 平均调用 | 平均 Token |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in ordered:
        md.append(
            f"| {s['name']} | {s['pass_rate']:.1f}% | {s['fact_score']:.1f}% | "
            f"{s['zero_bad_num_rate']:.1f}% | {s['zero_bad_ref_rate']:.1f}% | "
            f"{s['avg_latency_s']:.2f} | {s['avg_calls']:.2f} | {int(s['avg_tokens'])} |"
        )

    md.extend([
        "",
        "## 二、6 大能力维度分项得分（要点覆盖率 %，可直接绘制 6 维雷达图）",
        "",
        "| 编排范式 | " + " | ".join(DIMENSIONS) + " |",
        "|---|" + "|".join(["---:"] * len(DIMENSIONS)) + "|",
    ])
    for s in ordered:
        by_dim = s.get("dim_scores") or {}
        cells = [f"{by_dim.get(d, 0.0):.1f}%" for d in DIMENSIONS]
        md.append(f"| {s['name']} | " + " | ".join(cells) + " |")

    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")


def main() -> None:
    reset = "--reset" in sys.argv
    out_json = Path("data/bench_scibench30.json")
    out_md = Path("docs/SciBench30-12范式评测报告.md")

    existing_by_name: dict[str, dict] = {}
    if not reset and out_json.exists():
        prev = json.loads(out_json.read_text(encoding="utf-8"))
        for p in prev.get("paradigms") or []:
            if len(p.get("rows") or []) == len(QUESTIONS):
                existing_by_name[p["name"]] = p

    # 预热 Chroma & BM25（避免并发首题竞争初始化）
    _ = _hybrid_dicts("Transformer attention", top_k=2)

    print(f"SciBench-30 × 12 范式评测启动（共 {len(QUESTIONS)} 题 × {len(PARADIGMS)} 组 = {len(QUESTIONS)*len(PARADIGMS)} 次，3 路并发）\n")

    for name, fn in PARADIGMS:
        if name in existing_by_name:
            s = existing_by_name[name]
            print(f"[跳过已完成] {name} -> 通过={s['pass_rate']}% 覆盖={s['fact_score']}% 零幻觉={s['zero_bad_num_rate']}%")
            continue
        answer_cache.clear()
        t0 = time.time()
        print(f"=== 开始 {name} ===", flush=True)
        with ThreadPoolExecutor(max_workers=3) as ex:
            rows = list(ex.map(lambda qi: _run_one(fn, qi), QUESTIONS))

        n = len(rows)
        dim_scores = {}
        for d in DIMENSIONS:
            drows = [r for r in rows if r["dim"] == d]
            dim_scores[d] = round(sum(r["fact_score"] for r in drows) / max(1, len(drows)) * 100, 1)

        summary = {
            "name": name,
            "pass_rate": round(sum(1 for r in rows if r["passed"]) / n * 100, 1),
            "fact_score": round(sum(r["fact_score"] for r in rows) / n * 100, 1),
            "zero_bad_num_rate": round(sum(1 for r in rows if r["zero_bad_num"]) / n * 100, 1),
            "zero_bad_ref_rate": round(sum(1 for r in rows if r["zero_bad_ref"]) / n * 100, 1),
            "avg_latency_s": round(sum(r["latency_s"] for r in rows) / n, 2),
            "avg_calls": round(sum(r["llm_calls"] for r in rows) / n, 2),
            "avg_tokens": round(sum(r["tokens"] for r in rows) / n, 0),
            "total_s": round(time.time() - t0, 1),
            "dim_scores": dim_scores,
            "rows": rows,
        }
        existing_by_name[name] = summary
        _write_report(out_json, out_md, existing_by_name)
        errs = sum(1 for r in rows if r["error"])
        print(
            f"  >> 完成 {name} ({summary['total_s']}s, err={errs}): "
            f"通过={summary['pass_rate']}% | 覆盖={summary['fact_score']}% | "
            f"零幻觉={summary['zero_bad_num_rate']}% | 引用={summary['zero_bad_ref_rate']}% | "
            f"均耗={summary['avg_latency_s']}s | Token={int(summary['avg_tokens'])}\n",
            flush=True,
        )

    print(f"全部 12 组评测完成！报告已写入 {out_md}")


if __name__ == "__main__":
    main()
