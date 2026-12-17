"""阶段 3 单测：按科研 ID 加好友、创建/邀请码加入研究分组、转发问答富卡片（含检索文献清单与 PDF 下载）。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import Base, Document
from app.db.session import get_db
from app.main import app


@pytest.fixture()
def client(tmp_path: Path):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    # 预置一篇带真实临时 PDF 的文献，验证转发问答卡片自动补全文献清单与一键下载
    sample_pdf = tmp_path / "attention.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4\n%mock pdf content\n%%EOF")
    with Session() as db:
        db.add(Document(
            id="doc_attn_1",
            filename="attention.pdf",
            title="Attention Is All You Need",
            page_count=15,
            file_path=str(sample_pdf),
            status="ready",
        ))
        db.commit()

    def _override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


def _reg(client: TestClient, username: str, nickname: str) -> tuple[dict, dict]:
    r = client.post("/api/auth/register", json={
        "username": username,
        "password": "pass1234",
        "nickname": nickname,
    })
    assert r.status_code == 200
    d = r.json()
    return d["user"], {"Authorization": f"Bearer {d['token']}"}


def test_friend_dm_qa_card_forward_and_pdf_download(client: TestClient):
    alice, h_a = _reg(client, "alice_r", "爱丽丝")
    bob, h_b = _reg(client, "bob_r", "鲍勃")
    assert alice["research_id"] != bob["research_id"]

    # 爱丽丝通过鲍勃的科研 ID 添加好友并自动建立私信会话
    add = client.post("/api/chat/friends/add", json={"research_id": bob["research_id"]}, headers=h_a)
    assert add.status_code == 200
    dm_room = add.json()["room"]
    assert dm_room["kind"] == "dm"

    # 爱丽丝转发 AI 问答卡片（携带检索到的文献 ID）
    send = client.post(
        f"/api/chat/rooms/{dm_room['id']}/messages",
        json={
            "msg_type": "qa_card",
            "content": "这篇论文的缩放因子推导很清晰",
            "payload": {
                "question": "为什么要除以 sqrt(d_k)?",
                "answer": "防止点积方差过大导致 softmax 饱和。",
                "verdict": "100% 数值核验通过",
                "doc_ids": ["doc_attn_1"],
            },
        },
        headers=h_a,
    )
    assert send.status_code == 200
    msg = send.json()["message"]
    docs = msg["payload"]["docs"]
    assert len(docs) == 1
    assert docs[0]["title"] == "Attention Is All You Need"
    assert docs[0]["download_url"] == "/api/documents/doc_attn_1/download"

    # 鲍勃拉取会话列表 -> 看到 1 条未读；打开会话后收到卡片且未读清零
    rooms_b = client.get("/api/chat/rooms", headers=h_b).json()
    assert rooms_b["total_unread"] == 1
    msgs_b = client.get(f"/api/chat/rooms/{dm_room['id']}/messages", headers=h_b).json()
    assert len(msgs_b["messages"]) == 1
    assert msgs_b["messages"][0]["msg_type"] == "qa_card"

    rooms_b2 = client.get("/api/chat/rooms", headers=h_b).json()
    assert rooms_b2["total_unread"] == 0

    # 鲍勃点击卡片里的下载 PDF 链接
    dl = client.get(docs[0]["download_url"])
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/pdf"
    assert dl.content.startswith(b"%PDF-1.4")


def test_research_group_create_join_and_write_card_forward(client: TestClient):
    alice, h_a = _reg(client, "alice_g", "林同学")
    bob, h_b = _reg(client, "bob_g", "陈同学")

    # 爱丽丝创建研究分组
    cg = client.post("/api/chat/groups", json={"name": "多模态对齐小组"}, headers=h_a)
    assert cg.status_code == 200
    grp = cg.json()["room"]
    assert grp["kind"] == "group"
    assert len(grp["invite_code"]) == 6

    # 鲍勃凭 6 位邀请码入群
    jg = client.post("/api/chat/groups/join", json={"invite_code": grp["invite_code"]}, headers=h_b)
    assert jg.status_code == 200
    assert jg.json()["room"]["member_count"] == 2

    # 爱丽丝转发论文框架卡片进群
    fw = client.post(
        f"/api/chat/rooms/{grp['id']}/messages",
        json={
            "msg_type": "outline_card",
            "content": "v2 版框架大家看看",
            "payload": {"title": "Multimodal RAG", "version_label": "v2", "summary": "4 sections"},
        },
        headers=h_a,
    )
    assert fw.status_code == 200
    msgs = client.get(f"/api/chat/rooms/{grp['id']}/messages", headers=h_b).json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["msg_type"] == "outline_card"
    assert msgs[0]["payload"]["version_label"] == "v2"
