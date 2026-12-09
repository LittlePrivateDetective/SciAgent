"""把检索评测结果画成图（Recall@k 曲线 + 分题型对比）。

只读 data/eval_retrieval_final.json，不重跑评测。
输出 docs/qa/retrieval_recall_curve.png，供作品文档与答辩使用。
"""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False

SRC = Path("data/eval_retrieval_final.json")
OUT = Path("docs/qa/retrieval_recall_curve.png")

# 配色：灰=纯关键词；蓝=主方案；橙=消融（可选通道）
STYLE = {
    "bm25":  dict(color="#9aa4b2", marker="o", ls="--", label="纯 BM25（无向量）"),
    "fused": dict(color="#2f5bd7", marker="s", ls="-", label="单路融合（线上默认）"),
    "multi": dict(color="#e8590c", marker="^", ls=":", label="三路异构（已关闭）"),
}
ORDER = ["bm25", "fused", "multi"]


def main() -> None:
    d = json.loads(SRC.read_text(encoding="utf-8"))
    ks = [int(k) for k in d["summary"]["fused"]["recall"].keys()]
    groups = d["summary"]["fused"]["by_group"].keys()

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.4, 4.3), dpi=200)

    # ---- 左：Recall@k 曲线 ----
    for name in ORDER:
        ys = [d["summary"][name]["recall"][str(k)] for k in ks]
        st = STYLE[name]
        ax1.plot(ks, ys, marker=st["marker"], ls=st["ls"], color=st["color"],
                 lw=2, ms=5.5, label=st["label"], zorder=3 if name != "multi" else 4)
    ax1.set_xlabel("召回条数 k", fontsize=10)
    ax1.set_ylabel("命中率 (%)", fontsize=10)
    ax1.set_title(f"Recall@k（{d['meta']['n_cases']} 道题）", fontsize=11, pad=10)
    ax1.set_xticks(ks)
    ax1.set_ylim(0, 105)
    ax1.grid(alpha=0.28, ls="--", lw=0.7)
    ax1.legend(fontsize=7.6, loc="lower right", framealpha=0.95)
    for name in ("fused", "multi"):
        ys = [d["summary"][name]["recall"][str(k)] for k in ks]
        ax1.annotate(f"{ys[-1]:.0f}%", (ks[-1], ys[-1]), textcoords="offset points",
                     xytext=(6, -2), fontsize=8, color=STYLE[name]["color"])

    # ---- 右：分题型（R@10）----
    labels = {"L": "位置型", "F": "事实型", "M": "方法型"}
    x = np.arange(len(groups))
    w = 0.26
    for i, name in enumerate(ORDER):
        ys = [d["summary"][name]["by_group"][g] for g in groups]
        ax2.bar(x + (i - 1) * w, ys, w, color=STYLE[name]["color"],
                label=STYLE[name]["label"].split("（")[0], edgecolor="white", lw=0.6)
        for xi, y in zip(x + (i - 1) * w, ys):
            ax2.text(xi, y + 1.6, f"{y:.0f}", ha="center", fontsize=7, color="#333")
    ax2.set_xticks(x)
    ax2.set_xticklabels([labels[g] for g in groups], fontsize=9.5)
    ax2.set_ylabel("命中率 (%)", fontsize=10)
    ax2.set_title("分题型 Recall@10", fontsize=11, pad=10)
    ax2.set_ylim(0, 112)
    ax2.grid(axis="y", alpha=0.28, ls="--", lw=0.7)
    ax2.legend(fontsize=7.6, loc="upper left", framealpha=0.95)

    fin = d.get("final", {})
    note = (f"最终证据 top-8 命中：{fin.get('fused', {}).get('hit', '?')}/{fin.get('fused', {}).get('n', '?')}"
            f"   |   三路与单路完全重合，无增量（详见 config.retrieval_multi 注释）")
    fig.text(0.5, 0.015, note, ha="center", fontsize=7.8, color="#666")

    fig.tight_layout(rect=(0, 0.035, 1, 1))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT, bbox_inches="tight", facecolor="white")
    print(f"已输出 {OUT}  ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
