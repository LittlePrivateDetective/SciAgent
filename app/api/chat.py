"""阶段 3：类抖音私信 & 研究分组群聊（按科研 ID 加好友/建群/邀请码入群 + WebSocket 实时推送 + 富卡片转发与文献下载）。"""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.db.models import (
    ChatMember,
    ChatMessage,
    ChatRoom,
    Document,
    Friendship,
    User,
    UserSession,
)
from app.db.session import SessionLocal, get_db

chat_router = APIRouter(tags=["chat"])

_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


class _WSManager:
    """轻量内存 WebSocket 连接池：支持同一用户多标签页/双窗口实时收发。"""

    def __init__(self) -> None:
        self._conns: dict[str, set[WebSocket]] = {}

    async def connect(self, user_id: str, ws: WebSocket) -> None:
        await ws.accept()
        self._conns.setdefault(user_id, set()).add(ws)

    def disconnect(self, user_id: str, ws: WebSocket) -> None:
        bucket = self._conns.get(user_id)
        if bucket:
            bucket.discard(ws)
            if not bucket:
                self._conns.pop(user_id, None)

    def is_online(self, user_id: str) -> bool:
        return bool(self._conns.get(user_id))

    async def send_to_users(self, user_ids: list[str], event: dict[str, Any]) -> None:
        dead: list[tuple[str, WebSocket]] = []
        raw = json.dumps(event, ensure_ascii=False)
        for uid in set(user_ids):
            for ws in list(self._conns.get(uid) or ()):
                try:
                    await ws.send_text(raw)
                except Exception:
                    dead.append((uid, ws))
        for uid, ws in dead:
            self.disconnect(uid, ws)


ws_manager = _WSManager()


def _schedule_broadcast(user_ids: list[str], event: dict[str, Any]) -> None:
    """在同步/异步路由里安全触发 WebSocket 推送（无事件循环时静默跳过）。"""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(ws_manager.send_to_users(user_ids, event))
    except RuntimeError:
        pass


def _find_user_by_ident(db: Session, ident: str) -> User | None:
    key = (ident or "").strip()
    if not key:
        return None
    up = key.upper()
    rid = up if up.startswith("SA-") else f"SA-{up}"
    return db.scalar(
        select(User).where(
            or_(User.research_id == up, User.research_id == rid, User.username == key)
        )
    )


def _new_invite_code(db: Session) -> str:
    for _ in range(20):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if not db.scalar(select(ChatRoom.id).where(ChatRoom.invite_code == code)):
            return code
    return secrets.token_hex(3).upper()


def _find_or_create_dm(db: Session, u1_id: str, u2_id: str) -> ChatRoom:
    # 查找两人共有的 dm 房间
    r1 = set(
        db.scalars(
            select(ChatMember.room_id)
            .join(ChatRoom, ChatRoom.id == ChatMember.room_id)
            .where(ChatMember.user_id == u1_id, ChatRoom.kind == "dm")
        ).all()
    )
    if r1:
        shared = db.scalar(
            select(ChatMember.room_id).where(
                ChatMember.room_id.in_(r1),
                ChatMember.user_id == u2_id,
            )
        )
        if shared:
            room = db.get(ChatRoom, shared)
            if room:
                return room

    room = ChatRoom(kind="dm", name="", owner_id=u1_id)
    db.add(room)
    db.flush()
    now = datetime.now()
    db.add(ChatMember(room_id=room.id, user_id=u1_id, role="member", last_read_at=now))
    db.add(ChatMember(room_id=room.id, user_id=u2_id, role="member", last_read_at=now))
    db.commit()
    db.refresh(room)
    return room


def _serialize_room(db: Session, room: ChatRoom, me_id: str) -> dict[str, Any]:
    members = list(
        db.scalars(select(ChatMember).where(ChatMember.room_id == room.id)).all()
    )
    uid_list = [m.user_id for m in members]
    users = {
        u.id: u
        for u in db.scalars(select(User).where(User.id.in_(uid_list))).all()
    } if uid_list else {}

    my_mem = next((m for m in members if m.user_id == me_id), None)
    last_read = my_mem.last_read_at if my_mem and my_mem.last_read_at else datetime(2000, 1, 1)

    unread = (
        db.scalar(
            select(func.count(ChatMessage.id)).where(
                ChatMessage.room_id == room.id,
                ChatMessage.sender_id != me_id,
                ChatMessage.created_at > last_read,
            )
        )
        or 0
    )

    last_msg = db.scalar(
        select(ChatMessage)
        .where(ChatMessage.room_id == room.id)
        .order_by(desc(ChatMessage.created_at))
        .limit(1)
    )

    display_name = room.name
    avatar_color = "#2563eb"
    peer = None
    if room.kind == "dm":
        other_id = next((uid for uid in uid_list if uid != me_id), me_id)
        other = users.get(other_id)
        if other:
            display_name = other.nickname or other.username
            avatar_color = other.avatar_color or "#2563eb"
            peer = {**other.to_public(), "online": ws_manager.is_online(other.id)}

    preview = ""
    last_time = room.created_at.strftime("%H:%M") if room.created_at else ""
    last_ts = room.created_at.timestamp() if room.created_at else 0.0
    if last_msg:
        if last_msg.msg_type == "text":
            preview = (last_msg.content or "")[:44]
        else:
            labels = {
                "qa_card": "[科研问答卡片]",
                "outline_card": "[论文框架卡片]",
                "topology_card": "[架构图卡片]",
                "chart_card": "[数据图表卡片]",
                "translate_card": "[学术译文卡片]",
                "annotation_card": "[句级批注卡片]",
            }
            tag = labels.get(last_msg.msg_type, "[科研卡片]")
            preview = f"{tag} {(last_msg.content or '')[:32]}".strip()
        last_time = last_msg.created_at.strftime("%H:%M") if last_msg.created_at else last_time
        last_ts = last_msg.created_at.timestamp() if last_msg.created_at else last_ts

    return {
        "id": room.id,
        "kind": room.kind,
        "name": display_name or "未命名研究组",
        "invite_code": room.invite_code or "",
        "owner_id": room.owner_id,
        "avatar_color": avatar_color,
        "peer": peer,
        "member_count": len(members),
        "members": [
            {**users[m.user_id].to_public(), "role": m.role, "online": ws_manager.is_online(m.user_id)}
            for m in members
            if m.user_id in users
        ],
        "unread": int(unread),
        "last_preview": preview or "暂无消息，发条科研卡片聊聊吧",
        "last_time": last_time,
        "last_ts": last_ts,
    }


def _serialize_message(db: Session, msg: ChatMessage, sender: User | None = None) -> dict[str, Any]:
    u = sender or db.get(User, msg.sender_id)
    try:
        payload = json.loads(msg.payload_json or "{}")
    except Exception:
        payload = {}
    return {
        "id": msg.id,
        "room_id": msg.room_id,
        "sender_id": msg.sender_id,
        "sender": u.to_public() if u else {"id": msg.sender_id, "nickname": "研究员", "research_id": "", "avatar_color": "#2563eb"},
        "msg_type": msg.msg_type,
        "content": msg.content or "",
        "payload": payload,
        "created_at": msg.created_at.strftime("%Y-%m-%d %H:%M:%S") if msg.created_at else "",
        "time_short": msg.created_at.strftime("%H:%M") if msg.created_at else "",
    }


def _enrich_qa_payload(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """把转发问答卡片里的文献 ID 列表补齐为真实文献元数据 + 一键 PDF 下载链接。"""
    doc_ids: list[str] = []
    for d in payload.get("docs") or []:
        did = d.get("id") if isinstance(d, dict) else str(d)
        if did and did not in doc_ids:
            doc_ids.append(did)
    for did in payload.get("doc_ids") or []:
        if did and did not in doc_ids:
            doc_ids.append(str(did))

    if doc_ids:
        docs_map = {
            d.id: d
            for d in db.scalars(select(Document).where(Document.id.in_(doc_ids))).all()
        }
        enriched = []
        for did in doc_ids:
            doc = docs_map.get(did)
            if doc:
                enriched.append({
                    "id": doc.id,
                    "title": doc.title or doc.filename,
                    "filename": doc.filename,
                    "page_count": doc.page_count,
                    "download_url": f"/api/documents/{doc.id}/download",
                })
        if enriched:
            payload = {**payload, "docs": enriched}
    return payload


@chat_router.websocket("/ws/chat")
async def chat_websocket(ws: WebSocket, token: str = Query(default="")):
    user_id = ""
    if token:
        with SessionLocal() as db:
            sess = db.get(UserSession, token)
            if sess and (not sess.expires_at or sess.expires_at >= datetime.now()):
                user_id = sess.user_id
    if not user_id:
        await ws.close(code=4401)
        return
    await ws_manager.connect(user_id, ws)
    try:
        while True:
            raw = await ws.receive_text()
            if raw == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        ws_manager.disconnect(user_id, ws)
    except Exception:
        ws_manager.disconnect(user_id, ws)


class AddFriendIn(BaseModel):
    research_id: str = Field(..., min_length=2, max_length=64)


@chat_router.post("/api/chat/friends/add")
async def add_friend(
    body: AddFriendIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    target = _find_user_by_ident(db, body.research_id)
    if not target:
        raise HTTPException(404, "未找到该科研 ID 对应的研究员，请核对后重试")
    if target.id == user.id:
        raise HTTPException(400, "不能添加自己为好友")

    # 双向建立好友关系（幂等）
    for a, b in ((user.id, target.id), (target.id, user.id)):
        exists = db.scalar(
            select(Friendship.id).where(Friendship.user_id == a, Friendship.friend_id == b)
        )
        if not exists:
            db.add(Friendship(user_id=a, friend_id=b))
    db.commit()

    room = _find_or_create_dm(db, user.id, target.id)
    await ws_manager.send_to_users([user.id, target.id], {"event": "room_updated", "room_id": room.id})
    return {
        "ok": True,
        "friend": target.to_public(),
        "room": _serialize_room(db, room, user.id),
    }


@chat_router.get("/api/chat/friends")
def list_friends(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    fids = list(
        db.scalars(select(Friendship.friend_id).where(Friendship.user_id == user.id)).all()
    )
    if not fids:
        return {"ok": True, "friends": []}
    users = list(db.scalars(select(User).where(User.id.in_(fids))).all())
    return {
        "ok": True,
        "friends": [{**u.to_public(), "online": ws_manager.is_online(u.id)} for u in users],
    }


class CreateGroupIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    member_research_ids: list[str] = Field(default_factory=list)


@chat_router.post("/api/chat/groups")
async def create_group(
    body: CreateGroupIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    gname = body.name.strip()[:80]
    if not gname:
        raise HTTPException(400, "请填写研究分组名称")

    room = ChatRoom(
        kind="group",
        name=gname,
        invite_code=_new_invite_code(db),
        owner_id=user.id,
    )
    db.add(room)
    db.flush()
    now = datetime.now()
    db.add(ChatMember(room_id=room.id, user_id=user.id, role="owner", last_read_at=now))
    added_ids = [user.id]
    for ident in body.member_research_ids or []:
        t = _find_user_by_ident(db, ident)
        if t and t.id not in added_ids:
            db.add(ChatMember(room_id=room.id, user_id=t.id, role="member", last_read_at=now))
            added_ids.append(t.id)
    db.commit()
    db.refresh(room)

    await ws_manager.send_to_users(added_ids, {"event": "room_updated", "room_id": room.id})
    return {"ok": True, "room": _serialize_room(db, room, user.id)}


class JoinGroupIn(BaseModel):
    invite_code: str = Field(..., min_length=4, max_length=16)


@chat_router.post("/api/chat/groups/join")
async def join_group(
    body: JoinGroupIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    code = body.invite_code.strip().upper()
    room = db.scalar(select(ChatRoom).where(ChatRoom.kind == "group", ChatRoom.invite_code == code))
    if not room:
        raise HTTPException(404, "邀请码无效，未找到对应的研究分组")
    exists = db.scalar(
        select(ChatMember.id).where(ChatMember.room_id == room.id, ChatMember.user_id == user.id)
    )
    if not exists:
        db.add(ChatMember(room_id=room.id, user_id=user.id, role="member", last_read_at=datetime.now()))
        db.commit()
    mids = list(db.scalars(select(ChatMember.user_id).where(ChatMember.room_id == room.id)).all())
    await ws_manager.send_to_users(mids, {"event": "room_updated", "room_id": room.id})
    return {"ok": True, "room": _serialize_room(db, room, user.id)}


@chat_router.post("/api/chat/groups/{room_id}/invite")
async def invite_to_group(
    room_id: str,
    body: AddFriendIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    room = db.get(ChatRoom, room_id)
    if not room or room.kind != "group":
        raise HTTPException(404, "研究分组不存在")
    in_room = db.scalar(
        select(ChatMember.id).where(ChatMember.room_id == room.id, ChatMember.user_id == user.id)
    )
    if not in_room:
        raise HTTPException(403, "你不在该研究分组中")
    target = _find_user_by_ident(db, body.research_id)
    if not target:
        raise HTTPException(404, "未找到该科研 ID 对应的研究员")
    exists = db.scalar(
        select(ChatMember.id).where(ChatMember.room_id == room.id, ChatMember.user_id == target.id)
    )
    if not exists:
        db.add(ChatMember(room_id=room.id, user_id=target.id, role="member", last_read_at=datetime.now()))
        db.commit()
    mids = list(db.scalars(select(ChatMember.user_id).where(ChatMember.room_id == room.id)).all())
    await ws_manager.send_to_users(mids, {"event": "room_updated", "room_id": room.id})
    return {"ok": True, "room": _serialize_room(db, room, user.id)}


@chat_router.get("/api/chat/rooms")
def list_rooms(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rids = list(
        db.scalars(select(ChatMember.room_id).where(ChatMember.user_id == user.id)).all()
    )
    if not rids:
        return {"ok": True, "rooms": [], "total_unread": 0}
    rooms = list(db.scalars(select(ChatRoom).where(ChatRoom.id.in_(rids))).all())
    items = [_serialize_room(db, rm, user.id) for rm in rooms]
    items.sort(key=lambda x: x["last_ts"], reverse=True)
    total_unread = sum(x["unread"] for x in items)
    return {"ok": True, "rooms": items, "total_unread": total_unread}


@chat_router.get("/api/chat/rooms/{room_id}/messages")
def list_messages(
    room_id: str,
    limit: int = Query(default=80, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    mem = db.scalar(
        select(ChatMember).where(ChatMember.room_id == room_id, ChatMember.user_id == user.id)
    )
    if not mem:
        raise HTTPException(403, "无权访问该会话")
    mem.last_read_at = datetime.now()
    db.commit()

    rows = list(
        db.scalars(
            select(ChatMessage)
            .where(ChatMessage.room_id == room_id)
            .order_by(desc(ChatMessage.created_at))
            .limit(limit)
        ).all()
    )
    rows.reverse()
    sids = list({r.sender_id for r in rows})
    users = {
        u.id: u for u in db.scalars(select(User).where(User.id.in_(sids))).all()
    } if sids else {}
    return {
        "ok": True,
        "messages": [_serialize_message(db, r, users.get(r.sender_id)) for r in rows],
    }


class SendMessageIn(BaseModel):
    msg_type: str = Field(default="text", max_length=24)
    content: str = Field(default="", max_length=4000)
    payload: dict[str, Any] = Field(default_factory=dict)


@chat_router.post("/api/chat/rooms/{room_id}/messages")
async def send_message(
    room_id: str,
    body: SendMessageIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    mem = db.scalar(
        select(ChatMember).where(ChatMember.room_id == room_id, ChatMember.user_id == user.id)
    )
    if not mem:
        raise HTTPException(403, "你不在该会话中")

    mtype = body.msg_type or "text"
    content = (body.content or "").strip()
    payload = dict(body.payload or {})
    if mtype == "text" and not content:
        raise HTTPException(400, "消息内容不能为空")
    if mtype == "qa_card":
        payload = _enrich_qa_payload(db, payload)

    now = datetime.now()
    msg = ChatMessage(
        room_id=room_id,
        sender_id=user.id,
        msg_type=mtype,
        content=content,
        payload_json=json.dumps(payload, ensure_ascii=False),
        created_at=now,
    )
    db.add(msg)
    mem.last_read_at = now
    db.commit()
    db.refresh(msg)

    msg_dict = _serialize_message(db, msg, user)
    mids = list(db.scalars(select(ChatMember.user_id).where(ChatMember.room_id == room_id)).all())
    await ws_manager.send_to_users(
        mids,
        {"event": "new_message", "room_id": room_id, "message": msg_dict},
    )
    return {"ok": True, "message": msg_dict}


@chat_router.post("/api/chat/rooms/{room_id}/read")
def mark_read(
    room_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    mem = db.scalar(
        select(ChatMember).where(ChatMember.room_id == room_id, ChatMember.user_id == user.id)
    )
    if mem:
        mem.last_read_at = datetime.now()
        db.commit()
    return {"ok": True}


@chat_router.get("/api/documents/{doc_id}/download")
def download_document_pdf(doc_id: str, db: Session = Depends(get_db)):
    """供私信/研究群聊收到的科研问答卡片一键下载所检索的文献 PDF。"""
    doc = db.get(Document, doc_id)
    if not doc or not doc.file_path:
        raise HTTPException(404, "文献文件不存在")
    p = Path(doc.file_path)
    if not p.exists():
        raise HTTPException(404, "磁盘上找不到该 PDF 文件")
    fname = doc.filename or p.name
    encoded = quote(fname)
    return FileResponse(
        path=str(p),
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )
