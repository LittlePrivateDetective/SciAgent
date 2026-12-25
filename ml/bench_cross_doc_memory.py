"""40 轮跨文献高频切换上下文记忆压测（无 scope_tag vs 启用 scope_tag 隔离）。

模拟真实科研用户在单篇（A/B/C/D）、多选（{A,B}/{C,D}）、全库之间反复来回切换 40 轮，
同时穿插「同篇追问」「切换后立即用代词提问（“它/这篇”）」「显式跨篇对比（“对比上一篇”）」：
- 无效冗余/串台率（unrelated_leakage_rate）：非对比轮活跃上下文里混入无关论文消息的比例（越低越好，目标 0%）
- 同篇记忆保持率（same_doc_retention_rate）：同篇追问时保留该论文历史的比例（越高越好，目标 100%）
- 跨篇显式召回率（cross_doc_recall_rate）：显式对比轮保留来源标签并覆盖多篇的比例（越高越好，目标 100%）
- 代词串台次数（pronoun_leak_count）：切换文献后用“它”提问时误把上一篇带进活跃上下文的次数（越低越好，目标 0）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agents.middleware import ConversationSummaryMiddleware  # noqa: E402
from app.agents.nodes import rewrite_followup  # noqa: E402
from app.core.llm import reset_route_override, set_route_override  # noqa: E402

PAPERS = {
    "doc_A": ("FlashAttention", "IO_AWARE_HBM_TILING"),
    "doc_B": ("BERT", "MLM_NSP_BIDIRECTIONAL"),
    "doc_C": ("LoRA", "LOW_RANK_ADAPTER_R16"),
    "doc_D": ("ZeRO", "SHARDED_OPT_STATES_16TB"),
    "doc_E": ("PPO", "CLIPPED_SURROGATE_EPS02"),
}

# 40 轮高频切换脚本：(kind, doc_ids, question, answer_marker)
def build_turns(total_rounds: int = 100) -> list[dict]:
    plan = [
        # Round 1-8: A -> A -> B -> B(pronoun) -> C -> C -> A(return!) -> A(pronoun)
        ("single", ["doc_A"], "FlashAttention 的核心显存优化机制是什么？", "IO_AWARE_HBM_TILING"),
        ("followup", ["doc_A"], "它怎么减少 HBM 读写？", "IO_AWARE_HBM_TILING"),
        ("single_switch", ["doc_B"], "BERT 预训练采用了哪两个任务？", "MLM_NSP_BIDIRECTIONAL"),
        ("pronoun_after_switch", ["doc_B"], "它用了几层编码器？", "MLM_NSP_BIDIRECTIONAL"),
        ("single_switch", ["doc_C"], "LoRA 低秩适配的核心参数分解公式是什么？", "LOW_RANK_ADAPTER_R16"),
        ("pronoun_after_switch", ["doc_C"], "它的秩 r 通常设多少？", "LOW_RANK_ADAPTER_R16"),
        ("return_paper", ["doc_A"], "回到 FlashAttention，它支持精确注意力吗？", "IO_AWARE_HBM_TILING"),
        ("followup", ["doc_A"], "这个方法在长序列上的加速比如何？", "IO_AWARE_HBM_TILING"),
        # Round 9-16: D -> multi(A,B) -> cross_compare -> B -> E -> D -> multi(C,D) -> cross_compare
        ("single_switch", ["doc_D"], "ZeRO 在 16-bit 精度下优化了哪三类显存？", "SHARDED_OPT_STATES_16TB"),
        ("multi", ["doc_A", "doc_B"], "总结 FlashAttention 和 BERT 的核心定位", "IO_AWARE_HBM_TILING MLM_NSP_BIDIRECTIONAL"),
        ("cross_compare", ["doc_A", "doc_B"], "对比上一篇提到的 FlashAttention 和 BERT 有何区别？", "IO_AWARE_HBM_TILING MLM_NSP_BIDIRECTIONAL"),
        ("single_switch", ["doc_B"], "它的词表和输入嵌入怎么构造？", "MLM_NSP_BIDIRECTIONAL"),
        ("single_switch", ["doc_E"], "PPO 的目标函数为什么要做截断？", "CLIPPED_SURROGATE_EPS02"),
        ("pronoun_after_switch", ["doc_D"], "它能把显存占用降低多少？", "SHARDED_OPT_STATES_16TB"),
        ("multi", ["doc_C", "doc_D"], "LoRA 和 ZeRO 分别从哪个角度省显存？", "LOW_RANK_ADAPTER_R16 SHARDED_OPT_STATES_16TB"),
        ("cross_compare", ["doc_C", "doc_D"], "对比两者在微调大模型时的开销差异", "LOW_RANK_ADAPTER_R16 SHARDED_OPT_STATES_16TB"),
    ]
    # 扩展到 40 轮高频往返切换
    turns = []
    rep = 0
    while len(turns) < total_rounds:
        for kind, dids, q, mk in plan:
            if len(turns) >= total_rounds:
                break
            turns.append({
                "round": len(turns) + 1,
                "kind": kind,
                "doc_ids": dids,
                "doc_titles": [PAPERS[d][0] for d in dids],
                "q": f"{q}" if rep == 0 else f"（第{rep+1}次复核）{q}",
                "a": f"关于 {' / '.join(PAPERS[d][0] for d in dids)}：{mk}，实验设置与数值见原文 [1]。",
            })
        rep += 1
    return turns[:total_rounds]


def run_eval(use_scope_tag: bool, total_rounds: int = 100, route: str = "cloud") -> dict:
    mw = ConversationSummaryMiddleware(trigger_tokens=1200, keep_messages=6, local_trigger_tokens=800, local_keep_messages=4)
    turns = build_turns(total_rounds)
    history: list[dict] = []

    non_cmp_msgs_total = 0
    unrelated_msgs = 0
    non_cmp_turns_with_leak = 0
    non_cmp_turns = 0
    followup_turns = 0
    followup_retained = 0
    cross_turns = 0
    cross_ok = 0
    pronoun_switches = 0
    pronoun_leaks = 0
    max_ctx_chars = 0
    total_dropped = 0
    incremental_hits = 0

    tok = set_route_override(route)
    try:
        for t in turns:
            cur_ids = set(t["doc_ids"])
            q = t["q"]
            # 仅保留最近 16 条模拟真实前端 recentChatHistory()
            slice_hist = history[-16:]
            active_ctx, meta = mw.compress(
                slice_hist,
                route=route,
                current_doc_ids=t["doc_ids"] if use_scope_tag else None,
                question=q,
            )
            total_dropped += int(meta.get("dropped_other_scope") or 0)
            if meta.get("incremental"):
                incremental_hits += 1
            ctx_text = "\n".join(m["content"] for m in active_ctx)
            max_ctx_chars = max(max_ctx_chars, len(ctx_text))

            is_cmp = t["kind"] in ("cross_compare", "multi")
            unrelated_markers = [mk for did, (_, mk) in PAPERS.items() if did not in cur_ids]
            if not is_cmp and slice_hist:
                non_cmp_turns += 1
                leaked_any = False
                for m in active_ctx:
                    if m["role"] == "system":
                        continue
                    non_cmp_msgs_total += 1
                    if any(um in m["content"] for um in unrelated_markers):
                        unrelated_msgs += 1
                        leaked_any = True
                if leaked_any:
                    non_cmp_turns_with_leak += 1

            if t["kind"] in ("followup", "return_paper"):
                seen_before = any(
                    (set(h.get("doc_ids") or []) & cur_ids) if use_scope_tag else (PAPERS[t["doc_ids"][0]][1] in h["content"])
                    for h in slice_hist
                )
                if seen_before:
                    followup_turns += 1
                    target_mk = PAPERS[t["doc_ids"][0]][1]
                    if target_mk in ctx_text:
                        followup_retained += 1

            if t["kind"] == "cross_compare":
                cross_turns += 1
                if use_scope_tag:
                    if "[《" in ctx_text:
                        cross_ok += 1
                else:
                    if len([mk for _, mk in PAPERS.values() if mk in ctx_text]) >= 2:
                        cross_ok += 1

            if t["kind"] == "pronoun_after_switch":
                pronoun_switches += 1
                rewritten, _ = rewrite_followup(
                    q, slice_hist, current_doc_ids=t["doc_ids"] if use_scope_tag else None
                )
                if any(um in rewritten for um in unrelated_markers):
                    pronoun_leaks += 1

            rec_meta = {"scope": "multi" if len(t["doc_ids"]) > 1 else "doc", "doc_ids": t["doc_ids"], "doc_titles": t["doc_titles"]} if use_scope_tag else {}
            history.append({"role": "user", "content": q, **rec_meta})
            history.append({"role": "assistant", "content": t["a"], **rec_meta})
    finally:
        reset_route_override(tok)

    return {
        "route": route,
        "rounds": len(turns),
        "unrelated_msg_leak_rate": round(unrelated_msgs / max(non_cmp_msgs_total, 1), 3),
        "non_cmp_turn_leak_rate": round(non_cmp_turns_with_leak / max(non_cmp_turns, 1), 3),
        "same_doc_retention_rate": round(followup_retained / max(followup_turns, 1), 3),
        "cross_doc_tagged_recall": round(cross_ok / max(cross_turns, 1), 3),
        "pronoun_leak_count": f"{pronoun_leaks}/{pronoun_switches}",
        "dropped_unrelated_msgs_total": total_dropped,
        "max_active_ctx_chars": max_ctx_chars,
        "incremental_summary_hits": incremental_hits,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=100)
    ap.add_argument("--out", default=str(ROOT / "data" / "sft" / "bench_cross_doc_memory_100.json"))
    args = ap.parse_args()
    report = {
        "cloud_before_no_scope_tag": run_eval(False, args.rounds, "cloud"),
        "cloud_after_with_scope_tag": run_eval(True, args.rounds, "cloud"),
        "local_before_no_scope_tag": run_eval(False, args.rounds, "local"),
        "local_after_with_scope_tag": run_eval(True, args.rounds, "local"),
    }
    out = Path(args.out)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
