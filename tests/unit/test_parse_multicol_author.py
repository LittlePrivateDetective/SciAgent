"""多列署名版式的作者抽取。

背景：Llama 2（2307.09288v2）首页把 5 个人名排在同一视觉行，PyMuPDF 合成
一条 line —— 空格分隔、没有逗号。旧的 `_names_from_block` 只认 2–4 个词的
姓名，整行 10 个词直接丢弃，于是 64 位作者只认出 5 位。

后果不是"少显示几个人"这么轻：问「第 8 作者是谁」时索引越界，确定性路径
返回空，回落到模型自由作答 —— 2.4 秒，并答成 Anian Ruoss / Cornell
University（该文全部作者都是 Meta）。
"""
from __future__ import annotations

import os

from app.agents.factcheck import author_answer
from app.parse.structure import Line, _names_from_line

# 真实 PDF 第 1 页那一行：5 个名字、1 条 line、span 之间有纯空格
MULTICOL_LINE = (
    "Peter Albert Amjad Almahairi Yasmine Babaei Nikolay Bashlykov Soumya Batra"
)
MULTICOL_PARTS = (
    "Peter Albert", "Amjad Almahairi", "Yasmine Babaei",
    "Nikolay Bashlykov", "Soumya Batra",
)


def test_multicol_line_split_by_span():
    """一条 line 里的 5 个名字要按 span 边界还原成 5 个人。"""
    ln = Line(1, (121.5, 145.1, 488.0, 155.0), MULTICOL_LINE, 10.0, False,
              "Times-Roman", MULTICOL_PARTS)
    names, _ = _names_from_line(ln)
    assert names == list(MULTICOL_PARTS)


def test_line_with_affiliation_is_not_split():
    """混排机构的行不能按 span 切，否则 "Google Research" 会变成人名。"""
    ln = Line(1, (0.0, 0.0, 100.0, 10.0), "Llion Jones Google Research", 10.0, False,
              "Times-Roman", ("Llion Jones", "Google Research"))
    names, _ = _names_from_line(ln)
    assert names == ["Llion Jones"]
    assert "Google Research" not in names


def test_single_span_line_falls_back():
    """普通一行一个作者（Attension 那种）不受影响。"""
    ln = Line(1, (0.0, 0.0, 100.0, 10.0), "Ashish Vaswani∗", 10.0, False,
              "Times-Roman", ("Ashish Vaswani∗",))
    names, _ = _names_from_line(ln)
    assert names == ["Ashish Vaswani"]


def test_out_of_range_says_missing_instead_of_guessing():
    """越界必须明说"名单里没有这一位"，不能返回 None 让模型编。"""
    out = author_answer("第 8 作者是谁", ["A", "B", "C"])
    assert out and "没有第 8 位" in out
    assert "3 位作者" in out


def test_single_affiliation_applies_to_all_authors():
    """全篇只有一行机构（技术报告常见）时归给所有作者，并标注依据。"""
    out = author_answer("第 2 作者是谁及单位", ["Hugo Touvron", "Louis Martin"],
                        pdf_path="", affiliations=["GenAI, Meta"])
    assert out and "Louis Martin" in out
    assert "GenAI, Meta" in out
    assert "统一标注" in out


def test_multiple_affiliations_are_not_guessed():
    """机构多于一个时不猜，答案里不能出现"单位是"。"""
    out = author_answer("第 2 作者是谁及单位", ["A B", "C D"],
                        pdf_path="", affiliations=["GenAI, Meta", "Cornell University"])
    assert out and "单位是" not in out


def test_real_llama2_pdf_has_full_roster():
    """真实 PDF 集成验证：64 位作者，第 8 位是 Soumya Batra。"""
    pdf = r"D:\projects\sciagent\data\pdf\2307.09288v2.pdf"
    if not os.path.exists(pdf):
        return  # 样本不在就跳过，不把环境缺失当失败
    from app.parse.structure import parse_pdf

    parsed = parse_pdf(pdf, max_pages=1)
    assert len(parsed.authors) >= 64
    assert parsed.authors[7] == "Soumya Batra"
    assert parsed.authors[0] == "Hugo Touvron"
