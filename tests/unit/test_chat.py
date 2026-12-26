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



def test_chat_recall_group_manage_and_remove_friend(client: TestClient):
    alice, h_a = _reg(client, "alice_m", "林组长")
    bob, h_b = _reg(client, "bob_m", "陈同学")

    # 加好友 -> 发消息 -> 撤回消息
    add = client.post("/api/chat/friends/add", json={"research_id": bob["research_id"]}, headers=h_a)
    assert add.status_code == 200
    dm_id = add.json()["room"]["id"]

    s = client.post(
        f"/api/chat/rooms/{dm_id}/messages",
        json={"msg_type": "text", "content": "@陈同学 请看一下新实验"},
        headers=h_a,
    )
    assert s.status_code == 200
    mid = s.json()["message"]["id"]

    # 非本人不能撤回
    assert client.delete(f"/api/chat/messages/{mid}", headers=h_b).status_code == 403
    # 本人撤回成功（保留 recalled 留痕消息）
    assert client.delete(f"/api/chat/messages/{mid}", headers=h_a).status_code == 200
    after = client.get(f"/api/chat/rooms/{dm_id}/messages", headers=h_a).json()["messages"]
    assert len(after) == 1
    assert after[0]["msg_type"] == "recalled"
    assert after[0]["content"] == ""

    # 建群 -> 拉人 -> 查成员 -> 群主改名 -> 成员退群 -> 群主解散群
    grp = client.post("/api/chat/groups", json={"name": "旧群名"}, headers=h_a).json()["room"]
    client.post("/api/chat/groups/join", json={"invite_code": grp["invite_code"]}, headers=h_b)

    mem_resp = client.get(f"/api/chat/groups/{grp['id']}/members", headers=h_a)
    assert mem_resp.status_code == 200
    assert len(mem_resp.json()["members"]) == 2
    assert mem_resp.json()["my_role"] == "owner"

    # 非群主不能改名
    assert client.patch(f"/api/chat/groups/{grp['id']}", json={"name": "越权改名"}, headers=h_b).status_code == 403
    # 群主改名成功
    rn = client.patch(f"/api/chat/groups/{grp['id']}", json={"name": "新研究分组"}, headers=h_a)
    assert rn.status_code == 200 and rn.json()["name"] == "新研究分组"

    # 成员主动退群
    lv = client.delete(f"/api/chat/groups/{grp['id']}/members/{bob['id']}", headers=h_b)
    assert lv.status_code == 200
    assert len(client.get(f"/api/chat/groups/{grp['id']}/members", headers=h_a).json()["members"]) == 1

    # 群主解散群
    ds = client.delete(f"/api/chat/groups/{grp['id']}", headers=h_a)
    assert ds.status_code == 200

    # 删除好友
    rf = client.delete(f"/api/chat/friends/{bob['id']}", headers=h_a)
    assert rf.status_code == 200
    assert client.get("/api/chat/rooms", headers=h_a).json()["rooms"] == []



def test_chat_v3_eight_enhancements(client: TestClient):
    alice, h_a = _reg(client, "alice_e8", "林博")
    bob, h_b = _reg(client, "bob_e8", "陈硕")

    # 1) 好友验证申请 -> 对方查询申请 -> 同意 -> 设置备注名
    rq = client.post("/api/chat/friends/request", json={"research_id": bob["research_id"]}, headers=h_a)
    assert rq.status_code == 200 and rq.json()["status"] == "pending"

    reqs_b = client.get("/api/chat/friends/requests", headers=h_b).json()
    assert len(reqs_b["requests"]) == 1
    req_id = reqs_b["requests"][0]["id"]

    acc = client.post(f"/api/chat/friends/requests/{req_id}/respond", json={"accept": True}, headers=h_b)
    assert acc.status_code == 200 and acc.json()["accepted"] is True
    dm_id = acc.json()["room"]["id"]

    rk = client.patch(f"/api/chat/friends/{bob['id']}/remark", json={"remark": "同门师弟"}, headers=h_a)
    assert rk.status_code == 200 and rk.json()["remark"] == "同门师弟"
    rooms_a = client.get("/api/chat/rooms", headers=h_a).json()["rooms"]
    assert rooms_a[0]["name"] == "同门师弟"

    # 2) 置顶会话 + 群公告
    grp = client.post("/api/chat/groups", json={"name": "论文精读组"}, headers=h_a).json()["room"]
    client.post("/api/chat/groups/join", json={"invite_code": grp["invite_code"]}, headers=h_b)

    pin = client.post(f"/api/chat/rooms/{dm_id}/pin", headers=h_a)
    assert pin.status_code == 200 and pin.json()["pinned"] is True
    rooms_a2 = client.get("/api/chat/rooms", headers=h_a).json()["rooms"]
    assert rooms_a2[0]["id"] == dm_id and rooms_a2[0]["pinned"] is True

    ann = client.patch(
        f"/api/chat/groups/{grp['id']}/announcement",
        json={"announcement": "周五晚 8 点组会讨论 RAG 消融实验"},
        headers=h_a,
    )
    assert ann.status_code == 200 and "消融实验" in ann.json()["announcement"]

    # 3) 发送消息 -> 编辑消息 -> 引用回复 -> 对方已读回执
    m1 = client.post(
        f"/api/chat/rooms/{grp['id']}/messages",
        json={"msg_type": "text", "content": "初版消息"},
        headers=h_a,
    ).json()["message"]
    ed = client.patch(
        f"/api/chat/messages/{m1['id']}",
        json={"content": "修订后的消息"},
        headers=h_a,
    )
    assert ed.status_code == 200
    assert ed.json()["message"]["content"] == "修订后的消息"
    assert ed.json()["message"]["payload"]["edited"] is True

    m2 = client.post(
        f"/api/chat/rooms/{grp['id']}/messages",
        json={
            "msg_type": "text",
            "content": "收到，我来复现",
            "payload": {"reply_to": {"id": m1["id"], "sender_name": "林博", "preview": "修订后的消息"}},
        },
        headers=h_b,
    ).json()["message"]
    assert m2["payload"]["reply_to"]["id"] == m1["id"]

    # Bob 读会话 -> Alice 查询消息看到 m1 的 read_count >= 1
    client.post(f"/api/chat/rooms/{grp['id']}/read", headers=h_b)
    msgs_a = client.get(f"/api/chat/rooms/{grp['id']}/messages", headers=h_a).json()["messages"]
    m1_after = next(x for x in msgs_a if x["id"] == m1["id"])
    assert m1_after["read_count"] >= 1 and m1_after["total_others"] == 1

    # 4) 上传截图/附件并拉取
    up = client.post(
        "/api/chat/upload",
        files={"file": ("exp_plot.png", b"\x89PNG\r\n\x1a\nfakeimg", "image/png")},
        headers=h_a,
    )
    assert up.status_code == 200
    ud = up.json()
    assert ud["ok"] is True and ud["is_image"] is True
    got = client.get(ud["url"])
    assert got.status_code == 200 and got.content.startswith(b"\x89PNG")
