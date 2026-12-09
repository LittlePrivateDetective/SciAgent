"""四重校验消融实验：关 / 只数字 / 全开。

要回答的问题：这套校验到底值多少？不能只写"我们做了四重校验"，
得给出"关掉会怎样"的数字。

三个版本：
    off       全部关闭（verify 恒通过 + 不做作者核对）—— 等价于裸 RAG
    num_only  只做数字溯源（对抗"28.4 写成 28.9"这类最隐蔽的幻觉）
    full      完整四重（锚点 / 引用 / 数字 / 作者枚举）

指标是**独立计算的**，不读 verify 自己返回的 rate——用被校验对象自己报的
分数去证明校验有效，是循环论证。这里的做法：拿最终答案里的每个数字，
去证据原文和问题里找，找不到就算一个"未溯源数字"。

用法：
    .venv/Scripts/python.exe scripts/ab_verify.py
    .venv/Scripts/python.exe scripts/ab_verify.py --limit 4   # 快速验证
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.agents.nodes as N  # noqa: E402
from app.rag.anchors import _QUOTE_RE, _numbers, _supported  # noqa: E402

# 需要具体数字的题：这类题最能体现"数字溯源"那一重的价值
CASES = [
    "DeepSeek-V3 的总参数量是多少",
    "Llama 2 预训练总共花了多少 GPU 小时",
    "QLoRA 用了哪种量化数据类型",
    "CLIP 用了多少图像文本对训练",
    "GPT-3 有多少参数",
    "Transformer 用了多少个注意力头",
    "PPO 的超参数设置里 clip 参数取多少",
    "ViT 把图片切成多大的 patch",
]

_ORIG_VERIFY = N.verify
_ORIG_AUTHOR = N.check_author_claim


def _pass_all(answer, evidence, question=""):
    return {"total": 0, "valid": 0, "invalid": 0, "rate": 1.0,
            "invalid_anchors": [], "invalid_refs": [], "bad_numbers": [],
            "cleaned": answer, "has_citation": False}


def _numbers_only(answer, evidence, question=""):
    """只保留第三重（数字溯源）。检查数与通过数都只统计数字。"""
    pool_text = " ".join(
        ((ev.get("text") or "") + " " + (ev.get("section_path") or "")) for ev in evidence
    )
    pool = [v for _, v in _numbers(pool_text)]
    q_pool = [v for _, v in _numbers(question)] if question else []
    total = valid = 0
    bad: list[str] = []
    for raw, val in _numbers(_QUOTE_RE.sub(" ", answer)):
        total += 1
        if _supported(val, pool) or _supported(val, q_pool):
            valid += 1
        else:
            bad.append(raw)
    return {"total": total, "valid": valid, "invalid": total - valid,
            "rate": round(valid / total, 4) if total else 1.0,
            "invalid_anchors": [], "invalid_refs": [], "bad_numbers": bad[:12],
            "cleaned": answer, "has_citation": bool(bad)}


def _no_author(question, answer, authors):
    return {"applicable": False}


VARIANTS = {
    "off": (_pass_all, _no_author),
    "num_only": (_numbers_only, _no_author),
    "full": (_ORIG_VERIFY, _ORIG_AUTHOR),
}


def install(variant: str) -> None:
    v, a = VARIANTS[variant]
    N.verify = v
    N.check_author_claim = a


def _body_only(ans: str) -> str:
    """去掉引用来源表格。

    表格里的"页码""条号"（35、13、22）也是数字，但它们不是答案主张的内容，
    拿它们算幻觉会把正确答案判成满篇造数——第一版就栽在这里：DeepSeek-V3
    那道答得完全正确（671B / 37B 都对），却被算出 5 个"未溯源数字"。
    """
    for marker in ("**引用来源**", "\n| # |", "\n---\n"):
        i = ans.find(marker)
        if i > 0:
            return ans[:i]
    return ans


def unsupported(answer: str, evidence: list[dict], question: str) -> list[str]:
    """独立指标：答案正文里既不在证据、也不在问题中的数字。"""
    pool_text = " ".join(
        ((ev.get("text") or "") + " " + (ev.get("section_path") or "")) for ev in evidence
    )
    pool = [v for _, v in _numbers(pool_text)]
    q_pool = [v for _, v in _numbers(question)]
    out = []
    for raw, val in _numbers(_QUOTE_RE.sub(" ", _body_only(answer))):
        if not (_supported(val, pool) or _supported(val, q_pool)):
            out.append(raw)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=len(CASES))
    ap.add_argument("--json", default="data/ab_verify.json")
    args = ap.parse_args()
    cases = CASES[: args.limit]

    rows: list[dict] = []
    t0 = time.perf_counter()

    for vname in ("off", "num_only", "full"):
        install(vname)
        print(f"\n=== 版本 {vname} ===")
        for i, q in enumerate(cases, 1):
            try:
                from app.agents import graph

                r = graph.run(q)
            except Exception as exc:  # noqa: BLE001
                print(f"  [{i}] 失败：{exc}")
                continue
            ans = r.get("answer") or ""
            ev = r.get("evidence") or []
            bad = unsupported(ans, ev, q)
            rec = {
                "variant": vname, "q": q,
                "answer_len": len(ans),
                "unsupported": len(bad),
                "unsupported_vals": bad[:8],
                "retries": r.get("retries", 0),
                "verify_rate": (r.get("verify") or {}).get("rate"),
                "unverified_marks": ans.count("[未核实]"),
                "latency_ms": r.get("latency_ms"),
            }
            rows.append(rec)
            print(f"  [{i}] 未溯源数字 {rec['unsupported']}  重答 {rec['retries']}  "
                  f"未核实标记 {rec['unverified_marks']}  {rec['latency_ms']}ms  {q[:24]}")

    print("\n" + "=" * 66)
    print(f"{'版本':<10}{'未溯源数字/题':>14}{'含未溯源的题':>13}{'重答次数':>10}{'均耗时ms':>11}")
    print("-" * 66)
    summary = {}
    for vname in VARIANTS:
        pool = [r for r in rows if r["variant"] == vname]
        if not pool:
            continue
        avg_bad = sum(r["unsupported"] for r in pool) / len(pool)
        dirty = sum(1 for r in pool if r["unsupported"])
        retries = sum(r["retries"] for r in pool)
        lat = sum(r["latency_ms"] or 0 for r in pool) / len(pool)
        summary[vname] = {"avg_unsupported": round(avg_bad, 2), "dirty_cases": dirty,
                          "retries": retries, "avg_latency_ms": round(lat),
                          "n": len(pool)}
        print(f"{vname:<10}{avg_bad:>14.2f}{f'{dirty}/{len(pool)}':>13}{retries:>10}{lat:>11.0f}")

    print(f"\n总耗时 {(time.perf_counter()-t0)/60:.1f} 分钟")
    Path(args.json).write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"明细已写入 {args.json}")


if __name__ == "__main__":
    main()
