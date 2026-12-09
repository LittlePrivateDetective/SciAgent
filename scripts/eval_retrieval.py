"""检索层定量评测：BM25 纯路 / 单路融合 / 三路异构。

为什么要单独做这个脚本（而不是复用 qa_suite）：
qa_suite 是**功能验收**（每个功能跑不跑得通，PASS/FAIL），它不能回答
"三路比单路好在哪、好多少"。评测要看的是随策略变化的**连续指标**，
所以题集、判定、指标都得另建。

三个设计决定，都是为了让数字站得住：

1. **中文提问**。用户真实问法就是中文，而英文语料里没有"局限性"这个词。
   这恰好是结构路的用武之地：规则表把"局限"映射到 limitation 章节。
   用英文提问会让 BM25 直接命中 limitation，反而测不出差异。

2. **判定用「文档 + 章节/短语」双条件，不做纯字符串匹配**。
   纯 LIKE 匹配过不了关：搜 "T5" 会命中 ZeRO 论文里的 "1T models" 之类，
   搜 "0.2" 有 545 个块命中。所以必须是"这篇文档里的这一段"才算对。

3. **召回与重排分开测**。三路改的是候选池，重排是另一层。
   混在一起会把重排的功劳记到召回头上。

用法：
    .venv/Scripts/python.exe scripts/eval_retrieval.py
    .venv/Scripts/python.exe scripts/eval_retrieval.py --json out.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.rag.hybrid as H  # noqa: E402
from app.core import runtime  # noqa: E402
from app.core.config import settings  # noqa: E402

# group: L=位置型（答案在固定章节） F=事实型（数字/术语精确） M=方法型（需读方法段）
CASES: list[dict] = [
    # ---------- 位置型：中文问法，英文语料无对应词 ----------
    dict(id="L1", group="L", q="GPT-3 这篇论文认为自己的工作存在哪些局限",
         doc="2005.14165", sec=["5 limitations"]),
    dict(id="L2", group="L", q="CLIP 有什么局限性",
         doc="2103.00020", sec=["6 limitations"]),
    dict(id="L3", group="L", q="Codex 的作者提到模型还有哪些不足",
         doc="2107.03374", sec=["6 limitations"]),
    dict(id="L4", group="L", q="Scaling Laws 那篇论文的讨论部分得出了什么结论",
         doc="2001.08361", sec=["8 discussion"]),
    dict(id="L5", group="L", q="Switch Transformer 未来打算往哪些方向继续做",
         doc="2101.03961", sec=["8 future work"]),
    dict(id="L6", group="L", q="InstructGPT 在讨论部分怎么看待对齐对象这个问题",
         doc="2203.02155", sec=["5.2 who are we aligning to", "5 discussion"]),
    dict(id="L7", group="L", q="ViT 和当时最好的模型比较结果如何",
         doc="2010.11929", sec=["4.2 comparison to state of the art"]),

    # ---------- 事实型：精确数字/术语 ----------
    dict(id="F1", group="F", q="Transformer 用了多少个注意力头",
         doc="1706.03762", any=["h = 8"], sec=["3.2.2 multi-head attention"]),
    dict(id="F2", group="F", q="Llama 2 预训练总共花了多少 GPU 小时",
         doc="2307.09288", any=["3.3m gpu hours"]),
    dict(id="F3", group="F", q="DeepSeek-V3 的总参数量是多少",
         doc="2412.19437", any=["671b"]),
    dict(id="F4", group="F", q="QLoRA 用了哪种量化数据类型",
         doc="2305.14314", any=["nf4"]),
    dict(id="F5", group="F", q="T5 的预训练目标函数是什么",
         doc="1910.10683", any=["span corruption"]),
    dict(id="F6", group="F", q="PPO 的超参数设置里 clip 参数取多少",
         doc="1707.06347", sec=["a hyperparameters"]),
    dict(id="F7", group="F", q="Transformer 的模型维度 d_model 是多少",
         doc="1706.03762", any=["dmodel = 512", "d_model = 512"]),

    # ---------- 方法型：需要读方法/架构章节 ----------
    dict(id="M1", group="M", q="LoRA 把低秩矩阵加在哪些权重矩阵上",
         doc="2106.09685", any=["wq"], sec=["4."]),
    dict(id="M2", group="M", q="DeepSeek-V3 怎么解决 MoE 专家负载不均衡",
         doc="2412.19437", any=["auxiliary-loss-free", "load balanc"]),
    dict(id="M3", group="M", q="Chain-of-Thought 的消融实验说明了什么",
         doc="2201.11903", sec=["3.3 ablation study", "ablation"]),
    dict(id="M4", group="M", q="ViT 是怎么把图片切成 patch 的",
         doc="2010.11929", any=["patch"]),
    dict(id="M5", group="M", q="为什么 Transformer 要用多头注意力而不是单头",
         doc="1706.03762", sec=["3.2.2 multi-head attention"]),
    dict(id="M6", group="M", q="LoRA 相比全参数微调在显存上节省多少",
         doc="2106.09685", any=["gpu memory"]),
]

GROUP_NAME = {"L": "位置型", "F": "事实型", "M": "方法型"}
KS = [5, 10, 20, 40]
FINAL_K = 8

def matched(hit, case: dict) -> bool:
    """doc 必须匹配；且（章节命中 或 短语命中）任一成立。"""
    if case["doc"] not in (hit.doc_name or ""):
        return False
    sec = (hit.section_path or "").lower()
    txt = (hit.text or "").lower()
    if any(s in sec for s in case.get("sec") or []):
        return True
    if any(a in txt for a in case.get("any") or []):
        return True
    return False


def first_rank(hits, case: dict) -> int:
    for i, h in enumerate(hits):
        if matched(h, case):
            return i + 1
    return 0


STRATS = {
    "bm25": lambda q, k: H.search(q, None, k, alpha=0.0),
    "fused": lambda q, k: H.search(q, None, k, alpha=None),
    "multi": lambda q, k: H.search_multi(q, None, k, expanded=q),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="data/eval_retrieval.json")
    ap.add_argument("--no-rerank", action="store_true",
                    help="只测召回层，跳过最终证据（省时间）")
    args = ap.parse_args()

    print(f"模式={runtime.get_mode()}  embed={settings.emb_provider}  "
          f"rerank={settings.rerank_provider}  题数={len(CASES)}\n")

    rows: list[dict] = []
    t_all = time.perf_counter()

    for idx, case in enumerate(CASES, 1):
        rec = {"id": case["id"], "group": case["group"], "q": case["q"]}
        for name, fn in STRATS.items():
            # 每个 k 单独调用，不能"先取 40 再切前 10"。
            # 原因：融合逻辑按 top_k 分配名额（主路保留前一半、其余给补充通道），
            # 用 40 取回来再切前 10，等于只看主路前 20——插补通道永远进不了榜，
            # 三路会被测得和单路一模一样。
            rec[name] = {}
            rank_max = 0
            for k in KS:
                hits = fn(case["q"], k)
                rec[name][f"@{k}"] = bool(first_rank(hits, case))
                if k == max(KS):
                    rank_max = first_rank(hits, case)
            rec[name]["rank"] = rank_max
        if not args.no_rerank:
            for name, multi in (("bm25", False), ("fused", False), ("multi", True)):
                # 最终证据：只有 fused/multi 走真实链路；bm25 档用 alpha=0 无法直接注入
                # search_with_rerank，故只对 fused/multi 计算
                if name == "bm25":
                    continue
                fin = H.search_with_rerank(case["q"], None, top_k=FINAL_K, stitch_n=0,
                                           multi=multi, raw_query=case["q"])
                rec[f"{name}_final"] = first_rank(fin, case)
        rows.append(rec)
        mark = "".join("O" if rec[n]["@40"] else "-" for n in STRATS)
        print(f"  [{idx:>2}/{len(CASES)}] {case['id']:<3} {mark}  {case['q'][:30]}")

    elapsed = time.perf_counter() - t_all

    # ---------- 汇总 ----------
    def recall(name: str, k: int, group: str | None = None) -> float:
        pool = [r for r in rows if group is None or r["group"] == group]
        if not pool:
            return 0.0
        return sum(1 for r in pool if r[name][f"@{k}"]) / len(pool)

    def mrr(name: str, group: str | None = None) -> float:
        pool = [r for r in rows if group is None or r["group"] == group]
        if not pool:
            return 0.0
        return sum(1.0 / r[name]["rank"] for r in pool if r[name]["rank"]) / len(pool)

    print("\n" + "=" * 68)
    print(f"{'策略':<10}" + "".join(f"{'R@'+str(k):>9}" for k in KS) + f"{'MRR':>9}")
    print("-" * 68)
    for name in STRATS:
        print(f"{name:<10}" + "".join(f"{recall(name, k)*100:>8.0f}%" for k in KS)
              + f"{mrr(name):>9.3f}")

    print("\n分题型（Recall@10）：")
    print(f"{'题型':<8}" + "".join(f"{n:>9}" for n in STRATS))
    print("-" * 40)
    for g, label in GROUP_NAME.items():
        print(f"{label:<8}" + "".join(f"{recall(n, 10, g)*100:>8.0f}%" for n in STRATS))

    final_stats = {}
    if not args.no_rerank:
        print(f"\n最终证据命中（top-{FINAL_K}，走完整召回+重排）：")
        for name in ("fused", "multi"):
            vals = [r.get(f"{name}_final", 0) for r in rows]
            hit = sum(1 for v in vals if v)
            print(f"  {name:<8} {hit}/{len(rows)}  ({hit/len(rows)*100:.0f}%)")
            final_stats[name] = {"hit": hit, "n": len(rows)}

    print(f"\n耗时 {elapsed:.1f}s")

    out = {
        "meta": {
            "mode": runtime.get_mode(),
            "emb": settings.emb_provider,
            "rerank": settings.rerank_provider,
            "retrieval_multi": settings.retrieval_multi,
            "n_cases": len(CASES),
            "ks": KS,
            "elapsed_s": round(elapsed, 1),
        },
        "summary": {
            name: {
                "recall": {str(k): round(recall(name, k) * 100, 1) for k in KS},
                "mrr": round(mrr(name), 3),
                "by_group": {g: round(recall(name, 10, g) * 100, 1) for g in GROUP_NAME},
            }
            for name in STRATS
        },
        "final": final_stats,
        "rows": rows,
    }
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n明细已写入 {args.json}")


if __name__ == "__main__":
    main()
