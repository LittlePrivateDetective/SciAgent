"""Phase 1 升级回归测试：T5 表格数字污染隔离、多篇对比最小配额、公式 LaTeX 清洗。"""
from __future__ import annotations

from app.parse.ocr import _clean_latex
from app.parse.structure import Line, _is_numeric_table_line, _merge_lines
from app.rag.hybrid import Hit, _ensure_mentioned_docs


def _mk_line(text: str, y0: float, y1: float, page: int = 24) -> Line:
    return Line(
        page=page,
        text=text,
        bbox=(72.0, y0, 500.0, y1),
        size=10.0,
        bold=False,
        font="Times-Roman",
    )


def test_numeric_table_line_detection():
    assert _is_numeric_table_line("9.65 27.62") is True
    assert _is_numeric_table_line("82.05 72.23 26.88") is True
    assert _is_numeric_table_line("39.40 27.53") is True
    assert _is_numeric_table_line("81.84") is True
    assert _is_numeric_table_line("span corruption objective for T5 pre-training.") is False
    assert _is_numeric_table_line("We achieve 28.4 BLEU on WMT 2014 English-to-German.") is False


def test_merge_lines_isolates_table_numbers_from_prose():
    lines = [
        _mk_line("9.65 27.62", 100, 110),
        _mk_line("82.05 72.23 26.88", 112, 122),
        _mk_line("39.40 27.53", 124, 134),
        _mk_line("We use a span corruption pre-training objective", 136, 146),
        _mk_line("where spans are replaced by sentinel tokens.", 148, 158),
    ]
    blocks = _merge_lines(lines, width=612.0, two_col=False)
    assert len(blocks) == 2
    assert "82.05" in blocks[0].text and "span corruption" not in blocks[0].text
    assert "span corruption" in blocks[1].text and "82.05" not in blocks[1].text


def _mk_hit(doc_id: str, chunk_id: str, score: float) -> Hit:
    return Hit(
        chunk_id=chunk_id,
        doc_id=doc_id,
        doc_name=f"{doc_id}.pdf",
        page=1,
        bbox="0,0,100,20",
        text=f"evidence from {doc_id}",
        section_path="1 Intro",
        kind="paragraph",
        score=score,
    )


def test_multi_doc_comparison_minimum_quota():
    # 模拟重排后 doc_a 占满前 6 位，doc_b 在候选池后面（D-QA04 典型场景）
    top = [_mk_hit("doc_a", f"a{i}", 0.95 - i * 0.01) for i in range(6)]
    pool = top + [_mk_hit("doc_b", f"b{i}", 0.50 - i * 0.01) for i in range(3)]
    out = _ensure_mentioned_docs(
        top,
        query="对比两篇论文的训练目标差异",
        top_k=6,
        doc_ids=["doc_a", "doc_b"],
        pool=pool,
    )
    assert len(out) == 6
    docs = [h.doc_id for h in out]
    assert docs.count("doc_a") >= 2
    assert docs.count("doc_b") >= 2


def test_clean_latex_strips_wrappers():
    assert _clean_latex("$$\\text{Attention}(Q,K,V)$$") == r"\text{Attention}(Q,K,V)"
    assert _clean_latex("```latex\nE = mc^2\n```") == "E = mc^2"
    assert _clean_latex("$\\beta_1 = 0.9$") == r"\beta_1 = 0.9"


def test_avl_number_entity_binding_catches_swap():
    from app.rag.anchors import verify

    ev = [{"page": 1, "bbox": [0, 0, 100, 20], "text": "DeepSeek-V3 has 671B total parameters with 37B activated for each token."}]
    ok_res = verify("DeepSeek-V3 总参数量为 671B，每个 token 激活参数为 37B [1]。", ev)
    assert ok_res["bad_bindings"] == []
    assert ok_res["rate"] == 1.0

    bad_res = verify("DeepSeek-V3 总参数量为 37B，激活参数量为 671B [1]。", ev)
    assert len(bad_res["bad_bindings"]) >= 1
    assert bad_res["rate"] < 1.0

