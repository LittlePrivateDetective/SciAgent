"""终审 QA 发现的 P0/P1 回归单测锁：防复发。"""
from __future__ import annotations

from pathlib import Path

from app.agents.factcheck import absent_entities
from app.agents.nodes import fast_guard_reply
from app.tools.chart import convert as convert_chart


def test_latex_table_with_caption_does_not_crash_re_sub():
    """Python 3.13 下 re.sub 替换串含 \\caption 曾触发 PatternError 500。"""
    raw = (
        "Model,Params(B),MMLU,GSM8K\n"
        "Transformer-Base,0.065,32.1,12.4\n"
        "Llama-3-70B,70,82.0,93.0\n"
    )
    out = convert_chart(raw, fmt="latex", title="Wide Academic Table", kind="table", caption=True)
    assert "\\toprule" in out["code"]
    assert "\\caption{" in out["code"]
    assert out.get("caption")


def test_fast_guard_blocks_smalltalk_and_keyboard_smash():
    r1 = fast_guard_reply("你好，今天天气真不错，给我讲个冷笑话吧")
    assert r1 is not None and r1[0] == "chitchat"

    r2 = fast_guard_reply("asdfghjkl12345!@#$%^&*()")
    assert r2 is not None and r2[0] == "nonsense"

    # 真实科研问题绝不能被误拦
    assert fast_guard_reply("Transformer Base 训练用了几个 GPU？") is None
    assert fast_guard_reply("BERT") is None


def test_absent_entities_recognizes_doc_name_title():
    """问句包含当前书籍/论文标题时，evidence.doc_name 命中后不应误判缺失实体。"""
    evidence = [
        {
            "doc_id": "d_udl",
            "doc_name": "Understanding Deep Learning",
            "text": "Self-attention computes weighted sums of values using scaled dot-product queries and keys.",
        }
    ]
    miss = absent_entities(
        "In Understanding Deep Learning, how does Chapter 12 explain self-attention?",
        evidence,
    )
    assert miss == []


def test_arxiv_watermark_extracted_from_official_v7_and_v1():
    """首页旋转 arXiv 水印在过滤边距前应被保留用于版本号对比。"""
    p_v7 = Path("pdf/1706.03762v7.pdf")
    p_v1 = Path("pdf/1706.03762v1.pdf")
    if not (p_v7.exists() and p_v1.exists()):
        return
    from app.parse.structure import parse_pdf

    d7 = parse_pdf(str(p_v7), max_pages=1)
    d1 = parse_pdf(str(p_v1), max_pages=1)
    assert d7.arxiv_id == "1706.03762v7"
    assert d1.arxiv_id == "1706.03762v1"
