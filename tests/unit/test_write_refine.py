"""写作精修硬约束测试：自动锁定章节、字数/词数解析、超限自动二次压缩与兜底收口。"""
from __future__ import annotations

from app.db.session import SessionLocal
from app.research import writer


def test_detect_section_from_instruction():
    assert writer._detect_section_from_instruction("把摘要压缩到150字以内", "all") == "abstract"
    assert writer._detect_section_from_instruction("把摘要压缩到 180 词以内，并明确写出三条贡献，不要改其他章节。", "all") == "abstract"
    assert writer._detect_section_from_instruction("在相关工作里补充方法对比", "all") == "related_work"
    assert writer._detect_section_from_instruction("第 4 节补充消融实验", "all") == "plan"
    assert writer._detect_section_from_instruction("全文精简表述", "all") == "all"
    # 下拉框已明确指定章节时尊重用户选择
    assert writer._detect_section_from_instruction("润色语言", "introduction") == "introduction"


def test_parse_length_constraint():
    c1 = writer._parse_length_constraint("把摘要压缩到150字以内", 379, "zh")
    assert c1 and c1["kind"] == "max" and c1["limit"] == 150 and c1["label"] == "字"

    c2 = writer._parse_length_constraint("把摘要压缩到 180 词以内，并明确写出三条贡献", 308, "zh")
    assert c2 and c2["kind"] == "max" and c2["limit"] == 180

    c3 = writer._parse_length_constraint("精简一半", 400, "zh")
    assert c3 and c3["kind"] == "max" and 200 <= c3["limit"] <= 230

    c4 = writer._parse_length_constraint("扩写到 350 字", 180, "zh")
    assert c4 and c4["kind"] == "min" and c4["limit"] == 350


def test_refine_outline_retries_and_enforces_limit(monkeypatch):
    calls = {"n": 0}
    long_abs = "量子色动力学格点计算依赖蒙特卡洛方法进行路径积分采样，" * 12 + "[1][2]。"
    short_abs = "本文综述QCD格点蒙特卡洛误差缩减方法，涵盖[1]低秩降维、[2]ZeRO分片与[3]QLoRA量化，显著降低开销并控制方差，给出三项理论与算法贡献。"

    class _FakeGW:
        def chat_json(self, messages, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"abstract": long_abs}
            return {"abstract": short_abs}

    monkeypatch.setattr(writer, "gateway", _FakeGW())
    sections = [
        {"key": "abstract", "name": "Abstract · 摘要", "text": "旧摘要" * 100 + "[1][2]。", "citations": ["[1]", "[2]"]},
        {"key": "introduction", "name": "Introduction · 引言", "text": "原引言保持不动。", "citations": []},
        {"key": "related_work", "name": "Related Work · 相关工作", "text": "原相关工作保持不动。", "citations": []},
        {"key": "plan", "name": "Research Plan · 研究计划", "text": "原计划保持不动。", "citations": []},
    ]
    refs = [
        {"index": 1, "doc_id": "", "title": "LoRA", "year": 2021, "gbt": "LoRA", "bib_key": "r1", "bibtex": "@article{r1}"},
        {"index": 2, "doc_id": "", "title": "ZeRO", "year": 2020, "gbt": "ZeRO", "bib_key": "r2", "bibtex": "@article{r2}"},
        {"index": 3, "doc_id": "", "title": "QLoRA", "year": 2023, "gbt": "QLoRA", "bib_key": "r3", "bibtex": "@article{r3}"},
    ]
    with SessionLocal() as db:
        res = writer.refine_outline(
            db,
            title="QCD 误差缩减综述",
            idea="QCD 误差缩减",
            lang="zh",
            section_key="all",  # 模拟用户没手动切下拉框
            instruction="把摘要压缩到150字以内，不要改其他章节。",
            sections=sections,
            references=refs,
        )
    assert res["ok"] is True
    assert res["refined"] == "abstract"
    assert calls["n"] == 2
    assert res["constraints"]["satisfied"] is True
    assert res["constraints"]["after_len"] <= 150
    sec_map = {s["key"]: s["text"] for s in res["sections"]}
    assert sec_map["introduction"] == "原引言保持不动。"
    assert sec_map["related_work"] == "原相关工作保持不动。"


def test_hard_trim_zh_respects_sentence_boundary():
    txt = "第一句话讲背景问题。" * 25
    trimmed = writer._hard_trim_zh(txt, 150)
    assert writer._count_section_len(trimmed, "zh", "char")[0] <= 150
    assert trimmed.endswith("。")
