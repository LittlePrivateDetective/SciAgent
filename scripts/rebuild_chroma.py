"""把 SQLite 里的云端向量回灌到 Chroma。

背景：`data/chroma/sciagent_chunks` 曾出现 count=0 但系统照常启动的情况——
`ChromaVectorStore.search` 返回空列表，`hybrid.search` 拿到的稠密分数全 0，
于是融合退化成"纯 BM25 + 语料顺序兜底"，而日志里一行错都没有。
所以需要一个能一次性重建、且能校验结果的对账脚本。

数据源就是 `chunks.embedding`（SQLite 是唯一事实来源，Chroma 只是索引）。
只读 SQLite，只写 Chroma。

用法：
    .venv/Scripts/python.exe scripts/rebuild_chroma.py
    .venv/Scripts/python.exe scripts/rebuild_chroma.py --verify-only
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.db.models import Chunk  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.rag.embed import from_bytes  # noqa: E402

BATCH = 512


def verify() -> bool:
    from app.rag.store import get_store

    store = get_store()
    n = getattr(store._col, "count", lambda: 0)() if hasattr(store, "_col") else 0
    with SessionLocal() as db:
        want = db.scalar(
            select(Chunk.id).where(Chunk.embedding.is_not(None)).limit(1)
        )
        total = 0
        for _ in db.execute(select(Chunk.id).where(Chunk.embedding.is_not(None))):
            total += 1
    print(f"后端={store.name}  Chroma 向量={n}  SQLite 云端向量={total}")
    ok = store.name == "chroma" and n >= total * 0.99
    print("对账:", "通过" if ok else "不一致")
    return ok


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--batch", type=int, default=BATCH)
    args = ap.parse_args()

    if args.verify_only:
        sys.exit(0 if verify() else 1)

    from app.rag.store import ChromaVectorStore

    store = ChromaVectorStore()
    before = store._col.count()
    print(f"回灌前 Chroma 向量数：{before}")

    t0 = time.perf_counter()
    done = 0
    with SessionLocal() as db:
        stmt = (
            select(Chunk.id, Chunk.doc_id, Chunk.page, Chunk.text, Chunk.embedding)
            .where(Chunk.embedding.is_not(None))
            .execution_options(yield_per=args.batch)
        )
        buf: list[dict] = []
        for cid, did, page, text, blob in db.execute(stmt):
            buf.append({
                "id": cid,
                "doc_id": did,
                "page": int(page or 0),
                "text": text or "",
                "embedding": from_bytes(blob).tolist(),
            })
            if len(buf) >= args.batch:
                store.upsert(buf)
                done += len(buf)
                buf.clear()
                print(f"  已写入 {done}  用时 {time.perf_counter()-t0:.0f}s", flush=True)
        if buf:
            store.upsert(buf)
            done += len(buf)

    print(f"回灌完成：{done} 条，耗时 {time.perf_counter()-t0:.0f}s")
    sys.exit(0 if verify() else 1)


if __name__ == "__main__":
    main()
