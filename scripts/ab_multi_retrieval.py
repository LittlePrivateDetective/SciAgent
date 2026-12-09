"""三路异构召回 A/B：对比单路（baseline）与三路（multi）。

两个层次分开测，不要混：
- recall@40 = 候选池里有没有答案。这是**召回**的质量，三路想改的就是它。
- final@8  = 重排取 8 条后最终证据里有没有答案。这是召回 × 重排的合成结果。
  只有候选池里有答案，重排才有材料把它提上来——所以 recall@40 才是三路
  该负责的指标，final@8 归重排。

刻意关掉远程重排：cross-encoder 会抹平召回差异，测出来的是它而非召回。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.rag.hybrid as H  # noqa: E402

H._api_rerank = lambda *a, **k: None  # type: ignore[assignment]

CASES: list[tuple[str, list[str]]] = [
    ("训练用了多少块 GPU", ["p100", "v100"]),
    ("LoRA 的低秩分解秩 r 取多大", ["rank r", "r=8"]),
    ("模型存在哪些局限性", ["limitation"]),
    ("消融实验得出了什么结论", ["ablation"]),
    ("BLEU 分数有多高", ["bleu"]),
    ("Adam 的 beta1 和 beta2 是多少", ["beta1"]),
    ("为什么用低秩分解代替全参数微调", ["low-rank"]),
]

TOP_K = 8
POOL = 40


def _hit_rank(hits, gold) -> int:
    for i, h in enumerate(hits):
        t = (h.text or "").lower()
        if any(g in t for g in gold):
            return i + 1
    return 0


def run(multi: bool) -> list[dict]:
    out = []
    for q, gold in CASES:
        pool = (H.search_multi(q, None, top_k=POOL, expanded=q) if multi
                else H.search(q, None, top_k=POOL))
        final = H.search_with_rerank(q, None, top_k=TOP_K, stitch_n=0,
                                     multi=multi, raw_query=q)
        out.append({
            "q": q,
            "pool": _hit_rank(pool, gold),      # 候选池里第几条（0=没有）
            "final": _hit_rank(final, gold),    # 最终证据里第几条
        })
    return out


def main() -> None:
    base = run(False)
    multi = run(True)

    print(f"{'问题':<26}{'单路池':>10}{'三路池':>10}{'单路终':>10}{'三路终':>10}")
    print("-" * 68)
    for b, m in zip(base, multi):
        f = lambda v: f"p{v}" if v else "—"
        print(f"{b['q'][:24]:<26}{f(b['pool']):>10}{f(m['pool']):>10}"
              f"{f(b['final']):>10}{f(m['final']):>10}")

    bp = sum(1 for x in base if x["pool"])
    mp = sum(1 for x in multi if x["pool"])
    bf = sum(1 for x in base if x["final"])
    mf = sum(1 for x in multi if x["final"])
    print("-" * 68)
    print(f"候选池命中   单路 {bp}/7    三路 {mp}/7")
    print(f"最终证据命中 单路 {bf}/7    三路 {mf}/7")

    gained = [x["q"] for b, x in zip(base, multi) if x["pool"] and not b["pool"]]
    lost = [x["q"] for b, x in zip(base, multi) if b["pool"] and not x["pool"]]
    print(f"\n三路捞回（单路候选池里根本没有）：{gained or '（无）'}")
    print(f"三路丢失（需排查的回归）：{lost or '（无）'}")


if __name__ == "__main__":
    main()
