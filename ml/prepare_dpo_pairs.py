"""构造 6GB 显存安全版 SimPO / DPO 偏好对齐数据集（零泄漏，零额外 API 费用）。

直接基于已通过零泄漏校验的 data/sft/v5_ood_train.jsonl，针对 v5 评测暴露的 4 类边缘弱点
定向构造 (messages_prompt, chosen, rejected) 偏好对：
1. table_qa    : 惩罚丢引用 [1]、数字错位、漏列名对齐
2. cross_doc   : 惩罚漏引 [2]、压缩成单句、带元话语
3. formula_qa  : 惩罚过度压缩丢符号说明、带元话语
4. write_json  : 惩罚重复 "sections" 键、缺闭合括号
"""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "sft" / "v5_ood_train.jsonl"
OUT = ROOT / "data" / "sft" / "dpo_pairs_v5.jsonl"

RE_NUM = re.compile(r"\d+(?:\.\d+)?")


def _corrupt_table(chosen: str, rng: random.Random) -> str:
    mode = rng.choice(["drop_cite", "swap_num", "meta_short"])
    if mode == "drop_cite":
        return re.sub(r"\s*\[1\]", "", chosen).strip()
    if mode == "swap_num":
        nums = RE_NUM.findall(chosen)
        if len(nums) >= 2:
            a, b = nums[0], nums[-1]
            if a != b:
                return chosen.replace(a, "__TMP__", 1).replace(b, a, 1).replace("__TMP__", b, 1)
    return "根据提供的表格证据，该表展示了若干模型配置的实验参数，具体数值可能因设置不同而有所差异。"


def _corrupt_cross(chosen: str, rng: random.Random) -> str:
    mode = rng.choice(["drop_cite2", "over_compress", "meta"])
    if mode == "drop_cite2":
        s = re.sub(r"\[2\]", "[1]", chosen)
        return s[: max(65, len(s) // 2)].rstrip("，,、") + "。[1]"
    if mode == "over_compress":
        first = re.split(r"[。！？]", chosen)[0]
        return (first[:70] + "[1]。") if first else chosen[:65]
    return "根据提供的两篇文献证据，[1] 介绍了第一种方法，综上所述两者各有特点，具体差异可能取决于实验设置。"


def _corrupt_formula(chosen: str, rng: random.Random) -> str:
    mode = rng.choice(["too_short", "meta_drop_cite"])
    if mode == "too_short":
        first = re.split(r"[。！？]", chosen)[0]
        return first[:55] + "。"
    return "根据提供的公式片段，该公式用于对输入特征进行归一化或梯度计算，具体符号含义可能随模型层数变化。"


def _corrupt_json(chosen: str, rng: random.Random) -> str:
    mode = rng.choice(["dup_sections", "unclosed"])
    if mode == "dup_sections" and '"sections":[' in chosen:
        return chosen.replace('"sections":[', '"sections":[{"name":"引言","points":["概述背景"]}],"sections":[', 1) + "}"
    return chosen[:-3]


def main() -> None:
    rng = random.Random(2026)
    rows = [json.loads(line) for line in SRC.read_text(encoding="utf-8").splitlines() if line.strip()]
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        src = (r.get("meta") or {}).get("source", "")
        buckets.setdefault(src, []).append(r)

    quotas = {
        "v5_table_qa": 20,
        "v5_cross_doc": 20,
        "v5_formula_qa": 16,
        "v5_write_json": 12,
    }
    pairs: list[dict] = []
    for src, q in quotas.items():
        pool = list(buckets.get(src, []))
        rng.shuffle(pool)
        for r in pool[:q]:
            msgs = r["messages"]
            chosen = msgs[-1]["content"].strip()
            if src == "v5_table_qa":
                rejected = _corrupt_table(chosen, rng)
            elif src == "v5_cross_doc":
                rejected = _corrupt_cross(chosen, rng)
            elif src == "v5_formula_qa":
                rejected = _corrupt_formula(chosen, rng)
            else:
                rejected = _corrupt_json(chosen, rng)
            if not rejected or rejected == chosen:
                continue
            pairs.append({
                "prompt_messages": msgs[:-1],
                "chosen": chosen,
                "rejected": rejected,
                "source": src,
            })

    rng.shuffle(pairs)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8") as f:
        for p in pairs:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    print(f"生成 SimPO 偏好对：{len(pairs)} 条 → {OUT}")


if __name__ == "__main__":
    main()
