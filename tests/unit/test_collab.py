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


def test_stage4_annotations_visibility_rects_patch_share_and_export():
    """Stage 4: multi-user visibility (public/group/private), rects, PATCH edit/resolve, share_to_room & MD export."""
    import uuid
    from app.db.models import ChatRoom, User

    init_db()
    suf = uuid.uuid4().hex[:6]
    doc_id = f"doc_s4_{suf}"
    with SessionLocal() as db:
        db.add(Document(
            id=doc_id, filename=f"s4_{suf}.pdf",
            title="Stage 4 Reading Group Paper", file_path=f"s4_{suf}.pdf", page_count=12,
        ))
        db.commit()

    client = TestClient(app)
    created_users: list[str] = []
    created_rooms: list[str] = []
    try:
        # Register 3 users: Alice (group owner), Bob (group member), Carol (outsider)
        def _reg(name: str):
            r = client.post("/api/auth/register", json={"username": name, "password": "pw1234", "nickname": name})
            assert r.status_code == 200
            d = r.json()
            created_users.append(d["user"]["id"])
            return d["token"], d["user"]

        tok_a, u_a = _reg(f"s4_alice_{suf}")
        tok_b, u_b = _reg(f"s4_bob_{suf}")
        tok_c, u_c = _reg(f"s4_carol_{suf}")
        ha = {"Authorization": f"Bearer {tok_a}"}
        hb = {"Authorization": f"Bearer {tok_b}"}
        hc = {"Authorization": f"Bearer {tok_c}"}

        # Alice creates a Research Group and Bob joins via invite code
        rg = client.post("/api/chat/groups", json={"name": f"NLP组会_{suf}"}, headers=ha)
        assert rg.status_code == 200
        room = rg.json()["room"]
        created_rooms.append(room["id"])
        rj = client.post("/api/chat/groups/join", json={"invite_code": room["invite_code"]}, headers=hb)
        assert rj.status_code == 200

        # 1. Alice creates a private annotation with normalized rects (clamped out-of-range)
        r_priv = client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=ha,
            json={
                "page": 2,
                "quote": "Sparse attention reduces quadratic memory.",
                "note": "我自己的草稿备注",
                "color": "green",
                "tag": "method",
                "visibility": "private",
                "rects": [[-0.1, 0.2, 1.2, 0.25], [0.1, 0.26, 0.5, 0.29], [0.5, 0.5, 0.5, 0.5]],
            },
        )
        assert r_priv.status_code == 200
        priv = r_priv.json()
        assert priv["visibility"] == "private"
        assert priv["tag"] == "method"
        assert priv["status"] == "open"
        assert len(priv["rects"]) == 2
        assert priv["rects"][0] == [0.0, 0.2, 1.0, 0.25]

        # 2. Alice creates a group annotation with share_to_room=True
        r_grp = client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=ha,
            json={
                "page": 4,
                "quote": "Table 2 shows +3.4% mIoU improvement.",
                "note": "大家核对一下 Table 2 基线参数量是否对齐",
                "color": "rose",
                "tag": "question",
                "visibility": "group",
                "room_id": room["id"],
                "rects": [[0.12, 0.44, 0.78, 0.48]],
                "share_to_room": True,
            },
        )
        assert r_grp.status_code == 200
        grp = r_grp.json()
        assert grp["visibility"] == "group"
        assert grp["room_id"] == room["id"]
        assert grp["room_name"] == f"NLP组会_{suf}"
        assert grp.get("shared_message_id")

        # Verify the annotation_card was auto-posted in group chat!
        r_msgs = client.get(f"/api/chat/rooms/{room['id']}/messages", headers=hb)
        assert r_msgs.status_code == 200
        msgs = r_msgs.json()["messages"]
        assert any(m["msg_type"] == "annotation_card" and m["payload"].get("ann_id") == grp["id"] for m in msgs)

        # 3. Carol (outsider) cannot create or view group/private annotations
        r_forbid = client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=hc,
            json={"page": 4, "note": "试图混入分组", "visibility": "group", "room_id": room["id"]},
        )
        assert r_forbid.status_code == 403

        list_a = client.get(f"/api/documents/{doc_id}/annotations", headers=ha).json()
        list_b = client.get(f"/api/documents/{doc_id}/annotations", headers=hb).json()
        list_c = client.get(f"/api/documents/{doc_id}/annotations", headers=hc).json()
        assert {x["id"] for x in list_a["items"]} == {priv["id"], grp["id"]}
        assert {x["id"] for x in list_b["items"]} == {grp["id"]}
        assert list_c["items"] == []
        assert list_a["page_counts"] == {"2": 1, "4": 1}

        # 4. Bob (group member) can reply and mark group annotation resolved, but CANNOT edit Alice's note
        r_rep = client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=hb,
            json={"note": "已复核，参数量与 Swin-T 完全对齐", "parent_id": grp["id"]},
        )
        assert r_rep.status_code == 200
        assert r_rep.json()["visibility"] == "group"
        assert r_rep.json()["page"] == 4

        r_bad_edit = client.patch(f"/api/annotations/{grp['id']}", headers=hb, json={"note": "篡改"})
        assert r_bad_edit.status_code == 403

        r_res = client.patch(f"/api/annotations/{grp['id']}", headers=hb, json={"status": "resolved"})
        assert r_res.status_code == 200
        assert r_res.json()["status"] == "resolved"

        # 5. Alice (author) can edit her own annotation
        r_edit = client.patch(
            f"/api/annotations/{priv['id']}",
            headers=ha,
            json={"note": "更新后的私密草稿", "tag": "todo"},
        )
        assert r_edit.status_code == 200
        assert r_edit.json()["note"] == "更新后的私密草稿"
        assert r_edit.json()["tag"] == "todo"

        # 6. Markdown export includes visible annotations and replies, excludes private for Bob
        exp_b = client.get(f"/api/documents/{doc_id}/annotations/export", headers=hb)
        assert exp_b.status_code == 200
        md_b = exp_b.json()["markdown"]
        assert "Table 2" in md_b
        assert "已复核" in md_b
        assert "✓ 已解决" in md_b
        assert "更新后的私密草稿" not in md_b

        # 7. Bob cannot delete Alice's annotation, but Alice (group owner) can delete Bob's reply
        assert client.delete(f"/api/annotations/{grp['id']}", headers=hb).status_code == 403
        assert client.delete(f"/api/annotations/{r_rep.json()['id']}", headers=ha).status_code == 200
    finally:
        with SessionLocal() as db:
            d = db.get(Document, doc_id)
            if d:
                db.delete(d)
            for rid in created_rooms:
                rm = db.get(ChatRoom, rid)
                if rm:
                    db.delete(rm)
            for uid in created_users:
                u = db.get(User, uid)
                if u:
                    db.delete(u)
            db.commit()
