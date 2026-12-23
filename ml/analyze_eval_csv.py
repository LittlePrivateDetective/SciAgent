"""Base vs LoRA 评测 CSV 统计分析与 Markdown 对比报告生成脚本（零第三方依赖）。

功能：
1. 对每条样本分别统计 `base_output` 与 `finetuned_output` 的三项核心指标：
   - 输出长度（字符数 + 切词/字数）
   - 乱码 / 复读检测（`\ufffd`/控制字符/连续符号乱码；长度≥6 片段连续重复≥3 次或高 n-gram 重复率）
   - 与参考答案（`reference`）的 ROUGE-L (F1) 与平滑 BLEU-4
2. 输出汇总统计对比表（均值 / 中位数 / 乱码率 / 复读率 / 胜率），并随机抽样 30 条生成
   `prompt / base / finetuned / 参考` Markdown 对比表写入 `report.md`。
3. 同步输出逐条指标明细 CSV，方便 Excel 筛选坏例。

用法示例：
    ml/.venv/Scripts/python.exe ml/analyze_eval_csv.py `
      --csv data/sft/eval_compare_v3.csv `
      --report data/sft/report.md `
      --sample-n 30 `
      --seed 42
"""
from __future__ import annotations

import argparse
import csv
import math
import random
import re
import statistics
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CSV = str(ROOT / "data" / "sft" / "eval_compare_v3.csv")
DEFAULT_REPORT = str(ROOT / "data" / "sft" / "report.md")

# 中英文混排切分：单个中文字符为一个 token，连续英文/数字为一个 token
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)?")
# 连续重复片段检测（6+ 字符片段连续出现 3 次及以上）
_REPEAT_SPAN_RE = re.compile(r"(.{6,80}?)\1{2,}", flags=re.S)
# 异常乱码检测：替换符、不可见控制字符（排除 \t\n\r）、连续 8+ 孤立非中英文符号
_GARBLE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]")
_GARBLE_SYM_RE = re.compile(r"[^\w\s\u4e00-\u9fff，。！？；：、“”‘’（）()\[\]{}.,;:!?%+\-*/=<>]{8,}")


def tokenize(text: str) -> list[str]:
    return [m.group(0).lower() for m in _TOKEN_RE.finditer(text or "")]


def has_garble(text: str) -> tuple[bool, str]:
    if not text:
        return False, ""
    if _GARBLE_CTRL_RE.search(text):
        return True, "控制字符/"
    if _GARBLE_SYM_RE.search(text):
        return True, "异常符号串"
    return False, ""


def has_repetition(text: str) -> tuple[bool, str]:
    t = (text or "").strip()
    if len(t) < 18:
        return False, ""
    m = _REPEAT_SPAN_RE.search(t)
    if m:
        snippet = m.group(1).replace("\n", " ")[:18]
        return True, f"连续复读:{snippet}"
    # 兜底：4-gram 重复率过高（适合检测略微变形的循环生成）
    toks = tokenize(t)
    if len(toks) >= 28:
        grams = [tuple(toks[i:i + 4]) for i in range(len(toks) - 3)]
        cnt = Counter(grams)
        most_common_n = cnt.most_common(1)[0][1]
        unique_ratio = len(cnt) / len(grams)
        if most_common_n >= 5 or unique_ratio < 0.45:
            return True, f"高重复率(uniq={unique_ratio:.2f})"
    return False, ""


def lcs_len(a: list[str], b: list[str]) -> int:
    """空间优化版 LCS 长度计算。"""
    if not a or not b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = [0] * (len(b) + 1)
    for tok_a in a:
        curr = [0] * (len(b) + 1)
        for j, tok_b in enumerate(b, 1):
            if tok_a == tok_b:
                curr[j] = prev[j - 1] + 1
            else:
                curr[j] = curr[j - 1] if curr[j - 1] >= prev[j] else prev[j]
        prev = curr
    return prev[-1]


def rouge_l_f1(pred: str, ref: str) -> float:
    p_toks = tokenize(pred)
    r_toks = tokenize(ref)
    if not p_toks or not r_toks:
        return 0.0
    lcs = lcs_len(p_toks, r_toks)
    if lcs == 0:
        return 0.0
    prec = lcs / len(p_toks)
    rec = lcs / len(r_toks)
    return 2 * prec * rec / (prec + rec)


def bleu4_smooth(pred: str, ref: str) -> float:
    """带 add-1 平滑与 brevity penalty 的 BLEU-4（0..1）。"""
    p_toks = tokenize(pred)
    r_toks = tokenize(ref)
    if not p_toks or not r_toks:
        return 0.0
    max_n = min(4, len(p_toks), len(r_toks))
    if max_n == 0:
        return 0.0
    log_sum = 0.0
    for n in range(1, max_n + 1):
        p_ngrams = Counter(tuple(p_toks[i:i + n]) for i in range(len(p_toks) - n + 1))
        r_ngrams = Counter(tuple(r_toks[i:i + n]) for i in range(len(r_toks) - n + 1))
        total_p = sum(p_ngrams.values())
        overlap = sum(min(c, r_ngrams[g]) for g, c in p_ngrams.items())
        # add-1 平滑避免短句出现 0 乘法坍缩
        prec = (overlap + 1.0) / (total_p + 1.0)
        log_sum += math.log(prec)
    geo_mean = math.exp(log_sum / max_n)
    bp = 1.0 if len(p_toks) > len(r_toks) else math.exp(1.0 - len(r_toks) / max(len(p_toks), 1))
    return bp * geo_mean


def md_escape(text: str, max_len: int = 360) -> str:
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(t) > max_len:
        t = t[:max_len] + "…"
    t = t.replace("|", "\\|").replace("\n", "<br/>")
    return t if t else "（空）"


def extract_prompt_preview(raw_prompt: str) -> str:
    """从含 chat template 的 prompt 中抽出末尾用户问题片段，避免表格过宽。"""
    t = (raw_prompt or "").strip()
    if "【问题】" in t:
        tail = t.split("【问题】", 1)[-1]
        tail = tail.replace("<|im_end|>", "").replace("<|im_start|>assistant", "").strip()
        return tail
    t = re.sub(r"<\|im_start\|>\w+\s*", "", t)
    t = re.sub(r"<\|im_end\|>", "", t).strip()
    return t


def analyze_one(text: str, ref: str) -> dict:
    garble, g_reason = has_garble(text)
    rep, r_reason = has_repetition(text)
    rl = rouge_l_f1(text, ref) if ref else 0.0
    bl = bleu4_smooth(text, ref) if ref else 0.0
    return {
        "len": len(text or ""),
        "garble": garble,
        "garble_reason": g_reason,
        "rep": rep,
        "rep_reason": r_reason,
        "bad": garble or rep,
        "rouge_l": round(rl, 4),
        "bleu": round(bl, 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="统计 Base vs Finetuned CSV 并生成 Markdown 报告")
    ap.add_argument("--csv", default=DEFAULT_CSV, help="eval_compare_csv.py 生成的 CSV 路径")
    ap.add_argument("--report", default=DEFAULT_REPORT, help="输出 Markdown 报告路径")
    ap.add_argument("--detail-csv", default="", help="可选：输出逐条指标明细 CSV 路径")
    ap.add_argument("--sample-n", type=int, default=30, help="随机抽样生成对比表的条数（默认 30）")
    ap.add_argument("--seed", type=int, default=42, help="随机种子（保证报告可复现）")
    args = ap.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise SystemExit(f"CSV 文件不存在: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise SystemExit(f"CSV 为空: {csv_path}")

    enriched: list[dict] = []
    for i, r in enumerate(rows, 1):
        idx = r.get("index") or str(i)
        prompt = r.get("prompt") or ""
        ref = r.get("reference") or ""
        base_out = r.get("base_output") or ""
        ft_out = r.get("finetuned_output") or ""

        mb = analyze_one(base_out, ref)
        mf = analyze_one(ft_out, ref)
        enriched.append(
            {
                "index": idx,
                "prompt": prompt,
                "reference": ref,
                "base_output": base_out,
                "finetuned_output": ft_out,
                "base_len": mb["len"],
                "ft_len": mf["len"],
                "base_garble": int(mb["garble"]),
                "base_rep": int(mb["rep"]),
                "base_issue": "；".join(x for x in (mb["garble_reason"], mb["rep_reason"]) if x),
                "ft_garble": int(mf["garble"]),
                "ft_rep": int(mf["rep"]),
                "ft_issue": "；".join(x for x in (mf["garble_reason"], mf["rep_reason"]) if x),
                "base_rouge_l": mb["rouge_l"],
                "ft_rouge_l": mf["rouge_l"],
                "base_bleu": mb["bleu"],
                "ft_bleu": mf["bleu"],
            }
        )

    n = len(enriched)
    detail_path = Path(args.detail_csv) if args.detail_csv else csv_path.with_name(csv_path.stem + "_metrics.csv")
    detail_fields = [
        "index", "base_len", "ft_len",
        "base_garble", "base_rep", "base_issue",
        "ft_garble", "ft_rep", "ft_issue",
        "base_rouge_l", "ft_rouge_l", "base_bleu", "ft_bleu",
    ]
    detail_path.parent.mkdir(parents=True, exist_ok=True)
    with detail_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=detail_fields)
        w.writeheader()
        for row in enriched:
            w.writerow({k: row[k] for k in detail_fields})

    def avg(key: str) -> float:
        return sum(x[key] for x in enriched) / n

    def med(key: str) -> float:
        return float(statistics.median(x[key] for x in enriched))

    def rate(key: str) -> float:
        return sum(x[key] for x in enriched) / n * 100.0

    ft_win_rouge = sum(1 for x in enriched if x["ft_rouge_l"] > x["base_rouge_l"])
    tie_rouge = sum(1 for x in enriched if x["ft_rouge_l"] == x["base_rouge_l"])
    ft_win_bleu = sum(1 for x in enriched if x["ft_bleu"] > x["base_bleu"])
    tie_bleu = sum(1 for x in enriched if x["ft_bleu"] == x["base_bleu"])

    # 随机抽样（默认 30 条，若总数不足 30 则全部输出）
    rng = random.Random(args.seed)
    k = min(args.sample_n, n)
    sampled = rng.sample(enriched, k)
    sampled.sort(key=lambda x: int(x["index"]) if str(x["index"]).isdigit() else 0)

    lines = [
        "# Base vs Finetuned (LoRA) 评测统计报告",
        "",
        f"- **来源 CSV**：`{csv_path}`（共 **{n}** 条样本）",
        f"- **逐条指标明细**：`{detail_path}`",
        f"- **抽样对比**：随机抽取 **{k}** 条（`seed={args.seed}`）",
        "",
        "## 一、整体指标汇总",
        "",
        "| 指标 | Base 模型 | Finetuned (LoRA) | 变化 |",
        "| :--- | :---: | :---: | :---: |",
        f"| 平均输出长度（字） | {avg('base_len'):.1f} | {avg('ft_len'):.1f} | {avg('ft_len') - avg('base_len'):+.1f} |",
        f"| 输出长度中位数（字） | {med('base_len'):.1f} | {med('ft_len'):.1f} | {med('ft_len') - med('base_len'):+.1f} |",
        f"| 乱码率 | {rate('base_garble'):.1f}% | {rate('ft_garble'):.1f}% | {rate('ft_garble') - rate('base_garble'):+.1f}% |",
        f"| 复读率 | {rate('base_rep'):.1f}% | {rate('ft_rep'):.1f}% | {rate('ft_rep') - rate('base_rep'):+.1f}% |",
        f"| **ROUGE-L (F1) 均值** | {avg('base_rouge_l'):.4f} | **{avg('ft_rouge_l'):.4f}** | {avg('ft_rouge_l') - avg('base_rouge_l'):+.4f} |",
        f"| **BLEU-4 (平滑) 均值** | {avg('base_bleu'):.4f} | **{avg('ft_bleu'):.4f}** | {avg('ft_bleu') - avg('base_bleu'):+.4f} |",
        "",
        f"- **ROUGE-L 胜率**：Finetuned 胜 **{ft_win_rouge}** / 平 **{tie_rouge}** / 负 **{n - ft_win_rouge - tie_rouge}**",
        f"- **BLEU-4 胜率**：Finetuned 胜 **{ft_win_bleu}** / 平 **{tie_bleu}** / 负 **{n - ft_win_bleu - tie_bleu}**",
        "",
        f"## 二、随机抽样 {k} 条逐条对比表",
        "",
        "| # | Prompt（问题摘要） | Base 输出 | Finetuned 输出 | 参考答案 | 指标（B / F） |",
        "| :---: | :--- | :--- | :--- | :--- | :--- |",
    ]

    for row in sampled:
        b_flag = f" ⚠️{row['base_issue']}" if row["base_issue"] else ""
        f_flag = f" ⚠️{row['ft_issue']}" if row["ft_issue"] else ""
        metric_cell = (
            f"len: {row['base_len']}/{row['ft_len']}<br/>"
            f"ROUGE-L: {row['base_rouge_l']:.3f}/{row['ft_rouge_l']:.3f}<br/>"
            f"BLEU: {row['base_bleu']:.3f}/{row['ft_bleu']:.3f}"
            f"{('<br/>B' + b_flag) if b_flag else ''}"
            f"{('<br/>F' + f_flag) if f_flag else ''}"
        )
        lines.append(
            f"| {row['index']} | {md_escape(extract_prompt_preview(row['prompt']), 180)} "
            f"| {md_escape(row['base_output'], 280)} "
            f"| {md_escape(row['finetuned_output'], 280)} "
            f"| {md_escape(row['reference'], 280)} "
            f"| {metric_cell} |"
        )

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"分析完成！明细 CSV → {detail_path}\nMarkdown 报告 → {report_path}", flush=True)


if __name__ == "__main__":
    main()
