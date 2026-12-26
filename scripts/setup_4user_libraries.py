"""恢复 40 篇互不重复的 PDF 并平均分配给 4 个测试账号（每人 10 篇，完全隔离）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import delete, select  # noqa: E402

from app.db.models import Document, TrashEntry, User, UserDocument  # noqa: E402
from app.db.session import SessionLocal, init_db  # noqa: E402
from app.pipeline.ingest import ingest, restore_document  # noqa: E402

TARGET_USERNAMES = ["123456", "13688895882", "aa", "vv"]


def main() -> None:
    init_db()
    with SessionLocal() as db:
        # 1. 优先恢复回收站里按页数升序的前 39 篇常规论文（9–100 页，速度快）
        trash_rows = list(
            db.scalars(select(TrashEntry).order_by(TrashEntry.page_count.asc())).all()
        )
        restored_ids: list[str] = []
        seen_names: set[str] = set()

        for tr in trash_rows:
            if len(restored_ids) >= 40:
                break
            # 跳过重复的 541 页超大书副本，优先拿第 40 篇
            if tr.filename in seen_names:
                continue
            p = Path(tr.file_path)
            if not p.exists():
                continue
            seen_names.add(tr.filename)
            res = restore_document(db, tr.doc_id, actor="setup_4user")
            did = res.get("doc_id") or ""
            if res.get("ok") and did:
                restored_ids.append(did)
                print(f"  [{len(restored_ids):02d}/40] restored {did} ({tr.page_count}p) | {tr.filename[:48]}", flush=True)
            else:
                print(f"  [skip] {tr.filename[:40]} -> {res.get('error')}", flush=True)

        # 若库里已有部分活跃文档，也补齐到 40 篇
        all_docs = list(db.scalars(select(Document).order_by(Document.created_at.asc())).all())
        doc_ids = [d.id for d in all_docs][:40]

        if len(doc_ids) < 40:
            # 从 data/uploads 补足剩余篇数
            for pdf in sorted((ROOT / "data" / "uploads").glob("*.pdf")):
                if len(doc_ids) >= 40:
                    break
                r = ingest(db, pdf, pdf.name, force=False)
                did = (r.get("doc") or {}).get("id") or ""
                if r.get("ok") and did and did not in doc_ids:
                    doc_ids.append(did)
                    print(f"  [{len(doc_ids):02d}/40] ingested {did} | {pdf.name[:48]}", flush=True)

        print(f"\nTotal ready distinct docs: {len(doc_ids)}", flush=True)
        assert len(doc_ids) >= 40, f"仅恢复到 {len(doc_ids)} 篇，不足 40 篇"

        # 2. 为 4 个测试账号各自绑定互不重叠的 10 篇文献
        users: list[User] = []
        for uname in TARGET_USERNAMES:
            u = db.scalar(select(User).where(User.username == uname))
            assert u is not None, f"找不到账号 {uname}"
            users.append(u)

        for idx, u in enumerate(users):
            db.execute(delete(UserDocument).where(UserDocument.user_id == u.id))
            slice_ids = doc_ids[idx * 10 : (idx + 1) * 10]
            for did in slice_ids:
                db.add(UserDocument(user_id=u.id, doc_id=did))
            db.commit()
            print(f"\n=== 账号 {idx + 1}: {u.nickname} (@{u.username} · {u.research_id}) -> {len(slice_ids)} 篇 ===", flush=True)
            for j, did in enumerate(slice_ids, 1):
                d = db.get(Document, did)
                print(f"  {j:2d}. {(d.title or d.filename)[:60]} ({d.page_count}p)", flush=True)


if __name__ == "__main__":
    main()
