"""Gap-Driven Iterative Retrieval & Multi-Hop Evolution unit tests."""
from __future__ import annotations

import re
from types import SimpleNamespace

from app.agents import nodes


def test_llama2_does_not_match_llama1_alias():
    llama1_pat = next(pat for pat, norm in nodes._TITLE_ALIASES if "llama open and efficient" in norm)
    assert re.search(llama1_pat, "对比 Llama 2 与 Llama 3 的参数规模", re.I) is None
    assert re.search(llama1_pat, "LLaMA-1 65B 的训练数据量", re.I) is not None
    assert re.search(llama1_pat, "LLaMA 原始论文的参数规模", re.I) is not None


def test_meaningful_missing_filter():
    assert not nodes._is_meaningful_missing("")
    assert not nodes._is_meaningful_missing("无")
    assert not nodes._is_meaningful_missing("None")
    assert nodes._is_meaningful_missing("CLIP 的对齐目标与训练数据量未提及")


def test_merge_gap_evidence_keeps_cited_and_dedups():
    prev = [
        {"chunk_id": "c1", "doc_id": "d1", "text": "LLaVA connects vision encoder"},
        {"chunk_id": "c2", "doc_id": "d1", "text": "LLaVA instruction tuning"},
        {"chunk_id": "c3", "doc_id": "d1", "text": "irrelevant tail"},
    ]
    new_hits = [
        SimpleNamespace(to_dict=lambda: {"chunk_id": "c1", "doc_id": "d1", "text": "dup"}),
        SimpleNamespace(to_dict=lambda: {"chunk_id": "c4", "doc_id": "d2", "text": "CLIP 400M contrastive"}),
        SimpleNamespace(to_dict=lambda: {"chunk_id": "c5", "doc_id": "d2", "text": "CLIP zero-shot transfer"}),
    ]
    merged = nodes._merge_gap_evidence(prev, new_hits, "LLaVA 使用视觉指令微调 [1]。", cap=4)
    ids = [m["chunk_id"] for m in merged]
    assert ids[0] == "c1"  # Hop-1 cited preserved first
    assert "c4" in ids and "c5" in ids  # Hop-2 new evidence merged
    assert len(ids) == len(set(ids)) == 4


def test_node_verify_triggers_gap_replan_and_guards_refusal():
    ev = [
        {
            "chunk_id": "c1", "doc_id": "d1", "doc_name": "llava.pdf",
            "page": 1, "bbox": [0, 0, 100, 100],
            "text": "LLaVA connects a CLIP vision encoder with Vicuna via visual instruction tuning.",
        }
    ]
    # 1. Partial gap with valid citation -> triggers evidence_gap
    st1 = {
        "goal": "Transformer base 模型的隐藏层维度和所用优化器是什么？",
        "answer": "隐藏层维度为 512 [1]，但优化器在给定证据中未提及。",
        "missing": "所用优化器未提及",
        "evidence": [{
            "chunk_id": "c1", "doc_id": "d1", "doc_name": "attn.pdf",
            "page": 3, "bbox": [0, 0, 100, 100], "text": "d_model = 512 for base model.",
        }],
        "retries": 0,
        "trace": [],
    }
    out1 = nodes.node_verify(st1)
    assert out1["need_replan"] is True
    assert out1["replan_reason"] == "evidence_gap"
    assert out1["retries"] == 1

    # 2. One-sided comparison -> triggers one_sided_compare
    st2 = {
        "goal": "对比 CLIP 与 LLaVA 的对齐目标与任务能力演进关系",
        "answer": "LLaVA 连接视觉编码器与大语言模型 [1]。",
        "missing": "",
        "evidence": ev,
        "user_locked_single": False,
        "retries": 0,
        "trace": [],
    }
    out2 = nodes.node_verify(st2)
    assert out2["need_replan"] is True
    assert out2["replan_reason"] == "one_sided_compare"

    # 3. Pure out-of-library refusal (0 citations, not compare) -> NO unnecessary retry
    st3 = {
        "goal": "量子框架 FooBarNet 的训练成本是多少？",
        "answer": "现有检索证据中未提及 FooBarNet 的相关内容，无法回答。",
        "missing": "FooBarNet 未在库中",
        "evidence": ev,
        "retries": 0,
        "trace": [],
    }
    out3 = nodes.node_verify(st3)
    assert out3["need_replan"] is False

    # 4. Already retried once -> stops cleanly
    st4 = dict(st1, retries=1)
    out4 = nodes.node_verify(st4)
    assert out4["need_replan"] is False
