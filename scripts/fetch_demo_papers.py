"""一键拉取公开 arXiv 演示论文集到 data/pdf/，便于评审或新环境快速复现。

用法：
    python scripts/fetch_demo_papers.py              # 下载 6 篇核心演示论文（含 v1/v7 去重样本）
    python scripts/fetch_demo_papers.py --limit 3    # 仅下载前 3 篇快速冒烟
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "pdf"

# 覆盖单篇问答、多篇对比、版本去重（Attention v1 vs v7）与引用图谱互引关系
DEMO_PAPERS: list[tuple[str, str, str]] = [
    ("1706.03762v1", "1706.03762v1.pdf", "Attention Is All You Need (v1)"),
    ("1706.03762v7", "1706.03762v7.pdf", "Attention Is All You Need (v7, 版本去重样本)"),
    ("1607.06450v1", "1607.06450v1.pdf", "Layer Normalization (被引基石论文)"),
    ("1810.04805v2", "1810.04805v2.pdf", "BERT: Pre-training of Deep Bidirectional Transformers"),
    ("1910.10683v4", "1910.10683v4.pdf", "T5: Exploring the Limits of Transfer Learning"),
    ("2005.14165v4", "2005.14165v4.pdf", "GPT-3: Language Models are Few-Shot Learners"),
]


def download_one(client: httpx.Client, arxiv_id: str, dest: Path) -> tuple[bool, str]:
    if dest.exists() and dest.stat().st_size > 10_000:
        return True, f"已存在 ({dest.stat().st_size // 1024} KB)，跳过"
    url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
    for attempt in range(1, 4):
        try:
            resp = client.get(url, follow_redirects=True)
            if resp.status_code == 200 and resp.content.startswith(b"%PDF-"):
                dest.write_bytes(resp.content)
                return True, f"下载完成 ({len(resp.content) // 1024} KB)"
            msg = f"HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
        if attempt < 3:
            time.sleep(2.0 * attempt)
    return False, f"失败: {msg}"


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 SciAgent 公开演示论文集")
    parser.add_argument("--limit", type=int, default=len(DEMO_PAPERS), help="最多下载篇数")
    parser.add_argument("--out", type=Path, default=OUT_DIR, help="保存目录，默认 data/pdf")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    targets = DEMO_PAPERS[: max(1, args.limit)]
    ok_count = 0

    headers = {"User-Agent": "SciAgent-DemoFetcher/1.0 (+https://github.com/LittlePrivateDetective/SciAgent)"}
    with httpx.Client(timeout=45.0, headers=headers) as client:
        for idx, (aid, fname, desc) in enumerate(targets, 1):
            dest = args.out / fname
            ok, note = download_one(client, aid, dest)
            mark = "OK" if ok else "FAIL"
            print(f"[{idx}/{len(targets)}] {mark:<4} {fname:<18} | {desc} -> {note}")
            if ok:
                ok_count += 1
            time.sleep(0.8)

    print(f"\n完成：{ok_count}/{len(targets)} 篇就绪，目录：{args.out}")
    print("启动服务后点击左侧「一键导入官方测试集」或调用 POST /api/library/rescan?sync=true 即可入库。")
    return 0 if ok_count == len(targets) else 1


if __name__ == "__main__":
    sys.exit(main())
