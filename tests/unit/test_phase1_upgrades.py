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


def test_section_tree_four_fixes():
    from app.parse.structure import Block, _is_heading, _join_lines, _normalize_headings

    # 1) 英文跨行断词连字符合并（Con- + 换行 + struction -> Construction）
    joined = _join_lines([
        _mk_line("2 LLM-based Autonomous Agent Con-", 100, 112),
        _mk_line("struction", 116, 128),
    ])
    assert joined == "2 LLM-based Autonomous Agent Construction"

    # 2) 段首加粗冒号引导半句拦截
    for bad_runin in [
        "Memory Structures: LLM-based autonomous",
        "Capability Acquisition with Fine-tuning: A",
        "Research Assistant: Beyond their application in",
    ]:
        blk = Block(page=6, order=1, col=0, text=bad_runin, bbox=(72, 100, 300, 112), size=10.0, bold=True)
        ok, _ = _is_heading(blk, body=10.0)
        assert ok is False, f"应拦截 run-in 残句: {bad_runin}"

    # 3) 算法框标题拦截
    alg = Block(page=14, order=2, col=0, text="Algorithm 1 Iterative Group Relative Policy Optimization",
                bbox=(72, 100, 420, 112), size=10.5, bold=True)
    ok, _ = _is_heading(alg, body=10.0)
    assert ok is False

    # 4) 附录三级编号 A.1.2 -> L3 + IEEE 罗马数字一级标题 -> L1
    a12 = Block(page=28, order=3, col=0, text="A.1.2. Rejection Sampling Fine-tuning",
                bbox=(72, 100, 350, 112), size=10.5, bold=True)
    ok, lvl = _is_heading(a12, body=10.0)
    assert ok is True and lvl == 3

    roman = Block(page=2, order=4, col=0, text="II. OVERVIEW OF RAG",
                  bbox=(72, 100, 260, 112), size=10.5, bold=True)
    ok, lvl = _is_heading(roman, body=10.0)
    assert ok is True and lvl == 1

    normed = _normalize_headings([
        Block(page=28, order=1, col=0, text="A. Appendix", bbox=(72, 80, 200, 92), kind="heading", level=1, size=12.0, bold=True),
        Block(page=28, order=2, col=0, text="A.1. Analysis", bbox=(72, 95, 220, 107), kind="heading", level=2, size=11.0, bold=True),
        Block(page=28, order=3, col=0, text="A.1.2. Rejection Sampling", bbox=(72, 110, 260, 122), kind="heading", level=3, size=10.5, bold=True),
    ])
    assert [b.level for b in normed] == [1, 2, 3]


def test_systemic_outline_calibration_and_multiline_locator():
    from app.parse.structure import (
        Block,
        _find_heading_on_page,
        _is_heading,
        _norm_sec_alnum,
        _sections_from_outline,
    )

    # 1) 书签页码 ±1 纠偏 + 同页去重
    toc = [
        [1, "Introduction", 1],
        [1, "Method", 3],
        [1, "Training Details", 16],       # 实际在第 17 页顶
        [1, "Training Details", 17],       # 纠偏后与上一条同页重名，应自动去重
        [1, "Experiments", 18],
        [1, "Conclusion", 20],
        [1, "References", 21],
    ]
    page_texts = {
        1: _norm_sec_alnum("1 Introduction"),
        3: _norm_sec_alnum("2 Method"),
        16: _norm_sec_alnum("end of previous section"),
        17: _norm_sec_alnum("3 Training Details we train with Adam"),
        18: _norm_sec_alnum("4 Experiments"),
        20: _norm_sec_alnum("5 Conclusion"),
        21: _norm_sec_alnum("References"),
    }
    secs = _sections_from_outline(toc, parsed_count=5, page_count=22, page_texts=page_texts)
    assert secs is not None
    td = [s for s in secs if s["title"] == "Training Details"]
    assert len(td) == 1 and td[0]["page"] == 17

    # 2) 多行标题精准定位：压倒图注/项目符号里的同名子串（复现 BERT Appendix 与 Vicinity Our Method）
    page_lines = [
        {"text": "• Additional ablation studies are presented in Appendix C.", "norm": _norm_sec_alnum("• Additional ablation studies are presented in Appendix C."), "bbox": (320, 102, 526, 127), "size": 10.0, "bold": False, "col": 2},
        {"text": 'Appendix for “BERT: Pre-training of', "norm": _norm_sec_alnum('Appendix for “BERT: Pre-training of'), "bbox": (86, 669, 276, 681), "size": 12.0, "bold": True, "col": 1},
        {"text": "Deep Bidirectional Transformers for", "norm": _norm_sec_alnum("Deep Bidirectional Transformers for"), "bbox": (86, 683, 276, 695), "size": 12.0, "bold": True, "col": 1},
        {"text": 'Language Understanding”', "norm": _norm_sec_alnum('Language Understanding”'), "bbox": (86, 697, 240, 709), "size": 12.0, "bold": True, "col": 1},
    ]
    sc, bb = _find_heading_on_page(
        page_lines,
        body_sz=10.0,
        ph=792.0,
        title='Appendix for "BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding"',
    )
    assert sc >= 1000.0
    assert bb == [86.0, 669.0, 276.0, 709.0]

    # 3) 对话/Prompt 示例问句拦截
    qblk = Block(page=26, order=1, col=0, text="Could you explain me the main contribution of the first person you mentioned",
                 bbox=(72, 100, 480, 112), size=10.5, bold=True)
    ok, _ = _is_heading(qblk, body=10.0)
    assert ok is False


def test_author_who_and_reference_demotion():
    from app.agents.factcheck import author_answer, check_author_claim, parse_author_query
    from app.rag.hybrid import _demote_references

    # 1) "作者是谁 / 谁写的" 命中 all；"参考文献的作者" 必须放行给 RAG 检索
    assert parse_author_query("作者是谁") == {"kind": "all"}
    assert parse_author_query("作者") == {"kind": "all"}
    assert parse_author_query("这篇论文是谁写的？") == {"kind": "all"}
    assert parse_author_query("请列出论文中引用的关于 Layer Normalization 的参考文献的完整作者") is None
    assert parse_author_query("作者提出了什么新方法？") is None

    roster = ["Qihang Yu", "Yingda Xia", "Yutong Bai", "Yongyi Lu", "Alan Yuille", "Wei Shen"]
    affs = ["1 The Johns Hopkins University", "2 Shanghai Jiao Tong University"]
    ans = author_answer("作者是谁", roster, affiliations=affs)
    assert ans and "Qihang Yu" in ans and "Wei Shen" in ans and "Johns Hopkins" in ans

    chk_bad = check_author_claim("作者是谁", "参考文献提到了 Kaiming He 和 Vaswani", roster)
    assert chk_bad["applicable"] is True and chk_bad["ok"] is False
    chk_ok = check_author_claim("作者是谁", "本文作者包括 Qihang Yu 和 Yingda Xia 等", roster)
    assert chk_ok["applicable"] is True and chk_ok["ok"] is True

    # 2) 非参考文献问句应把 kind=="reference" 块排到正文块之后
    hits = [
        Hit("r1", "d1", "p.pdf", 10, "0,0,10,10", "[16] Kaiming He...", "References", "reference", 0.95),
        Hit("r2", "d1", "p.pdf", 11, "0,0,10,10", "[33] Vaswani...", "References", "reference", 0.92),
        Hit("p1", "d1", "p.pdf", 1, "0,0,10,10", "Abstract: We propose GG-Transformer...", "Abstract", "paragraph", 0.60),
        Hit("p2", "d1", "p.pdf", 1, "0,0,10,10", "1 Introduction...", "1 Intro", "paragraph", 0.55),
    ]
    out_normal = _demote_references(list(hits), "作者是谁", top_k=4)
    assert out_normal[0].kind == "paragraph" and out_normal[1].kind == "paragraph"
    # 明确问参考文献时不动顺序
    out_ref = _demote_references(list(hits), "参考文献里关于 ResNet 的引用", top_k=4)
    assert out_ref[0].kind == "reference"


def test_noise_hit_filter_and_clean_authors():
    from app.agents.factcheck import clean_authors
    from app.rag.hybrid import _drop_noise_hits

    # 1) 过滤 arXiv 侧边水印、Preprint 页脚与极短碎片
    noisy = [
        Hit("n1", "d1", "p.pdf", 1, "0,0,10,10", "arXiv:2106.02277v1 [cs.CV] 4 Jun 2021", "", "paragraph", 0.9),
        Hit("n2", "d1", "p.pdf", 1, "0,0,10,10", "Preprint. Under review.", "", "paragraph", 0.85),
        Hit("ok1", "d1", "p.pdf", 1, "0,0,10,10", "In this paper, we propose Glance-and-Gaze Vision Transformer.", "Abstract", "paragraph", 0.8),
    ]
    cleaned = _drop_noise_hits(noisy)
    assert [h.chunk_id for h in cleaned] == ["ok1"]

    # 2) 清洗作者名单里的大学名与脏词，保留真实作者和团队署名
    dirty = [
        "Qihang Yu", "Yingda Xia", "Yutong Bai", "Yongyi Lu", "Alan Yuille", "Wei Shen",
        "The Johns Hopkins", "Shanghai Jiaotong", "bShanghai Key", "in Figure",
    ]
    affs = ["1 The Johns Hopkins University", "2 Shanghai Jiao Tong University"]
    assert clean_authors(dirty, affs) == [
        "Qihang Yu", "Yingda Xia", "Yutong Bai", "Yongyi Lu", "Alan Yuille", "Wei Shen"
    ]
    assert clean_authors(["DeepSeek-AI"], ["DeepSeek-AI"]) == ["DeepSeek-AI"]


def test_bilingual_cross_formula_overlap_and_math_shard():
    from app.rag.bilingual import _is_math_shard, _strip_carry_recent, keep_verbatim

    # 1) 中间插了公式块时，仍能剥离上一段正文留下的 RAG overlap（修复 "eeping a global..." 重复翻译）
    p1 = "while keeping a global receptive field, z is split into several partitions:"
    f1 = "where z_i,j = [z_i,j, z]"
    p2 = "eeping a global receptive field, z is split into several partitions:\nM\nℓ-1\n(6)"
    stripped = _strip_carry_recent([p1, f1], p2)
    assert "eeping a global" not in stripped
    assert "(6)" in stripped

    # 2) PDF 抽出的纯数学上下标竖排碎片自动判为公式且原样保留，不送翻译
    shard = "M\nℓ-1\n(6)\nτ, h M, w\n], (7)\nℓ-1 , ..., z"
    assert _is_math_shard("text", shard) is True
    assert keep_verbatim("text", shard) is True
    assert _is_math_shard("text", "We propose Glance-and-Gaze Transformer with linear complexity.") is False


def test_single_col_math_detection_equation_grouping_and_stale_zh():
    from app.parse.structure import (
        Block,
        Line,
        _detect_two_column,
        _drop_figure_diagram_labels,
        _group_display_equations,
        _looks_formula,
    )
    from app.rag.bilingual import _is_stale_zh

    # 1) 单栏公式页（通栏正文 + 大量中线两侧小上下标碎片）绝不能误判成双栏
    lines = [
        Line(5, (108, 70 + i * 16, 504, 82 + i * 16), f"This is a full width single column prose sentence number {i}.", 10.0, False, "F1")
        for i in range(6)
    ] + [
        Line(5, (240, 200 + i * 8, 260, 208 + i * 8), "ℓ−1", 7.0, False, "F1")
        for i in range(10)
    ] + [
        Line(5, (340, 200 + i * 8, 360, 208 + i * 8), "M", 5.0, False, "F1")
        for i in range(10)
    ]
    assert _detect_two_column(lines, width=612.0) is False

    # 2) 贴栏左的含行内公式正文句不能被判成 formula；居中多碎块行间公式应合并为单一 formula 块
    inline_prose = Block(
        5, 1, 0,
        "where z† ℓ−1 ∈ RN×C, z†,i,j ℓ−1 ∈ RM 2×C. Afterwards, MSA is applied to each partition.",
        (107.6, 353.2, 504.0, 368.8), kind="text", size=10.0,
    )
    assert _looks_formula(inline_prose, col_left=108.0) is False

    eq_blocks = [
        Block(5, 0, 0, "which is formulated as:", (108.0, 280.0, 504.0, 290.0), kind="text", size=10.0),
        Block(5, 1, 0, "MSA(X) = Softmax(QKT / √C", (240.6, 328.7, 355.6, 354.8), kind="formula", size=10.0),
        Block(5, 2, 0, ")V, (3)", (358.4, 336.7, 504.0, 346.9), kind="text", size=10.0),
        inline_prose,
    ]
    grouped = _group_display_equations(eq_blocks, body=10.0, left_edges={(5, 0): 108.0})
    f_blocks = [b for b in grouped if b.kind == "formula"]
    assert len(f_blocks) == 1
    assert f_blocks[0].bbox == (240.6, 328.7, 504.0, 354.8)

    # 3) 图注正上方连续矢量框图小标签（≥3 个）自动清理，不污染对照正文
    fig_blocks = [
        Block(4, 0, 0, "Glance Branch", (283, 74, 336, 83), kind="text", size=9.0),
        Block(4, 1, 0, "Q", (248, 83, 254, 91), kind="text", size=8.1),
        Block(4, 2, 0, "Softmax", (303, 87, 312, 114), kind="text", size=8.1),
        Block(4, 3, 0, "MLP", (399, 129, 414, 137), kind="text", size=8.1),
        Block(4, 4, 0, "Figure 2: A visual illustration of GG Transformer block.", (108, 255, 504, 276), kind="figure", size=10.1),
    ]
    cleaned_fig = _drop_figure_diagram_labels(fig_blocks, body=10.1)
    assert len(cleaned_fig) == 1 and cleaned_fig[0].kind == "figure"

    # 4) 脏译文缓存（英文正文但中文侧 0 汉字）自动判为过期重译；作者名单/URL 脚注原样保留不误判
    en_sent = "Afterwards, MSA is applied to each partition, which substantially reduces computation cost."
    assert _is_stale_zh("text", en_sent, en_sent) is True
    assert _is_stale_zh("text", en_sent, "随后对每个分区应用 MSA，大幅降低计算开销。") is False
    authors = "Mistral 7B\nAlbert Q. Jiang, Alexandre Sablayrolles, Arthur Mensch, Chris Bamford"
    assert _is_stale_zh("text", authors, authors) is False
    urls = "1https://github.com/mistralai/mistral-src 2https://github.com/skypilot-org/skypilot"
    assert _is_stale_zh("text", urls, urls) is False

    # 5) _is_math_shard / _effective_kind 绝不把标题作者、表格误升为 formula，且把旧库误标正文降级回 text
    from app.rag.bilingual import _effective_kind, _is_math_shard
    assert _is_math_shard("text", authors, "70,70,540,530") is False
    assert _is_math_shard("text", "Language ISO-639-3 catalog-ref Genus\nAkan aka ak Kwa", "70,70,540,500") is False
    adam_prose = "We used the Adam optimizer [20] with β1 = 0.9, β2 = 0.98 and ϵ = 10−9. We varied the learning rate."
    assert _effective_kind("formula", adam_prose, "108,200,504,240") == "text"







