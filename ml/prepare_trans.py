"""把库里已缓存的中英译文变成"翻译 SFT 样本"（v4 清洗增强版）。

v4 关键修复：
1. 剔除含 PDF 控制字符（\\x00-\\x1f/\\ufffd）或低中文占比的公式碎片脏样本（根治 TR-01 截断污染）；
2. 混合构造 1 段（25%）/ 2 段（55%）/ 3 段（20%）JSON 数组并严格控长（<=1150 字），
   确保 max_len=896 不截断 {"out": [...]}，强化 JSON 数组条数对齐能力；
3. 保持 system = _SYS_LITE 与线上完全一致，避免训练/推理提示漂移。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.rag.bilingual import _SYS_LITE, _degenerate, keep_verbatim  # noqa: E402
from app.rag.chunker import strip_carry  # noqa: E402

RE_NUM = re.compile(r"\d+(?:[.,]\d+)*%?")
RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]")
OUT = ROOT / "data" / "sft" / "trans.jsonl"


def _clean(text: str) -> str:
    return RE_CTRL.sub("", text or "").strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--max-pack-chars", type=int, default=1150, help="单组样本输入+输出字符上限，防止超过 max_len")
    args = ap.parse_args()

    con = sqlite3.connect(ROOT / "data" / "sciagent.db")
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select c.id, c.doc_id, c.page, c.idx, c.kind, c.text, t.zh "
        "from chunks c join translations t on t.chunk_id = c.id "
        "where t.model != 'verbatim' order by c.doc_id, c.page, c.idx"
    ).fetchall()
    con.close()

    pairs: list[tuple[str, str]] = []
    prev: dict[str, str] = {}
    dropped_ctrl = 0
    for r in rows:
        raw_src = strip_carry(prev.get(r["doc_id"], ""), r["text"] or "").strip()
        prev[r["doc_id"]] = r["text"] or ""
        raw_zh = (r["zh"] or "").strip()
        if RE_CTRL.search(raw_src) or RE_CTRL.search(raw_zh):
            dropped_ctrl += 1
            continue
        src = _clean(raw_src)
        zh = _clean(raw_zh)
        if not src or not zh or len(src) < 48 or len(src) > 850 or keep_verbatim(r["kind"], src):
            continue
        if _degenerate(src, zh):
            continue
        nums = set(RE_NUM.findall(src.replace(" ", "")))
        zh_ns = zh.replace(" ", "")
        if any(n not in zh_ns for n in nums):
            continue
        # 过滤公式残片/未译英文：译文中文占比须 >= 22%
        if len(RE_CJK.findall(zh)) < 0.22 * len(zh_ns):
            continue
        pairs.append((src, zh))

    # 混合 1 / 2 / 3 段打包（2, 2, 1, 2, 3 循环），严格控长防 896 token 截断
    pattern = [2, 2, 1, 2, 3]
    samples = []
    idx = 0
    step = 0
    while idx < len(pairs):
        want = pattern[step % len(pattern)]
        step += 1
        grp: list[tuple[str, str]] = []
        tot_chars = 0
        while idx < len(pairs) and len(grp) < want:
            s, z = pairs[idx]
            cost = len(s) + len(z)
            if grp and tot_chars + cost > args.max_pack_chars:
                break
            grp.append((s, z))
            tot_chars += cost
            idx += 1
        if not grp:
            idx += 1
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": _SYS_LITE},
                {"role": "user", "content": json.dumps([s for s, _ in grp], ensure_ascii=False)},
                {"role": "assistant", "content": json.dumps({"out": [z for _, z in grp]}, ensure_ascii=False)},
            ],
            "meta": {"source": "translation", "n_segs": len(grp)},
        })

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    seg_dist = {}
    for s in samples:
        k = s["meta"]["n_segs"]
        seg_dist[k] = seg_dist.get(k, 0) + 1
    print(
        f"翻译样本 {len(samples)} 条（可用译文 {len(pairs)} 段，过滤脏控制符 {dropped_ctrl} 段，"
        f"段数分布 {seg_dist}）→ {out_path}"
    )


if __name__ == "__main__":
    main()
