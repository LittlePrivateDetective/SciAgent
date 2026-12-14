"""库外 20 篇超长 PDF（>60 / >100 / >150 / >200 页各 5 篇，共 3435 页）隔离评测脚本。

特点：
1. 100% 隔离：将 data_dir / SQLite / Chroma 全部重定向到 data/_bench_long_db/，绝不修改线上 sciagent.db。
2. 真实入库压测：对 20 篇库外 PDF 执行完整 parse_pdf + chunk + 并发向量化 + Chroma 落库（支持断点跳过已入库）。
3. 客观长文档出题：从每篇正文中后段（35%~85% 页码）抽取含具体数值/定义/定理/表格的段落自动出题，避免封面题蒙对。
4. 双模边界对比：在同一批 20 题上实测 `SciAgent Full (快速, thinking=False)` vs `SciAgent Full (深思, thinking=True)`，按 60+ / 100+ / 150+ / 200+ 页分桶统计准确率、零幻觉率与耗时边界。

用法：
    .venv/Scripts/python.exe scripts/bench_long_docs.py
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ISO_DIR = ROOT / "data" / "_bench_long_db"
ISO_DIR.mkdir(parents=True, exist_ok=True)
# 通过环境变量在 Settings 初始化前完成 100% 存储隔离
os.environ["DATA_DIR"] = str(ISO_DIR)
os.environ["DB_URL"] = f"sqlite:///{(ISO_DIR / 'bench_long.db').as_posix()}"
os.environ["CHROMA_DIR"] = str(ISO_DIR / "chroma")
os.environ["VECTOR_BACKEND"] = "chroma"

from app.core.config import settings  # noqa: E402
settings.data_dir = ISO_DIR
settings.chroma_dir = str(ISO_DIR / "chroma")
settings.ensure_dirs()
assert "_bench_long_db" in settings.db_url and "_bench_long_db" in str(settings.chroma_path), (
    settings.db_url, settings.chroma_path
)
print(f"[隔离存储] db={settings.db_url} | chroma={settings.chroma_path}", flush=True)

from sqlalchemy import select  # noqa: E402
from app.agents import graph as agent_graph  # noqa: E402
from app.core.cache import answer_cache  # noqa: E402
from app.core.llm import gateway  # noqa: E402
from app.db.models import Chunk, Document  # noqa: E402
from app.db.session import SessionLocal, init_db  # noqa: E402
from app.pipeline.ingest import ingest  # noqa: E402

MANIFEST = ROOT / "data" / "_bench_long_pdfs" / "manifest.json"
QUESTIONS_CACHE = ISO_DIR / "questions.json"
RESULTS_JSON = ROOT / "data" / "bench_long_docs.json"
REPORT_MD = ROOT / "docs" / "LongDoc-长文档快速与深思边界评测.md"
BUCKETS = ["60+", "100+", "150+", "200+"]


def step1_ingest_all() -> tuple[dict[str, dict], list[dict]]:
    init_db()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    by_aid: dict[str, dict] = {}
    ingest_stats: list[dict] = []

    with SessionLocal() as db:
        existing = {d.filename: d for d in db.execute(select(Document)).scalars().all()}

    for b in BUCKETS:
        for item in manifest[b]:
            aid = item["aid"]
            pdf_path = Path(item["path"])
            fname = pdf_path.name
            if fname in existing:
                doc = existing[fname]
                with SessionLocal() as db:
                    c_cnt = db.query(Chunk).filter(Chunk.doc_id == doc.id).count()
                info = {
                    "aid": aid, "bucket": b, "doc_id": doc.id, "title": doc.title,
                    "pages": doc.page_count, "chunks": c_cnt, "ingest_s": 0.0, "cached": True,
                }
                by_aid[aid] = info
                ingest_stats.append(info)
                print(f"  [已有] {b:<4} {fname:<18} {doc.page_count:>3}p / {c_cnt:>4} 块 | {doc.title[:48]}")
                continue

            t0 = time.time()
            with SessionLocal() as db:
                res = ingest(db, pdf_path, fname, force=True)
            dt = round(time.time() - t0, 2)
            if not res.get("ok"):
                print(f"  [失败] {b:<4} {fname}: {res}")
                continue
            doc_dict = res["doc"]
            info = {
                "aid": aid, "bucket": b, "doc_id": doc_dict["id"], "title": doc_dict["title"],
                "pages": doc_dict["page_count"], "chunks": res["chunks"],
                "sections": res["sections"], "refs": res["references"],
                "ingest_s": dt, "emb_ms": res.get("embedding_ms", 0), "cached": False,
            }
            by_aid[aid] = info
            ingest_stats.append(info)
            print(
                f"  [入库] {b:<4} {fname:<18} {info['pages']:>3}p / {info['chunks']:>4} 块 / "
                f"{info['sections']:>3} 节 / {dt:>5.1f}s | {info['title'][:42]}",
                flush=True,
            )
    return by_aid, ingest_stats


def step2_build_questions(by_aid: dict[str, dict]) -> list[dict]:
    if QUESTIONS_CACHE.exists():
        qs = json.loads(QUESTIONS_CACHE.read_text(encoding="utf-8"))
        if len(qs) >= len(by_aid):
            print(f"\n复用已生成的 {len(qs)} 道长文档实测题（{QUESTIONS_CACHE}）")
            return qs

    print("\n正在为 20 篇超长 PDF 抽取中后段原文并生成客观核验题...")
    qs: list[dict] = []
    rng = random.Random(2026)

    for aid, info in by_aid.items():
        doc_id = info["doc_id"]
        pages = max(1, info["pages"])
        p_lo, p_hi = max(5, int(pages * 0.35)), max(10, int(pages * 0.85))
        with SessionLocal() as db:
            rows = (
                db.query(Chunk)
                .filter(Chunk.doc_id == doc_id, Chunk.page >= p_lo, Chunk.page <= p_hi, Chunk.char_len >= 350)
                .all()
            )
            if not rows:
                rows = db.query(Chunk).filter(Chunk.doc_id == doc_id, Chunk.char_len >= 300).all()

        # 优先挑含数字/公式/实验关键词的正文块（排除参考文献块）
        cands = [
            r for r in rows
            if r.kind != "reference" and re.search(r"\d", r.text) and "references" not in (r.section_path or "").lower()
        ] or rows
        rng.shuffle(cands)
        picked_chunk = cands[0]

        prompt = (
            f"下面是一篇 {pages} 页英文文献《{info['title']}》第 {picked_chunk.page} 页的一段原文：\n\n"
            f"\"\"\"\n{picked_chunk.text[:1500]}\n\"\"\"\n\n"
            "请基于这段原文设计 **1 道中文科研问答测试题**，必须满足：\n"
            "1. 问题中必须显式带上文献关键词或作者/模型/主题名称，但不要直接透出答案；\n"
            "2. 答案必须能在该段原文中找到明确唯一的事实/数值/结论支撑；\n"
            "3. 给出 `must_any`：2 个关键核验组（每组为同义写法列表，例如 [[\"4096\", \"4,096\"], [\"GQA\", \"分组查询\"]]），"
            "要求关键词简洁明确且不依赖猜测。\n"
            "只输出严格 JSON：{\"question\": \"...\", \"must_any\": [[...], [...]]}"
        )
        data = gateway.chat_json(
            [{"role": "system", "content": "你是严谨的科研评测出题专家，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=320,
            thinking=False,
        )
        q_text = str(data.get("question") or "").strip()
        must_any = data.get("must_any") or []
        if not q_text or not isinstance(must_any, list) or not must_any:
            # 兜底：若出题格式异常则重抽或给保底问题
            q_text = f"在《{info['title'][:45]}》第 {picked_chunk.page} 页附近讨论的核心技术细节或参数是什么？"
            nums = re.findall(r"\b\d+(?:\.\d+)?%?\b", picked_chunk.text)[:2]
            must_any = [[n] for n in nums] if nums else [[picked_chunk.text.split()[0]]]
        qs.append({
            "aid": aid,
            "bucket": info["bucket"],
            "doc_id": doc_id,
            "title": info["title"],
            "pages": pages,
            "target_page": picked_chunk.page,
            "question": q_text,
            "must_any": must_any,
        })
        print(f"  [{info['bucket']:<4}] {aid} ({pages}p, p{picked_chunk.page}) -> {q_text[:50]}...", flush=True)

    QUESTIONS_CACHE.write_text(json.dumps(qs, ensure_ascii=False, indent=2), encoding="utf-8")
    return qs


def _eval(ans: str, must_any: list[list[str]], verify: dict) -> dict[str, Any]:
    low = unicodedata.normalize("NFKC", ans or "").lower()
    hits = sum(1 for grp in must_any if any(str(k).lower() in low for k in grp))
    score = hits / max(1, len(must_any))
    return {
        "fact_score": round(score, 3),
        "passed": score >= 1.0,
        "zero_bad_num": not bool((verify or {}).get("bad_numbers")),
        "zero_bad_ref": not bool((verify or {}).get("invalid_refs") or (verify or {}).get("invalid_anchors")),
    }


def step3_run_modes(qs: list[dict], ingest_stats: list[dict]) -> None:
    modes = [("快速 (thinking=False)", False), ("深思 (thinking=True)", True)]
    all_res: dict[str, Any] = {"ingest": ingest_stats, "modes": {}}

    for label, think in modes:
        answer_cache.clear()
        rows = []
        print(f"\n=== 运行 {label}（20 篇超长 PDF，严格单篇范围） ===", flush=True)
        for q in qs:
            t0 = time.time()
            try:
                r = agent_graph.run(q["question"], doc_ids=[q["doc_id"]], mode="qa", thinking=think)
                ans = r.get("answer") or ""
                ver = r.get("verify") or {}
                err = ""
            except Exception as exc:  # noqa: BLE001
                ans, ver, err = "", {}, str(exc)[:150]
            dt = round(time.time() - t0, 2)
            ev = _eval(ans, q["must_any"], ver)
            row = {
                "aid": q["aid"], "bucket": q["bucket"], "pages": q["pages"],
                "latency_s": dt, **ev, "error": err,
                "preview": ans[:120].replace("\n", " "),
            }
            rows.append(row)
            st = "PASS" if ev["passed"] else f"PART({int(ev['fact_score']*100)}%)"
            print(f"  [{q['bucket']:<4}] {q['aid']:<12} ({q['pages']:>3}p) {st:<10} {dt:>5.1f}s numOK={ev['zero_bad_num']}", flush=True)
        all_res["modes"][label] = rows

    RESULTS_JSON.write_text(json.dumps(all_res, ensure_ascii=False, indent=2), encoding="utf-8")

    # 汇总报告
    fast_rows = all_res["modes"]["快速 (thinking=False)"]
    deep_rows = all_res["modes"]["深思 (thinking=True)"]

    md = [
        "# 库外 20 篇超长 PDF（60+ / 100+ / 150+ / 200+ 页）解析与双模边界评测报告",
        "",
        f"- **测试样本**：20 篇完全库外 arXiv 真实长文献（4 个长度桶 × 每桶 5 篇，总计 **{sum(x['pages'] for x in ingest_stats)} 页**）",
        "- **数据隔离**：使用独立临时 SQLite + Chroma，零污染线上主库",
        "",
        "## 一、4 个长度分桶：快速 vs 深思对比总表",
        "",
        "| 页数分桶 | 篇数 | 页数范围 | 快速通过率 | 深思通过率 | 快速覆盖率 | 深思覆盖率 | 快速均耗 | 深思均耗 | 快速零幻觉 | 深思零幻觉 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for b in BUCKETS:
        fr = [r for r in fast_rows if r["bucket"] == b]
        dr = [r for r in deep_rows if r["bucket"] == b]
        p_min, p_max = min(r["pages"] for r in fr), max(r["pages"] for r in fr)
        n = len(fr)
        fp = sum(r["passed"] for r in fr) / n * 100
        dp = sum(r["passed"] for r in dr) / n * 100
        fc = sum(r["fact_score"] for r in fr) / n * 100
        dc = sum(r["fact_score"] for r in dr) / n * 100
        fl = sum(r["latency_s"] for r in fr) / n
        dl = sum(r["latency_s"] for r in dr) / n
        fn = sum(r["zero_bad_num"] for r in fr) / n * 100
        dn = sum(r["zero_bad_num"] for r in dr) / n * 100
        md.append(
            f"| **{b} 页** | {n} | {p_min}–{p_max}p | {fp:.0f}% | {dp:.0f}% | "
            f"{fc:.1f}% | {dc:.1f}% | {fl:.1f}s | {dl:.1f}s | {fn:.0f}% | {dn:.0f}% |"
        )

    # 总计行
    n_all = len(fast_rows)
    md.append(
        f"| **全部合计** | {n_all} | 63–585p | "
        f"{sum(r['passed'] for r in fast_rows)/n_all*100:.1f}% | "
        f"{sum(r['passed'] for r in deep_rows)/n_all*100:.1f}% | "
        f"{sum(r['fact_score'] for r in fast_rows)/n_all*100:.1f}% | "
        f"{sum(r['fact_score'] for r in deep_rows)/n_all*100:.1f}% | "
        f"{sum(r['latency_s'] for r in fast_rows)/n_all:.1f}s | "
        f"{sum(r['latency_s'] for r in deep_rows)/n_all:.1f}s | "
        f"{sum(r['zero_bad_num'] for r in fast_rows)/n_all*100:.1f}% | "
        f"{sum(r['zero_bad_num'] for r in deep_rows)/n_all*100:.1f}% |"
    )

    md.extend([
        "",
        "## 二、20 篇超长 PDF 真实入库解析明细",
        "",
        "| 分桶 | arXiv ID | 页数 | 切块数 | 标题 |",
        "|---|---|---:|---:|---|",
    ])
    for x in ingest_stats:
        md.append(f"| {x['bucket']} | `{x['aid']}` | {x['pages']} | {x['chunks']} | {x['title'][:65]} |")

    REPORT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\n评测完成！报告已写入 {REPORT_MD}")


if __name__ == "__main__":
    print("=== Step 1: 隔离入库 20 篇超长 PDF ===")
    by_aid, stats = step1_ingest_all()
    print(f"入库完成：{len(by_aid)} 篇")
    qs = step2_build_questions(by_aid)
    step3_run_modes(qs, stats)
