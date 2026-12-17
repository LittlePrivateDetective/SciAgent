"""Generate 4 publication-grade Chinese/English charts into docs/assets/ for National Finals."""
from __future__ import annotations

from pathlib import Path
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT_DIR = Path("d:/projects/sciagent/docs/assets")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# Clean Chinese font setup on Windows
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.dpi"] = 180


def fig1_pareto():
    # (name, zero_bad_num%, pass_rate%, latency_s, color, dx, dy)
    pts = [
        ("Naive RAG", 90.0, 46.7, 1.78, "#94a3b8", -8, -14),
        ("Advanced RAG", 86.7, 50.0, 1.46, "#94a3b8", -14, -14),
        ("HyDE", 90.0, 53.3, 2.89, "#64748b", 6, -4),
        ("CRAG", 80.0, 66.7, 2.41, "#64748b", 6, -4),
        ("GraphRAG (1-hop)", 73.3, 56.7, 4.66, "#64748b", -12, -14),
        ("Pure Reflection", 83.3, 56.7, 3.07, "#64748b", 6, -4),
        ("Debate-Homo", 70.0, 63.3, 8.04, "#f59e0b", -18, 8),
        ("Debate-Hetero-Fast", 56.7, 70.0, 16.21, "#f59e0b", 6, 4),
        ("Debate-Flagship", 70.0, 56.7, 15.29, "#f59e0b", -18, -14),
        ("ReAct (Fast)", 66.7, 80.0, 3.38, "#ef4444", -28, 8),
        ("ReAct + 深思", 70.0, 86.7, 7.69, "#dc2626", -18, 9),
        ("P&E (w/o AVL)", 93.3, 73.3, 8.38, "#60a5fa", -32, -14),
        ("SciAgent v1 (Fast)", 100.0, 73.3, 5.71, "#3b82f6", -76, -15),
        ("SciAgent v1 (Deep)", 90.0, 80.0, 28.90, "#6366f1", -68, 8),
        ("SciAgent v2 (Auto)", 100.0, 80.0, 8.96, "#0ea5e9", -78, 4),
        ("SciAgent v2 (Fast)", 100.0, 90.0, 9.88, "#1d4ed8", -86, -14),
    ]

    fig, ax = plt.subplots(figsize=(9.2, 5.6))
    ax.set_facecolor("#f8fafc")
    ax.grid(True, linestyle="--", alpha=0.45, color="#cbd5e1")

    # Highlight Pareto Optimal Zone (ZBN >= 95%, Pass >= 80%)
    ax.axvspan(95.0, 102.5, ymin=0.64, ymax=1.0, color="#dbeafe", alpha=0.42, zorder=0)
    ax.text(98.7, 94.5, "帕累托最优区\n(高通过 + 零幻觉)", ha="center", va="top",
            fontsize=9.5, fontweight="bold", color="#1e40af")

    for name, zbn, pr, lat, col, dx, dy in pts:
        is_v2 = "SciAgent v2" in name
        sz = 230 if is_v2 else max(55, min(220, lat * 12 + 45))
        marker = "*" if "v2 (Fast)" in name else ("D" if is_v2 else "o")
        ax.scatter(zbn, pr, s=sz, c=col, marker=marker, edgecolors="#0f172a" if is_v2 else "#ffffff",
                   linewidths=1.4 if is_v2 else 0.9, zorder=5 if is_v2 else 3, alpha=0.92)
        ax.annotate(f"{name}\n({pr:.1f}%, {lat:.1f}s)", (zbn, pr),
                    xytext=(dx, dy), textcoords="offset points",
                    fontsize=8.2 if not is_v2 else 9.0,
                    fontweight="bold" if is_v2 else "normal",
                    color="#0f172a" if is_v2 else "#334155")

    ax.set_xlim(52, 102.5)
    ax.set_ylim(42, 96)
    ax.set_xlabel("数值零幻觉率 Zero-Bad-Num (%)", fontsize=11, fontweight="bold", color="#1e293b")
    ax.set_ylabel("SciBench-30 完整通过率 Pass Rate (%)", fontsize=11, fontweight="bold", color="#1e293b")
    ax.set_title("SciBench-30（17 编排范式 × 30 题）：准确率 vs 数值零幻觉率帕累托前沿", fontsize=12.5, fontweight="bold", pad=12)
    plt.tight_layout()
    fig.savefig(OUT_DIR / "fig1_scibench30_pareto.png", bbox_inches="tight")
    plt.close(fig)


def fig2_radar():
    labels = ["A.精确数值", "B.表格公式", "C.跨篇对比", "D.演进多跳", "E.元信息长书", "F.拒答抗幻觉"]
    series = [
        ("Naive RAG", [58.7, 70.0, 66.7, 78.3, 66.7, 60.0], "#94a3b8", "--"),
        ("Debate-Hetero (异构多模型)", [80.0, 80.0, 70.0, 95.0, 66.7, 100.0], "#f59e0b", ":"),
        ("ReAct (Fast)", [93.3, 90.0, 90.0, 93.3, 86.7, 100.0], "#ef4444", "-."),
        ("SciAgent v1 (Fast)", [96.0, 80.0, 93.3, 73.3, 80.0, 100.0], "#60a5fa", "--"),
        ("SciAgent v2 (Fast · 本系统)", [100.0, 100.0, 100.0, 85.0, 90.0, 100.0], "#1d4ed8", "-"),
    ]
    n = len(labels)
    angles = np.linspace(0, 2 * np.pi, n, endpoint=False).tolist()
    angles += angles[:1]

    fig, ax = plt.subplots(figsize=(7.2, 6.2), subplot_kw=dict(polar=True))
    ax.set_theta_offset(np.pi / 2)
    ax.set_theta_direction(-1)
    ax.set_ylim(40, 105)
    ax.set_yticks([50, 65, 80, 95, 100])
    ax.set_yticklabels(["50%", "65%", "80%", "95%", "100%"], fontsize=8.5, color="#64748b")
    ax.set_xticks(angles[:-1])
    ax.set_xticklabels(labels, fontsize=10.5, fontweight="bold", color="#1e293b")

    for name, vals, col, ls in series:
        v = vals + vals[:1]
        lw = 2.6 if "v2" in name else 1.7
        ax.plot(angles, v, linestyle=ls, linewidth=lw, color=col, label=name)
        if "v2" in name:
            ax.fill(angles, v, color=col, alpha=0.14)

    ax.set_title("SciBench-30 六大科研能力维度雷达对比（要点覆盖率 %）", fontsize=12, fontweight="bold", pad=18)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.07), ncol=2, frameon=True, fontsize=9)
    plt.tight_layout()
    fig.savefig(OUT_DIR / "fig2_scibench30_radar.png", bbox_inches="tight")
    plt.close(fig)


def fig3_longdoc_toc():
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.6, 4.6), gridspec_kw={"width_ratios": [1.35, 1.0]})

    # Left: LongDoc-20 Fast vs Deep across 4 length buckets
    buckets = ["60+ 页\n(63–96p)", "100+ 页\n(101–143p)", "150+ 页\n(152–191p)", "200+ 页\n(214–585p)"]
    fast_pass = [100, 40, 40, 60]
    deep_pass = [80, 60, 60, 60]
    x = np.arange(len(buckets))
    w = 0.34
    b1 = ax1.bar(x - w/2, fast_pass, w, label="快速模式 (均耗 4.5s)", color="#60a5fa", edgecolor="#1e40af", linewidth=0.6)
    b2 = ax1.bar(x + w/2, deep_pass, w, label="深思模式 (均耗 7.9s)", color="#1d4ed8", edgecolor="#1e3a8a", linewidth=0.6)
    ax1.axvline(0.5, color="#f59e0b", linestyle="--", linewidth=1.4)
    ax1.text(0.56, 93, "100 页路由拐点\n≥100p 切深思", fontsize=8.5, color="#b45309", fontweight="bold")
    for bars in (b1, b2):
        for bar in bars:
            h = bar.get_height()
            ax1.text(bar.get_x() + bar.get_width()/2, h + 2, f"{h}%", ha="center", va="bottom", fontsize=8.5)
    ax1.set_ylim(0, 114)
    ax1.set_xticks(x)
    ax1.set_xticklabels(buckets, fontsize=9)
    ax1.set_ylabel("通过率 (%)", fontsize=10, fontweight="bold")
    ax1.set_title("LongDoc-20（3,536 页库外长书）：快/深边界", fontsize=11, fontweight="bold")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    ax1.legend(loc="upper right", fontsize=8.5)

    # Right: TOC-Guided Long-Document Retrieval A/B (541p/100p/92p)
    metrics = ["通过率 (%)", "要点覆盖率 (%)", "零幻觉率 (%)"]
    toc_off = [83.3, 83.3, 100.0]
    toc_on = [100.0, 100.0, 100.0]
    x2 = np.arange(len(metrics))
    c1 = ax2.bar(x2 - w/2, toc_off, w, label="平铺检索 TOC=OFF (6.40s)", color="#cbd5e1")
    c2 = ax2.bar(x2 + w/2, toc_on, w, label="目录树引导 TOC=ON (5.55s)", color="#10b981")
    for bars in (c1, c2):
        for bar in bars:
            h = bar.get_height()
            ax2.text(bar.get_x() + bar.get_width()/2, h + 1.8, f"{h:.1f}%", ha="center", va="bottom", fontsize=8.2)
    ax2.set_ylim(0, 116)
    ax2.set_xticks(x2)
    ax2.set_xticklabels(metrics, fontsize=9)
    ax2.set_title("超长书目录树引导 A/B（541p/100p/92p）", fontsize=11, fontweight="bold")
    ax2.grid(axis="y", linestyle="--", alpha=0.4)
    ax2.legend(loc="lower right", fontsize=8.2)

    plt.tight_layout()
    fig.savefig(OUT_DIR / "fig3_longdoc_toc_boundary.png", bbox_inches="tight")
    plt.close(fig)


def fig4_vectordb():
    backends = ["SQLite+NumPy\n(精确内积)", "Chroma\n(Persistent HNSW)", "LanceDB\n(Columnar+FTS)", "Qdrant\n(Local Embedded)"]
    g_p50 = [3.39, 4.31, 111.43, 125.23]
    f_p50 = [2.43, 43.28, 100.53, 414.43]

    fig, ax = plt.subplots(figsize=(8.6, 4.5))
    x = np.arange(len(backends))
    w = 0.35
    b1 = ax.bar(x - w/2, g_p50, w, label="全局 Dense Top-40 P50 (ms)", color="#3b82f6")
    b2 = ax.bar(x + w/2, f_p50, w, label="页码区间过滤 Top-20 P50 (ms)", color="#f59e0b")
    ax.set_yscale("log")
    ax.set_ylim(1, 900)
    for bars in (b1, b2):
        for bar in bars:
            h = bar.get_height()
            ax.text(bar.get_x() + bar.get_width()/2, h * 1.12, f"{h:.1f}ms", ha="center", va="bottom", fontsize=8.5)
    ax.set_xticks(x)
    ax.set_xticklabels(backends, fontsize=9.5, fontweight="bold")
    ax.set_ylabel("检索延迟 P50 (ms, 对数坐标)", fontsize=10, fontweight="bold")
    ax.set_title("四路向量库工程实测（24,330 × 1024 维真实语料）：全局 vs 页码过滤延迟", fontsize=11.5, fontweight="bold", pad=10)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(loc="upper left", fontsize=9)
    plt.tight_layout()
    fig.savefig(OUT_DIR / "fig4_vectordb_bench.png", bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    fig1_pareto()
    fig2_radar()
    fig3_longdoc_toc()
    fig4_vectordb()
    print("Generated 4 charts in", OUT_DIR)
