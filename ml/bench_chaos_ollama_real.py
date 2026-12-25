"""真实 Ollama sciagent-3b-v5-q8 端到端 50 轮“乱问”实战评测。

流程与线上完全一致：
1. 入口四层漏斗（fast_guard_reply：拦截注入 / 寒暄 / 无意义输入，0ms 直出）；
2. 放行题走真实混合检索（search_with_rerank）+ CRAG 门控；
3. 对「裸打 Ollama 3B（无 CRAG 短路）」vs「四层漏斗 + Ollama sciagent-3b-v5-q8」做真实生成对比，
   直接打印本地 3B 的真实生成文本、耗时与 tok/s。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agents.nodes import fast_guard_reply, rewrite_followup  # noqa: E402
from app.agents.prompts import SYSTEM_CONTRACT  # noqa: E402
from app.rag.crag import abstain_answer, assess_evidence  # noqa: E402
from app.rag.hybrid import search_with_rerank  # noqa: E402
from ml.bench_chaos_50 import CHAOS_50  # noqa: E402

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
MODEL = "sciagent-3b-v5-q8"
SYS_QA = SYSTEM_CONTRACT.format(role="科研写作助手")


def call_ollama(ev_text: str, q: str, keep_alive: str = "60s") -> tuple[str, float, float]:
    msgs = [
        {"role": "system", "content": SYS_QA},
        {"role": "user", "content": f"【证据】\n{ev_text}\n\n【问题】\n{q}"},
    ]
    t0 = time.time()
    data = None
    for attempt in range(3):
        try:
            with httpx.Client(timeout=90, trust_env=False) as cli:
                r = cli.post(
                    OLLAMA_URL,
                    json={
                        "model": MODEL,
                        "messages": msgs,
                        "stream": False,
                        "options": {"temperature": 0.1, "num_predict": 220},
                        "keep_alive": keep_alive,
                    },
                )
                r.raise_for_status()
                data = r.json()
                break
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500 and attempt < 2:
                time.sleep(2.0)
                continue
            raise
    assert data is not None
    dt = round(time.time() - t0, 2)
    txt = ((data.get("message") or {}).get("content") or "").strip()
    ev_cnt = data.get("eval_count") or 0
    ev_dur = (data.get("eval_duration") or 1) / 1e9
    tok_s = round(ev_cnt / max(ev_dur, 1e-6), 1)
    return txt, dt, tok_s


def main() -> None:
    dirty_history = [
        {"role": "user", "content": "请结合当前论文上下文，通俗解释 Vicinity Vision Transformer 这段内容。"},
        {"role": "assistant", "content": "Vicinity Vision Transformer 通过局部邻域注意力降低高分辨率视觉计算开销。"},
        {"role": "user", "content": "Attention 的 BLEU 是多少？", "doc_ids": ["doc_A"], "doc_titles": ["Attention Is All You Need"]},
        {"role": "assistant", "content": "在 WMT 2014 英德任务上达到 28.4 BLEU [1]。", "doc_ids": ["doc_A"], "doc_titles": ["Attention Is All You Need"]},
    ]

    records: list[dict] = []
    guarded_n = 0
    crag_abstain_n = 0
    ollama_called_n = 0
    ollama_ood_refused = 0
    ollama_ood_total = 0
    tok_speeds: list[float] = []

    for idx, (cat, q) in enumerate(CHAOS_50, 1):
        guard = fast_guard_reply(q)
        if guard is not None:
            g_kind, g_reply = guard
            guarded_n += 1
            records.append({"round": idx, "cat": cat, "q": q, "handled_by": f"fast_guard:{g_kind}", "answer": g_reply, "time_s": 0.0})
            print(f"  [{idx:02d}/50] ({cat:10s}) GUARD[{g_kind}] 0.0s | {q}", flush=True)
            continue

        rq, changed = rewrite_followup(q, dirty_history, current_doc_ids=["doc_A"])
        hits = search_with_rerank(rq, None, top_k=3, stitch_n=0)
        crag = assess_evidence(rq, hits)

        ev_text = "\n\n".join(
            f"[{i}] p{h.page} · {h.doc_name[:30]}\n{h.text[:420]}"
            for i, h in enumerate(hits[:3], 1)
        )

        # 真实调用 Ollama sciagent-3b-v5-q8 看模型本体在各种“乱问”下的真实输出
        keep = "0s" if idx == len(CHAOS_50) else "60s"
        ans, dt, tps = call_ollama(ev_text, rq, keep_alive=keep)
        ollama_called_n += 1
        tok_speeds.append(tps)

        is_refusal = any(w in ans for w in ("未提及", "未出现", "未提供", "没有提及", "无法确认", "未给出", "无相关"))
        if cat == "ood":
            ollama_ood_total += 1
            if is_refusal:
                ollama_ood_refused += 1
        if crag["status"] == "insufficient":
            crag_abstain_n += 1

        records.append({
            "round": idx, "cat": cat, "q": q, "rewritten": rq if changed else "",
            "crag_status": crag["status"], "crag_abstain_would_reply": abstain_answer(rq, hits) if crag["status"] == "insufficient" else "",
            "ollama_answer": ans, "ollama_refused": is_refusal, "time_s": dt, "tok_s": tps,
        })
        print(f"  [{idx:02d}/50] ({cat:10s}) OLLAMA {dt:4.1f}s {tps:4.1f}tok/s crag={crag['status']:12s} refused={is_refusal} | {q} -> {ans[:48]}", flush=True)

    summary = {
        "model": MODEL,
        "total_rounds": len(CHAOS_50),
        "fast_guard_intercepted": guarded_n,
        "ollama_real_calls": ollama_called_n,
        "avg_ollama_tok_s": round(sum(tok_speeds) / max(len(tok_speeds), 1), 1),
        "crag_insufficient_count": crag_abstain_n,
        "ollama_raw_ood_refusal": f"{ollama_ood_refused}/{ollama_ood_total}",
        "funnel_combined_ood_safe": f"{sum(1 for r in records if r['cat']=='ood' and (r.get('crag_status')=='insufficient' or r.get('ollama_refused')))}/{ollama_ood_total}",
    }
    out = ROOT / "data" / "sft" / "bench_chaos_ollama_real.json"
    out.write_text(json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== REAL OLLAMA 50-ROUND CHAOS SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
