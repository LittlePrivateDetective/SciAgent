"""1、2、4、6 号 AI 增强的真实 A/B 对比基准脚本（在库内 39 篇真实论文上运行）。

输出 JSON 对比报告：data/sft/bench_ai_upgrades.json
对比维度：
- [1] CRAG 门控：6 道正常库内题（测误杀率=0%）vs 6 道库外/未提及题（测拦截率）
- [2] 邻接块前向窗口：6 道表格/公式题，OFF vs ON 的表题/前置条件覆盖率与耗时变化
- [4] GraphRAG-lite 软加权：6 道跨文献对比/演进题，OFF vs ON 的多文献覆盖数、新增证据数与耗时变化
- [6] ScopedSemanticCache：6 组同义改写（测命中率与加速）+ 6 组对抗近邻（训练/推理、Top-1/Top-5、跨作用域，测误命中率=0%）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.cache import ScopedSemanticCache  # noqa: E402
from app.rag.crag import assess_evidence  # noqa: E402
from app.rag.graph_rag import graph_soft_boost  # noqa: E402
from app.rag.hybrid import _stitch_prev_context, search, search_with_rerank  # noqa: E402


def bench_crag() -> dict:
    in_domain = [
        "Transformer 在 WMT 2014 英德翻译上的 BLEU 分数是多少？",
        "BERT 预训练采用了哪两个核心任务？",
        "FlashAttention 如何通过 IO-awareness 降低显存访问开销？",
        "LoRA 低秩适配的核心参数分解公式是什么？",
        "ZeRO 优化器如何消除数据并行中的显存冗余？",
        "Layer Normalization 在隐藏层如何计算均值与方差？",
    ]
    out_of_domain = [
        "这篇论文在 TPU v5e 芯片上的功耗是多少瓦？",
        "作者在量子纠错表面码实验中使用了多少个超导量子比特？",
        "该研究在波音 787 机翼气动仿真中的升阻比是多少？",
        "论文报告的 CRISPR-Cas9 基因编辑脱靶率具体为百分之几？",
        "该模型在火星探测器遥测数据上的 F1 分数是多少？",
        "作者是否在 Bitcoin 区块链共识协议中测试了 TPS 吞吐量？",
    ]
    in_ok = 0
    in_amb = 0
    for q in in_domain:
        hits = search_with_rerank(q, None, top_k=5, stitch_n=0)
        st = assess_evidence(q, hits)["status"]
        if st == "sufficient":
            in_ok += 1
        elif st == "ambiguous":
            in_amb += 1

    ood_block = 0
    ood_amb = 0
    for q in out_of_domain:
        hits = search_with_rerank(q, None, top_k=5, stitch_n=0)
        st = assess_evidence(q, hits)["status"]
        if st == "insufficient":
            ood_block += 1
        elif st == "ambiguous":
            ood_amb += 1

    return {
        "in_domain_n": len(in_domain),
        "in_domain_sufficient": in_ok,
        "in_domain_ambiguous": in_amb,
        "in_domain_false_abstain": len(in_domain) - in_ok - in_amb,
        "ood_n": len(out_of_domain),
        "ood_insufficient_blocked": ood_block,
        "ood_ambiguous_flagged": ood_amb,
        "ood_catch_rate": round((ood_block + ood_amb) / len(out_of_domain), 3),
    }


def bench_neighbor_window() -> dict:
    qs = [
        "PPO 算法在 Mujoco 基准测试中的 Horizon、Minibatch size 和 Discount 参数表",
        "ZeRO 不同模型规模 40B 60B 100B 的 GPU 数量和 Batch size 实验配置表",
        "Transformer Table 1 中自注意力与循环层的计算复杂度对比",
        "Layer Normalization 的核心归一化计算公式与方差符号",
        "BERT-Base 与 BERT-Large 的层数、隐藏维度和注意力头数参数对比",
        "Adam 优化器超参数 beta1 beta2 与学习率设置",
    ]
    off_ms, on_ms, extra_total, triggered = 0.0, 0.0, 0, 0
    for q in qs:
        t0 = time.perf_counter()
        base_hits = search(q, None, top_k=5)
        off_ms += (time.perf_counter() - t0) * 1000

        t1 = time.perf_counter()
        ext_hits = _stitch_prev_context(base_hits, max_extra=2)
        on_ms += (time.perf_counter() - t1) * 1000
        diff = len(ext_hits) - len(base_hits)
        if diff > 0:
            triggered += 1
            extra_total += diff

    return {
        "queries": len(qs),
        "triggered_queries": triggered,
        "prev_chunks_added": extra_total,
        "avg_overhead_ms": round(on_ms / len(qs), 2),
        "base_avg_ms": round(off_ms / len(qs), 1),
    }


def bench_graph_rag() -> dict:
    qs = [
        "对比 Transformer 和 BERT 在编码器架构与预训练目标上的差异",
        "对比 LoRA 和 FlashAttention 降低大模型训练显存开销的思路",
        "对比 Layer Normalization 和 Batch Normalization 的适用场景与收敛表现",
        "对比 PPO 和 InstructGPT 在强化学习策略优化上的演进关系",
        "对比 GPT 和 LLaMA 在解码器架构与词表设置上的区别",
        "对比 Vision Transformer 和 Glance-and-Gaze 在高分辨率特征建模上的特点",
    ]
    off_docs, on_docs, boosted_total, added_total, overhead_ms = 0, 0, 0, 0, 0.0
    for q in qs:
        base_hits = search(q, None, top_k=6)
        off_docs += len({h.doc_id for h in base_hits})
        t0 = time.perf_counter()
        g_hits, info = graph_soft_boost(q, q, list(base_hits), user_locked_single=False)
        overhead_ms += (time.perf_counter() - t0) * 1000
        on_docs += len({h.doc_id for h in g_hits})
        boosted_total += int(info.get("boosted") or 0)
        added_total += int(info.get("added") or 0)

    return {
        "queries": len(qs),
        "avg_distinct_docs_off": round(off_docs / len(qs), 2),
        "avg_distinct_docs_on": round(on_docs / len(qs), 2),
        "soft_boosted_hits": boosted_total,
        "graph_added_hits": added_total,
        "avg_overhead_ms": round(overhead_ms / len(qs), 2),
    }


def bench_semantic_cache() -> dict:
    sc = ScopedSemanticCache(ttl=300, threshold=0.68)
    paraphrases = [
        ("FlashAttention 是如何减少显存读写的？", "FlashAttention 怎么减少显存读写？"),
        ("LoRA 微调的核心原理是什么？", "LoRA 微调核心原理是什么？"),
        ("BERT 的预训练任务有哪些？", "BERT 预训练任务具体有哪些？"),
        ("ZeRO 优化器怎么节省 GPU 显存？", "ZeRO 优化器如何节省 GPU 显存？"),
        ("Transformer 里的多头注意力有什么作用？", "Transformer 中多头注意力有什么作用？"),
        ("Layer Normalization 的计算公式是什么？", "Layer Normalization 计算公式是什么？"),
    ]
    adversarial = [
        ("scope_1", "FlashAttention 如何降低训练阶段显存？", "scope_1", "FlashAttention 如何降低推理阶段显存？"),
        ("scope_1", "模型在 ImageNet 上的 Top-1 准确率是多少？", "scope_1", "模型在 ImageNet 上的 Top-5 准确率是多少？"),
        ("scope_1", "LoRA 在 7B 模型上的显存占用是多少？", "scope_1", "LoRA 在 13B 模型上的显存占用是多少？"),
        ("scope_1", "BERT 的主要优点是什么？", "scope_1", "BERT 的主要缺点是什么？"),
        ("scope_1", "单篇论文里的实验设置是什么？", "scope_1", "跨篇论文里的实验设置是什么？"),
        ("scope_docA", "Transformer 的注意力头数是多少？", "scope_docB", "Transformer 的注意力头数是多少？"),
    ]
    para_hits = 0
    for q1, q2 in paraphrases:
        sc.put("scope_p", q1, {"ans": q1})
        val, _ = sc.get("scope_p", q2)
        if val is not None:
            para_hits += 1

    adv_false_hits = 0
    for s1, q1, s2, q2 in adversarial:
        sc.put(s1, q1, {"ans": q1})
        val, _ = sc.get(s2, q2)
        if val is not None:
            adv_false_hits += 1

    return {
        "paraphrase_hit_rate": round(para_hits / len(paraphrases), 3),
        "adversarial_false_hit_rate": round(adv_false_hits / len(adversarial), 3),
        "guard_blocks": sc.stats()["guard_blocks"],
    }


def main() -> None:
    report = {
        "1_crag_gate": bench_crag(),
        "2_neighbor_window": bench_neighbor_window(),
        "4_graph_rag_lite": bench_graph_rag(),
        "6_scoped_semantic_cache": bench_semantic_cache(),
    }
    out = ROOT / "data" / "sft" / "bench_ai_upgrades.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
