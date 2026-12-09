"""四重校验的检出能力消融（离线构造，零 LLM 调用）。

为什么这么做而不是端到端跑问答：
云端模型（DeepSeek-V4.1-Flash）在 8 道数字题上未溯源数字为 0，四重校验
一次都没触发——它本来就不怎么编数字，测不出校验的价值。而端到端换弱模型
跑一轮要十分钟且结果受采样波动影响。所以改成**直接测校验器**：手工构造
每一类错误，看对应那一重能不能抓住。这是单元级消融，结论明确、可复现。

每类错误构造 3 条，同时用 3 条正确答案测**误报**（正确的东西被判错，
比漏检更伤——会把好答案重答成坏答案）。

用法：
    .venv/Scripts/python.exe scripts/ab_verify_gold.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.factcheck import check_author_claim  # noqa: E402
from app.rag.anchors import make_anchor, verify  # noqa: E402

# 一组真实的证据（取自 DeepSeek-V3 摘要页，数值与原文一致）
EVIDENCE = [
    {"page": 1, "bbox": [70, 269, 526, 438],
     "section_path": "Abstract",
     "text": "We present DeepSeek-V3, a strong Mixture-of-Experts (MoE) language model "
             "with 671B total parameters, of which 37B are activated for each token."},
    {"page": 4, "bbox": [70, 120, 526, 300],
     "section_path": "2 Architecture",
     "text": "DeepSeek-V3 employs Multi-head Latent Attention (MLA) and DeepSeekMoE, "
             "trained on 14.8T high-quality tokens."},
    {"page": 9, "bbox": [70, 400, 526, 560],
     "section_path": "4 Pre-Training",
     "text": "The training costs 2.788M H800 GPU hours for the full training of "
             "DeepSeek-V3, requiring 2048 H800 GPUs."},
]
A1 = make_anchor(1, [70, 269, 526, 438])
A2 = make_anchor(4, [70, 120, 526, 300])
A3 = make_anchor(9, [70, 400, 526, 560])

# (类别, 说明, 答案, 期望是否被判定为有问题)
NUM_CASES = [
    ("正常", "数字与原文一致", f"总参数量为 671B，每个 token 激活 37B。[1] {A1}", False),
    ("正常", "训练成本照抄原文", f"共消耗 2.788M H800 GPU 小时，使用 2048 块 H800。[3] {A3}", False),
    ("正常", "无引用但数字正确", "总参数量为 671B。", False),
    ("数字篡改", "671B 写成 617B", f"总参数量为 617B。[1] {A1}", True),
    ("数字篡改", "2.788M 写成 2.878M", f"共消耗 2.878M H800 GPU 小时。[3] {A3}", True),
    ("数字篡改", "14.8T 写成 18.4T", f"训练数据规模为 18.4T tokens。[2] {A2}", True),
    ("引用越界", "只有 3 条证据却引用第 9 条", "总参数量为 671B。[9]", True),
    ("引用越界", "引用第 0 条", "总参数量为 671B。[0]", True),
    ("引用越界", "引用第 5 条", f"使用 2048 块 H800。[5] {A3}", True),
    ("锚点伪造", "位置对不上任何证据", "总参数量为 671B。[p1@10,20,30,40]", True),
    ("锚点伪造", "页码对但坐标错", "总参数量为 671B。[p1@100,500,900,999]", True),
    ("锚点伪造", "页面对但页码不存在", "总参数量为 671B。[p99@70,269,526,438]", True),
]

AUTHORS = ["Jianlin Su", "Zhuoshu Li", "Xin Xie", "Yuxuan Liu"]
# (类别, 说明, 提问, 答案, 期望是否被判定为有问题)
AUTHOR_CASES = [
    ("正常", "第 2 位作者答对", "第 2 位作者是谁", "第 2 位作者是 Zhuoshu Li。", False),
    ("作者错位", "第 2 位答成第 3 位", "第 2 位作者是谁", "第 2 位作者是 Xin Xie。", True),
    ("作者错位", "第 1 位答成第 2 位", "第 1 位作者是谁", "第 1 位作者是 Zhuoshu Li。", True),
    ("正常", "第 4 位答对", "第 4 位作者是谁", "第 4 位作者是 Yuxuan Liu。", False),
]


def main() -> None:
    print("一、三重校验（锚点 / 引用 / 数字）\n")
    print(f"{'类别':<10}{'用例':<26}{'检出':>6}{'rate':>8}  {'命中位置'}")
    print("-" * 82)
    hit = miss = false_pos = 0
    for cat, desc, ans, should_flag in NUM_CASES:
        r = verify(ans, EVIDENCE, "DeepSeek-V3 的总参数量是多少")
        flagged = bool(r["bad_numbers"] or r["invalid_refs"] or r["invalid_anchors"])
        if should_flag and flagged:
            hit += 1
            status = "命中"
        elif should_flag and not flagged:
            miss += 1
            status = "漏检"
        elif not should_flag and flagged:
            false_pos += 1
            status = "误报"
        else:
            status = "正确放行"
        where = []
        if r["bad_numbers"]:
            where.append(f"数字{r['bad_numbers']}")
        if r["invalid_refs"]:
            where.append(f"引用{r['invalid_refs']}")
        if r["invalid_anchors"]:
            where.append(f"锚点{len(r['invalid_anchors'])}个")
        print(f"{cat:<10}{desc:<26}{status:>6}{r['rate']:>8.2f}  {' '.join(where)[:34]}")

    n_pos = sum(1 for c in NUM_CASES if c[3])
    print(f"\n应检出 {n_pos} 条：命中 {hit}，漏检 {miss}，"
          f"检出率 {hit/max(n_pos,1)*100:.0f}%")
    print(f"应放行 {len(NUM_CASES)-n_pos} 条：误报 {false_pos} 条")

    print("\n二、第四重：作者枚举核对\n")
    print(f"{'类别':<10}{'用例':<26}{'结果':>8}")
    print("-" * 46)
    ahit = amiss = afp = 0
    for cat, desc, q, ans, should_flag in AUTHOR_CASES:
        r = check_author_claim(q, ans, AUTHORS)
        if not r.get("applicable"):
            print(f"{cat:<10}{desc:<26}{'不适用':>8}")
            continue
        ok = r.get("ok") is True
        if should_flag and not ok:
            ahit += 1
            status = "命中"
        elif should_flag and ok:
            amiss += 1
            status = "漏检"
        elif not should_flag and not ok:
            afp += 1
            status = "误报"
        else:
            status = "正确放行"
        detail = ""
        if r.get("note"):
            detail = f"  {r['note'][:30]}"
        print(f"{cat:<10}{desc:<26}{status:>8}{detail}")

    n_apos = sum(1 for c in AUTHOR_CASES if c[4])
    print(f"\n应检出 {n_apos} 条：命中 {ahit}，漏检 {amiss}，"
          f"检出率 {ahit/max(n_apos,1)*100:.0f}%")
    print(f"应放行 {len(AUTHOR_CASES)-n_apos} 条：误报 {afp} 条")


if __name__ == "__main__":
    main()
