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


def test_rag_multiturn_rewrite_and_cited_evidence_split():
    from app.agents.nodes import rewrite_followup
    from app.api.routes import _mark_cited_evidence

    # 1) 首轮无历史不改写；带历史且含“它/该方法”追问时自动补全主语
    q0, rw0 = rewrite_followup("GG-Transformer 的 Glance 分支如何工作？", [])
    assert rw0 is False and q0 == "GG-Transformer 的 Glance 分支如何工作？"

    hist = [
        {"role": "user", "content": "GG-Transformer 的 Glance 分支如何工作？"},
        {"role": "assistant", "content": "Glance 分支通过自适应膨胀分裂执行自注意力。"},
    ]
    q1, rw1 = rewrite_followup("它的计算复杂度是多少？", hist)
    assert rw1 is True and ("Glance" in q1 or "GG-Transformer" in q1)

    # 2) _mark_cited_evidence 按 [n] 精确拆分已引用与未引用候选，并保留原编号
    ev = [{"chunk_id": f"c{i}", "page": i} for i in range(1, 5)]
    _mark_cited_evidence("核心结论见 [2]，与实验数据 [4] 一致。", ev)
    assert [e["cited"] for e in ev] == [False, True, False, True]
    assert [e["ref_num"] for e in ev] == [1, 2, 3, 4]


def test_writing_suite_upgrades_bibtex_charts_tables_and_avl(monkeypatch):
    from types import SimpleNamespace
    from app.research.writer import _build_exports, format_bibtex
    from app.tools.chart import extract_table_csv, parse_csv, to_latex_table, to_tikz
    from app.tools import topology
    from app.api.routes import _avl_correction_note

    # 1) 零幻觉 BibTeX 与 LaTeX 导出（[1, 2] → \cite{k1,k2}）
    d1 = SimpleNamespace(
        id="d1", title="Attention Is All You Need", filename="attn.pdf",
        authors='["Ashish Vaswani", "Noam Shazeer"]', venue="NeurIPS",
        year=2017, arxiv_id="1706.03762", doi="10.48550/arXiv.1706.03762",
    )
    d2 = SimpleNamespace(
        id="d2", title="Glance-and-Gaze Vision Transformer", filename="gg.pdf",
        authors='["Qihang Yu"]', venue="", year=2021, arxiv_id="2106.02277",
    )
    k1, b1 = format_bibtex(d1, 1)
    k2, b2 = format_bibtex(d2, 2)
    assert k1.startswith("vaswani2017") and "@inproceedings{" in b1 and "doi =" in b1
    assert k2.startswith("yu2021") and "@article{" in b2 and "2106.02277" in b2

    refs = [
        {"index": 1, "doc_id": "d1", "gbt": "VASWANI A. Attention...", "bib_key": k1, "bibtex": b1, "cited": True},
        {"index": 2, "doc_id": "d2", "gbt": "YU Q. Glance...", "bib_key": k2, "bibtex": b2, "cited": True},
    ]
    secs = [{"key": "intro", "name": "Introduction", "text": "Building on [1, 2], we propose a sparse RAG."}]
    ex = _build_exports("Sparse RAG", secs, refs)
    assert f"\\cite{{{k1},{k2}}}" in ex["latex"]
    assert k1 in ex["bibtex"] and k2 in ex["bibtex"]
    assert "## References" in ex["markdown"]

    # 2) chart.py 支持 Markdown 表格 / TSV 粘贴，修复 pgfplots `symbolic x coords`，三线表按列自动加粗最优值
    md_tbl = "| Model | BLEU | Params (M) |\n| --- | --- | --- |\n| Transformer | 28.4 | 65 |\n| Ours | 41.2 | 48 |"
    parsed_md = parse_csv(md_tbl)
    assert parsed_md["labels"] == ["Transformer", "Ours"]
    assert parsed_md["numeric"]["BLEU"] == ["28.4", "41.2"]

    tsv_tbl = "Model\tBLEU\tLatency (ms)\nBase\t30.1\t18.5\nFast\t33.4\t9.2"
    parsed_tsv = parse_csv(tsv_tbl)
    assert parsed_tsv["labels"] == ["Base", "Fast"]

    tikz_res = to_tikz(md_tbl, title="BLEU Comparison", kind="bar")
    assert "symbolic x coords=" in tikz_res["code"]
    assert "symbolic xCoords=" not in tikz_res["code"]

    tex_tbl = to_latex_table(md_tbl, title="Main Results")["code"]
    assert "\\caption{Main Results}" in tex_tbl
    assert "\\textbf{41.2}" in tex_tbl   # BLEU 越高越好 → 加粗 41.2
    assert "\\textbf{48}" in tex_tbl     # Params 越低越好 → 加粗 48
    assert "\\textbf{65}" not in tex_tbl

    # 3) PDF 表格块自动抽取为 CSV
    pdf_table_chunk = (
        "Table 1: ImageNet-1K classification results.\n"
        "| Model | Params | Top-1 |\n"
        "| --- | --- | --- |\n"
        "| Swin-T | 28M | 81.3 |\n"
        "| GG-T | 28M | 82.0 |"
    )
    title, csv_out = extract_table_csv(pdf_table_chunk)
    assert "ImageNet" in title
    p_ext = parse_csv(csv_out)
    assert p_ext["labels"] == ["Swin-T", "GG-T"] and p_ext["numeric"]["Top-1"] == ["81.3", "82.0"]

    # 4) 架构图增量微调与英文模式参数透传 + 四种格式一致渲染
    captured = {}
    def _fake_ask(idea, outline, lang="zh", refine="", current_graph=None):
        captured.update(lang=lang, refine=refine, has_cur=bool(current_graph))
        return {
            "title": "Sparse RAG Architecture",
            "nodes": [
                {"id": "n1", "label": "PDF Corpus", "kind": "input", "group": "Data"},
                {"id": "n2", "label": "Sparse Retriever", "kind": "module", "group": "Retrieval"},
                {"id": "n3", "label": "Residual Reranker", "kind": "module", "group": "Retrieval"},
                {"id": "n4", "label": "Verified Answer", "kind": "output", "group": "Output"},
            ],
            "edges": [
                {"from": "n1", "to": "n2", "label": "index"},
                {"from": "n2", "to": "n3", "label": "rerank"},
                {"from": "n3", "to": "n4", "label": "cite"},
            ],
        }
    monkeypatch.setattr(topology, "_ask_llm", _fake_ask)
    res_topo = topology.generate(
        "Sparse RAG", lang="en", refine="Add residual reranker",
        current_graph=topology._TEMPLATE,
    )
    assert res_topo["ok"] is True and res_topo["source"] == "llm"
    assert captured == {"lang": "en", "refine": "Add residual reranker", "has_cur": True}
    assert set(res_topo["formats"].keys()) == {"mermaid", "dot", "tikz", "matplotlib"}
    assert "flowchart LR" in res_topo["formats"]["mermaid"]["code"]

    # 5) 流式 AVL 自纠补正辅助函数（无冲突返回空）
    assert _avl_correction_note("Q", "A", [], [], []) == ""


def test_audit_logic_bug_regressions(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import Base, Chunk, Document
    from app.agents import nodes
    from app.research import future_work, writer

    # 1) 双篇对比点名锁定：同时提到 Attention 与 BERT 时必须两篇都保留，绝不能只锁更长标题的 BERT
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add_all([
            Document(id="d_attn", filename="attn.pdf", title="Attention Is All You Need", version=2, year="2017", status="ready"),
            Document(id="d_bert", filename="bert.pdf", title="BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding", version=1, year="2018", status="ready"),
            Document(id="d_zh1", filename="zh1.pdf", title="面向长文档的检索增强生成研究", version=1, year="2023", status="ready"),
            Document(id="d_zh2", filename="zh2.pdf", title="多模态跨页表格理解方法", version=1, year="2025", status="ready"),
        ])
        db.add_all([
            Chunk(id="c_zh1", doc_id="d_zh1", idx=0, page=5, bbox="0,0,100,100", kind="text", section_path="5 总结与展望",
                  text="未来工作我们将进一步探索跨页表格结构解析在医疗长文档上的局限性。"),
            Chunk(id="c_zh2", doc_id="d_zh2", idx=0, page=3, bbox="0,0,100,100", kind="text", section_path="3 方法",
                  text="本文提出了一种跨页表格结构解析框架，实验结果表明在医疗长文档上准确率显著提升。"),
        ])
        db.commit()

    monkeypatch.setattr(nodes, "SessionLocal", Session)
    st_pair = {
        "goal": "根据《Attention Is All You Need》和《BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding》，对比两者的架构差异？",
        "doc_ids": [],
    }
    nodes._lock_doc_by_title(st_pair)
    assert set(st_pair["doc_ids"]) == {"d_attn", "d_bert"}

    st_single = {"goal": "论文 Attention Is All You Need 的第 6 作者是谁？", "doc_ids": []}
    nodes._lock_doc_by_title(st_single)
    assert st_single["doc_ids"] == ["d_attn"]

    # 2) writer.py LaTeX 特殊字符转义 + 中文 ctex + 中文作者不倒装
    assert writer._fmt_author("张三") == "张三"
    assert writer._fmt_author("李四 王五") == "李四王五"
    ex = writer._build_exports(
        "100% 稀疏_RAG & 检验",
        [{"key": "intro", "name": "引言", "text": "在基准上提升 12%（含 A_B & C#1）[1]。"}],
        [{"index": 1, "gbt": "张三. 测试", "bib_key": "zhang2024", "bibtex": "@article{zhang2024}", "cited": True}],
    )
    tex = ex["latex"]
    assert "\\usepackage[UTF8]{ctex}" in tex
    assert "12\\%" in tex and "A\\_B" in tex and "\\&" in tex and "\\#1" in tex
    assert "\\cite{zhang2024}" in tex

    # 3) future_work.py 中文论文识别 + doc_ids 子图同步过滤
    monkeypatch.setattr(future_work, "embed_texts", lambda texts: (_ for _ in ()).throw(RuntimeError("offline_test")))
    with Session() as db:
        fw_sub = future_work.collect_future_work(db, max_items=20, doc_ids=["d_zh1"])
        assert len(fw_sub["items"]) == 1
        assert fw_sub["items"][0]["doc_id"] == "d_zh1"
        assert len(fw_sub["items"][0]["keywords"]) >= 2

        fw_other = future_work.collect_future_work(db, max_items=20, doc_ids=["d_attn"])
        assert fw_other["items"] == []

    # 4) 附录子节标题（不带尾点、短于 30 字或带尾句点：A.2 / A.3 / B.1）不再被误杀
    from app.parse.structure import Block, Line, _is_heading, _is_toc_page
    for txt in (
        "A.2 Pre-training Procedure",
        "A.3 Fine-tuning Procedure",
        "B.1 Detailed Descriptions for the GLUE Benchmark Experiments.",
    ):
        ok, lvl = _is_heading(Block(13, 0, 0, txt, (72.0, 500.0, 220.0, 512.0), size=10.9, bold=True), body=10.0)
        assert ok is True and lvl == 2, (txt, ok, lvl)

    # 5) 含独立 References 标题的页面绝不被 _is_toc_page 当目录页整页跳过
    ref_page_lines = [
        Line(28, (72, 80, 140, 92), "References", 12.0, True, "Nimbus"),
        *[Line(28, (72, 100 + i * 14, 500, 112 + i * 14), f"Author {i} . . . . . . . . . {i}", 10.0, False, "Nimbus") for i in range(6)],
    ]
    assert _is_toc_page(ref_page_lines) is False

    # 6) 双篇对比时若范围只选了不相关的第 3 篇，_scope_conflict_msg 必须提醒范围冲突
    from app.api.routes import _scope_conflict_msg
    with Session() as db:
        msg = _scope_conflict_msg(
            "对比 Attention Is All You Need 和 BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding",
            ["d_zh1"],
            db,
        )
        assert msg is not None and "Attention" in msg and "BERT" in msg

    # 7) chart.py 负数不被 ymin=0 裁切，纯文本备注列不画成 0
    from app.tools import chart
    neg_tikz = chart.to_tikz("Method,Delta\nA,-1.5\nB,2.3", kind="bar")["code"]
    assert "ymin=0" not in neg_tikz
    pos_tikz = chart.to_tikz("Method,BLEU\nA,28.4\nB,31.2", kind="bar")["code"]
    assert "ymin=0" in pos_tikz
    txt_mmd = chart.to_mermaid("Model,Note,BLEU\nA,fast,28.4\nB,slow,31.2", kind="bar")["code"]
    assert "Note" not in txt_mmd and "BLEU" in txt_mmd


def test_api_embed_parallel_order_and_retry(monkeypatch):
    """并发分批向量化：即使批次乱序返回或遇到 429 重试，最终矩阵仍严格按输入顺序对齐。"""
    import time as _t
    from app.rag import embed as emb_mod

    monkeypatch.setattr(emb_mod.settings, "emb_base_url", "http://mock-emb.local/v1")
    monkeypatch.setattr(emb_mod.settings, "emb_api_key", "test-key")
    monkeypatch.setattr(emb_mod.settings, "emb_model", "mock-emb")
    monkeypatch.setattr(emb_mod.time, "sleep", lambda _: None)

    seen_429 = {"done": False}

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            batch = json["input"]
            first_id = int(batch[0].split("_")[1])
            # 第 0 批刻意慢一点并先触发一次 429，确保后批先返回时仍能按原顺序重组
            if first_id == 0 and not seen_429["done"]:
                seen_429["done"] = True
                return _FakeResp(429, {})
            if first_id == 0:
                _t.sleep(0.02)
            # 批次内也刻意倒序返回 index，验证按 index 排序兜底
            items = [
                {"index": j, "embedding": [float(int(t.split("_")[1])), 1.0]}
                for j, t in enumerate(batch)
            ]
            items.reverse()
            return _FakeResp(200, {"data": items})

    monkeypatch.setattr(emb_mod.httpx, "Client", _FakeClient)
    texts = [f"chunk_{i}" for i in range(40)]
    mat = emb_mod._api_embed(texts, batch_size=16, max_workers=4)
    assert mat.shape == (40, 2)
    assert [int(mat[i, 0]) for i in range(40)] == list(range(40))
    assert seen_429["done"] is True


def test_unwrap_answer_and_composite_author_guard():
    """长表格截断 JSON 壳剥离 + 复合问法（作者+出版社）不走纯作者短路。"""
    from app.agents.factcheck import parse_author_query
    from app.agents.nodes import _unwrap_answer_text

    # 1) 完整与截断的 {"answer": "..."} 均能剥壳并反转义换行
    trunc = '{"answer": "| 维度 | A | B |\\n|---|---|---|\\n| 架构 | Encoder | Decoder'
    unwrapped = _unwrap_answer_text(trunc)
    assert unwrapped.startswith("| 维度 | A | B |\n|---|---|---|")
    assert '"answer"' not in unwrapped

    # 2) 纯作者问法继续命中，含出版社/方法等非作者子问题时交回完整 RAG
    assert parse_author_query("Attention Is All You Need 的第一作者和最后一位作者分别是谁？") == {"kind": "first_and_last"}
    assert parse_author_query("《Understanding Deep Learning》的作者是谁，该书由哪家出版社出版？") is None


def test_writing_assistant_5_upgrades(monkeypatch):
    """写作助手 5 项升级回归：局部精修、LaTeX 自动图注注入、公式保护英译润色、从当前论文抽架构。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import Base, Chunk, Document
    from app.rag import bilingual
    from app.research import writer
    from app.tools import chart

    # 1) refine_outline：锁定原文献池 + 剔除越界 [99] + 重算 exports
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng)
    with Session() as db:
        d1 = Document(id="d_w1", filename="a.pdf", title="Attention Is All You Need", year=2017, file_path="a.pdf", status="ready")
        d2 = Document(id="d_w2", filename="b.pdf", title="BERT", year=2018, file_path="b.pdf", status="ready")
        db.add_all([d1, d2])
        db.commit()

        monkeypatch.setattr(
            writer.gateway, "chat_json",
            lambda *a, **kw: {"related_work": "Sparse attention builds on [1] and [99] outperforms [2]."},
        )
        refs = [
            {"index": 1, "doc_id": "d_w1", "title": "Attention Is All You Need", "year": 2017,
             "gbt": "VASWANI A. Attention[C]. 2017.", "bib_key": "vaswani2017", "bibtex": "@inproceedings{vaswani2017, title={Attention}}", "cited": True},
            {"index": 2, "doc_id": "d_w2", "title": "BERT", "year": 2018,
             "gbt": "DEVLIN J. BERT[C]. 2018.", "bib_key": "devlin2018", "bibtex": "@inproceedings{devlin2018, title={BERT}}", "cited": False},
        ]
        secs = [
            {"key": "abstract", "name": "Abstract", "text": "Our work improves [1].", "citations": ["[1]"]},
            {"key": "introduction", "name": "Introduction", "text": "Intro text.", "citations": []},
            {"key": "related_work", "name": "Related Work", "text": "Old rw.", "citations": []},
            {"key": "plan", "name": "Research Plan", "text": "Old plan.", "citations": []},
        ]
        res = writer.refine_outline(
            db, title="Long RAG", idea="Sparse attention", lang="en",
            section_key="related_work", instruction="Compare [1] and [2]",
            sections=secs, references=refs,
        )
        assert res["ok"] is True
        assert res["checks"]["citations_invalid"] == [99]
        assert res["checks"]["cited_refs"] == 2
        assert "\\cite{vaswani2017}" in res["exports"]["latex"]
        assert "\\cite{devlin2018}" in res["exports"]["latex"]

        # 4) /write/topology/from_doc：抽取方法章节生成拓扑图
        from app.api.routes import TopologyFromDocIn, write_topology_from_doc
        from app.tools import topology
        db.add(Chunk(doc_id="d_w1", idx=0, page=3, bbox="0,0,10,10", section_path="3 Model Architecture",
                     text="Encoder-decoder uses multi-head attention and FFN.", kind="text", char_len=52))
        db.commit()
        monkeypatch.setattr(
            topology, "_ask_llm",
            lambda *a, **kw: {
                "title": "Transformer",
                "nodes": [
                    {"id": "1", "label": "Input Embeddings", "kind": "input", "group": "Input"},
                    {"id": "2", "label": "Multi-Head Attention", "kind": "module", "group": "Encoder"},
                    {"id": "3", "label": "Output Probs", "kind": "output", "group": "Output"},
                ],
                "edges": [{"from": "1", "to": "2", "label": "embed"}, {"from": "2", "to": "3", "label": "decode"}],
            },
        )
        topo = write_topology_from_doc(TopologyFromDocIn(doc_id="d_w1", lang="en"), db)
        assert topo["ok"] is True and topo["from_doc_id"] == "d_w1" and topo["checks"]["node_count"] == 3

    # 2) chart.convert 自动注入验证通过的英文 \caption 进 TikZ / booktabs LaTeX
    monkeypatch.setattr(chart, "caption_llm", lambda *a, **kw: None)
    tk = chart.convert("Model,BLEU\nA,28.4\nB,31.2", fmt="tikz", title="BLEU Score", kind="bar", caption=True)
    assert "待补图注" not in tk["code"]
    assert "\\label{fig:bleu-score}" in tk["code"]
    assert "28.4" in tk["code"]

    # 3) bilingual 公式保护 + 顶会润色字段兼容
    masked, holders = bilingual._protect_math("损失函数为 $L = \\alpha N^{-0.076}$ 且满足 $$E=mc^2$$。")
    assert len(holders) == 2 and "__SCIMATH_0__" in masked
    monkeypatch.setattr(bilingual, "_translate_batch", lambda texts, to="zh", model=None, extra_sys="": [
        "The loss function is __SCIMATH_0__ satisfying __SCIMATH_1__."
    ])
    tr = bilingual.translate_selection("损失函数为 $L = \\alpha N^{-0.076}$ 且满足 $$E=mc^2$$。", to="en", style="polish")
    assert tr["ok"] is True and tr["style"] == "polish"
    assert "$L = \\alpha N^{-0.076}$" in tr["translation"] and "$$E=mc^2$$" in tr["text"]












