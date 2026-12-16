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


def test_bilingual_scale_unit_normalization_and_page_ref():
    from app.rag.anchors import verify

    ev = [{
        "chunk_id": "c1", "doc_id": "d1", "doc_name": "glm.pdf", "page": 11,
        "bbox": [0, 0, 100, 100],
        "text": "GLM-130B has 130 billion parameters, CLIP uses 400M pairs, and training used 2664K GPU hours on 15T tokens.",
    }]
    # Equivalent bilingual units + verified page ref (p11) -> 0 bad_numbers
    r_ok = verify(
        "证据[1]（第11页）表明模型参数量为 1300亿，数据量为 4亿 对，训练消耗 2.664M GPU 小时、15万亿 tokens [1]。",
        ev,
    )
    assert r_ok["bad_numbers"] == []

    # Fabricated scaled number (1400亿) or bare unscaled number (1300) -> caught!
    r_bad_scale = verify("模型参数量为 1400亿 [1]。", ev)
    assert any("1400" in b for b in r_bad_scale["bad_numbers"])

    r_bad_bare = verify("模型有 1300 个模块 [1]。", ev)
    assert "1300" in r_bad_bare["bad_numbers"]

    # Wrong page number (第 99 页 not in evidence) -> caught!
    r_bad_page = verify("证据[1]（第 99 页）提到 130B [1]。", ev)
    assert "99" in r_bad_page["bad_numbers"]


def test_definitive_refusal_and_high_conf_skip_hop2():
    ev = [{
        "chunk_id": "c1", "doc_id": "d1", "doc_name": "gpt4.pdf", "page": 2,
        "bbox": [0, 0, 100, 100],
        "text": "Given both the competitive landscape and the safety implications, this report contains no further details about the architecture (including model size).",
    }]
    st_refusal = {
        "goal": "GPT-4 的具体参数量是多少？",
        "answer": "没有公开：GPT-4 Technical Report 明确不披露架构与模型规模等细节，因此证据未给出具体参数量 [1]。",
        "missing": "具体参数量未公开",
        "confidence": "high",
        "evidence": ev,
        "retries": 0,
        "trace": [],
    }
    out = nodes.node_verify(st_refusal)
    assert out["need_replan"] is False


def test_verify_ignores_rendered_anchor_coordinates():
    """流式 rendered 文本带 [pN@x0,y0,x1,y1] 锚点：坐标绝不能被当成幻觉数字。"""
    from app.rag.anchors import verify

    ev = [{
        "chunk_id": "c1", "doc_id": "d1", "doc_name": "bert.pdf", "page": 3,
        "bbox": [307, 594, 525, 701], "text": "BERT-Large has 340M parameters.",
    }]
    r = verify("BERT-Large 总参数量为 340M [1] [p3@307,594,525,701]。（见第 3 页）", ev)
    assert r["bad_numbers"] == []


def test_prefill_missing_entities_only_on_partial_gap(monkeypatch):
    calls: list[str] = []

    def fake_search(q, doc_ids=None, **kw):
        calls.append(q)
        return [
            SimpleNamespace(
                chunk_id="c_clip", doc_id="d_clip",
                to_dict=lambda: {"chunk_id": "c_clip", "doc_id": "d_clip", "text": "CLIP uses 400M contrastive pairs."},
            )
        ]

    monkeypatch.setattr(nodes, "search_with_rerank", fake_search)
    hit_llava = SimpleNamespace(
        chunk_id="c_llava", doc_id="d_llava",
        to_dict=lambda: {"chunk_id": "c_llava", "doc_id": "d_llava", "text": "LLaVA uses visual instruction tuning."},
    )

    # 1. Partial gap (LLaVA present, CLIP absent) -> triggers 1 targeted prefill
    merged, info = nodes.prefill_missing_entities(
        "对比 CLIP 与 LLaVA 的对齐目标", [hit_llava], [], user_locked_single=False,
    )
    assert info["added"] == 1
    assert any("clip" in m.lower() for m in info["missing"])
    assert {h.chunk_id for h in merged} == {"c_llava", "c_clip"}
    assert len(calls) == 1

    # 2. Complete coverage (both present) -> 0 extra calls
    calls.clear()
    _, info_none = nodes.prefill_missing_entities(
        "对比 CLIP 与 LLaVA 的对齐目标", merged, [], user_locked_single=False,
    )
    assert info_none == {}
    assert calls == []

    # 3. All entities absent (pure refusal) -> 0 extra calls
    _, info_all_absent = nodes.prefill_missing_entities(
        "对比 FooBarNet 与 BazQuxNet 的差异", [hit_llava], [], user_locked_single=False,
    )
    assert info_all_absent == {}
    assert calls == []

    # 4. User locked single doc -> 0 extra calls
    _, info_locked = nodes.prefill_missing_entities(
        "对比 CLIP 与 LLaVA 的对齐目标", [hit_llava], ["d_llava"], user_locked_single=True,
    )
    assert info_locked == {}
    assert calls == []
