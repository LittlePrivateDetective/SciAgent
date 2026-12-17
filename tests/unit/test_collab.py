"""Unit tests for Reading Group Anchor Annotations & Shareable Verified QA Snapshots."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.db.models import Document
from app.db.session import SessionLocal, init_db
from app.main import app


def test_annotations_crud_and_threaded_replies():
    init_db()
    with SessionLocal() as db:
        doc = db.get(Document, "doc_collab_test")
        if not doc:
            doc = Document(
                id="doc_collab_test", filename="collab_test.pdf",
                title="Collab Test Paper", file_path="collab_test.pdf", page_count=10,
            )
            db.add(doc)
            db.commit()

    client = TestClient(app)
    try:
        # Create root annotation
        r1 = client.post(
            "/api/documents/doc_collab_test/annotations",
            json={
                "page": 3,
                "quote": "Attention is all you need.",
                "note": "这里复杂度 O(N^2) 可以讨论稀疏化",
                "author": "导师",
                "color": "blue",
            },
        )
        assert r1.status_code == 200
        root = r1.json()
        assert root["author"] == "导师"
        assert root["color"] == "blue"

        # Create threaded reply
        r2 = client.post(
            "/api/documents/doc_collab_test/annotations",
            json={
                "page": 3,
                "note": "收到，我下周组会补充 FlashAttention 对比",
                "author": "研究生A",
                "parent_id": root["id"],
            },
        )
        assert r2.status_code == 200
        rep = r2.json()
        assert rep["parent_id"] == root["id"]

        # List verifies nesting
        rl = client.get("/api/documents/doc_collab_test/annotations")
        assert rl.status_code == 200
        items = rl.json()["items"]
        hit = next(x for x in items if x["id"] == root["id"])
        assert len(hit["replies"]) == 1
        assert hit["replies"][0]["author"] == "研究生A"

        # Delete root cascades reply
        rd = client.delete(f"/api/annotations/{root['id']}")
        assert rd.status_code == 200
        rl2 = client.get("/api/documents/doc_collab_test/annotations").json()["items"]
        assert all(x["id"] not in {root["id"], rep["id"]} for x in rl2)
    finally:
        with SessionLocal() as db:
            d = db.get(Document, "doc_collab_test")
            if d:
                db.delete(d)
                db.commit()


def test_share_snapshot_json_and_xss_safe_html():
    init_db()
    client = TestClient(app)
    r = client.post(
        "/api/share",
        json={
            "question": "Transformer 在 WMT14 上的 BLEU 是多少？<script>alert(1)</script>",
            "answer": "达到 28.4 BLEU [1]。",
            "author": "张同学",
            "meta": "自动·快速 · 2.1s",
            "doc_title": "Attention Is All You Need",
            "verify": {"total": 2, "valid": 2, "bad_numbers": []},
            "evidence": [{"ref_num": 1, "doc_name": "1706.03762.pdf", "page": 1, "text": "achieves 28.4 BLEU"}],
        },
    )
    assert r.status_code == 200
    sid = r.json()["id"]
    assert r.json()["url"] == f"/share/{sid}"

    rj = client.get(f"/api/share/{sid}")
    assert rj.status_code == 200
    assert rj.json()["author"] == "张同学"

    rh = client.get(f"/share/{sid}")
    assert rh.status_code == 200
    assert "28.4 BLEU" in rh.text
    assert "数值绑核 ✓" in rh.text
    assert "<script>alert(1)</script>" not in rh.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rh.text

    # Clean up test snapshot so DB stays spotless
    from app.db.models import SharedSnapshot
    with SessionLocal() as db:
        snap = db.get(SharedSnapshot, sid)
        if snap:
            db.delete(snap)
            db.commit()
