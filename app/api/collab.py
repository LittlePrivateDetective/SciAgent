"""课题组多用户轻量协同路由（阶段 4 升级版）：
1. 句级锚点共享批注（/api/documents/{doc_id}/annotations）：
   - 绑定登录用户身份（兼容未登录旧调用）
   - 原位句级多行归一化高亮坐标（rects: [[x0,y0,x1,y1], ...]）
   - 分组可见性控制（public 全站课题组 / group 指定研究分组 / private 仅自己可见）
   - 标签分类（note/question/method/todo/agree）+ 讨论状态流转（open/resolved）+ 编辑
   - 可选一键同步到研究分组群聊（自动发 annotation_card 富卡片）+ WebSocket 实时广播
   - 一键导出结构化 Markdown 组会批注纪要
2. 可验证问答一键只读分享（/api/share 与 /share/{share_id}）
"""
from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import get_current_user_optional
from app.api.chat import _schedule_broadcast, _serialize_message, ws_manager
from app.db.models import (
    ChatMember,
    ChatMessage,
    ChatRoom,
    DocAnnotation,
    Document,
    SharedSnapshot,
    User,
)
from app.db.session import get_db

collab_router = APIRouter()

_ALLOWED_COLORS = {"yellow", "blue", "green", "rose"}
_ALLOWED_TAGS = {"note", "question", "method", "todo", "agree"}
_ALLOWED_VISIBILITY = {"public", "group", "private"}
_ALLOWED_STATUS = {"open", "resolved"}

_TAG_LABELS = {
    "note": "笔记",
    "question": "疑问",
    "method": "方法",
    "todo": "待复现",
    "agree": "亮点",
}


class AnnotationIn(BaseModel):
    page: int = 1
    quote: str = Field(default="", max_length=2000)
    note: str = Field(..., min_length=1, max_length=2000)
    author: str = Field(default="研究员", max_length=64)
    color: str = Field(default="yellow", max_length=16)
    tag: str = Field(default="note", max_length=24)
    visibility: str = Field(default="public", max_length=16)
    room_id: str = Field(default="", max_length=24)
    rects: list[list[float]] = Field(default_factory=list)
    parent_id: str = Field(default="", max_length=24)
    share_to_room: bool = False


class AnnotationPatchIn(BaseModel):
    note: str | None = Field(default=None, min_length=1, max_length=2000)
    color: str | None = Field(default=None, max_length=16)
    tag: str | None = Field(default=None, max_length=24)
    status: str | None = Field(default=None, max_length=16)
    visibility: str | None = Field(default=None, max_length=16)
    room_id: str | None = Field(default=None, max_length=24)


class ShareIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    answer: str = Field(..., min_length=1, max_length=20000)
    author: str = Field(default="研究员", max_length=64)
    meta: str = Field(default="", max_length=160)
    doc_title: str = Field(default="", max_length=255)
    verify: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)


def _sanitize_rects(raw: Any) -> list[list[float]]:
    if not isinstance(raw, list):
        return []
    out: list[list[float]] = []
    for item in raw[:40]:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            continue
        try:
            x0, y0, x1, y1 = (float(item[0]), float(item[1]), float(item[2]), float(item[3]))
        except (TypeError, ValueError):
            continue
        x0 = max(0.0, min(1.0, x0))
        y0 = max(0.0, min(1.0, y0))
        x1 = max(0.0, min(1.0, x1))
        y1 = max(0.0, min(1.0, y1))
        if x1 - x0 < 0.002 or y1 - y0 < 0.002:
            continue
        out.append([round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5)])
    return out


def _parse_rects(raw_json: str | None) -> list[list[float]]:
    if not raw_json:
        return []
    try:
        return _sanitize_rects(json.loads(raw_json))
    except (json.JSONDecodeError, TypeError):
        return []


def _user_room_roles(db: Session, user: User | None) -> dict[str, str]:
    if not user:
        return {}
    rows = db.execute(
        select(ChatMember.room_id, ChatMember.role).where(ChatMember.user_id == user.id)
    ).all()
    return {r[0]: (r[1] or "member") for r in rows}


def _can_view_ann(a: DocAnnotation, user: User | None, room_roles: dict[str, str]) -> bool:
    vis = a.visibility if a.visibility in _ALLOWED_VISIBILITY else "public"
    if vis == "public":
        return True
    if not user:
        return False
    if a.user_id and a.user_id == user.id:
        return True
    if vis == "private":
        return False
    if vis == "group":
        return bool(a.room_id and a.room_id in room_roles)
    return True


def _ser_ann(
    a: DocAnnotation,
    *,
    user: User | None = None,
    room_roles: dict[str, str] | None = None,
    users_map: dict[str, User] | None = None,
    rooms_map: dict[str, ChatRoom] | None = None,
) -> dict[str, Any]:
    vis = a.visibility if a.visibility in _ALLOWED_VISIBILITY else "public"
    tag = a.tag if a.tag in _ALLOWED_TAGS else "note"
    status = a.status if a.status in _ALLOWED_STATUS else "open"
    u = (users_map or {}).get(a.user_id) if a.user_id else None
    room = (rooms_map or {}).get(a.room_id) if a.room_id else None
    roles = room_roles or {}

    if not a.user_id:
        can_edit = True
        can_delete = True
    elif user:
        is_author = a.user_id == user.id
        is_group_owner = vis == "group" and bool(a.room_id) and roles.get(a.room_id) == "owner"
        can_edit = is_author
        can_delete = is_author or is_group_owner
    else:
        can_edit = False
        can_delete = False

    can_resolve = bool(
        can_edit
        or (user and vis == "public")
        or (user and vis == "group" and a.room_id in roles)
    )

    author_name = (u.nickname or u.username) if u else (a.author or "研究员")
    return {
        "id": a.id,
        "doc_id": a.doc_id,
        "user_id": a.user_id or "",
        "page": a.page,
        "quote": a.quote or "",
        "note": a.note or "",
        "author": author_name,
        "author_research_id": u.research_id if u else "",
        "author_avatar_color": (u.avatar_color or "#2f5bd7") if u else "#2f5bd7",
        "color": a.color if a.color in _ALLOWED_COLORS else "yellow",
        "tag": tag,
        "status": status,
        "visibility": vis,
        "room_id": a.room_id or "",
        "room_name": (room.name or "研究分组") if room else "",
        "rects": _parse_rects(a.rects_json),
        "parent_id": a.parent_id or "",
        "can_edit": can_edit,
        "can_delete": can_delete,
        "can_resolve": can_resolve,
        "created_at": a.created_at.strftime("%Y-%m-%d %H:%M") if a.created_at else "",
        "updated_at": a.updated_at.strftime("%Y-%m-%d %H:%M") if a.updated_at else "",
    }


def _broadcast_ann_event(
    db: Session,
    *,
    action: str,
    doc_id: str,
    ann_id: str,
    visibility: str,
    room_id: str,
    actor_user_id: str,
) -> None:
    targets: list[str] = []
    if visibility == "group" and room_id:
        targets = list(
            db.scalars(select(ChatMember.user_id).where(ChatMember.room_id == room_id)).all()
        )
    elif visibility == "private":
        if actor_user_id:
            targets = [actor_user_id]
    else:
        targets = ws_manager.online_user_ids()
    if targets:
        _schedule_broadcast(
            targets,
            {
                "event": "annotation_updated",
                "action": action,
                "doc_id": doc_id,
                "annotation_id": ann_id,
                "visibility": visibility,
                "room_id": room_id,
            },
        )


def _load_visible_tree(
    db: Session,
    doc_id: str,
    user: User | None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows = db.execute(
        select(DocAnnotation)
        .where(DocAnnotation.doc_id == doc_id)
        .order_by(DocAnnotation.created_at.asc())
    ).scalars().all()

    room_roles = _user_room_roles(db, user)
    uid_set = {r.user_id for r in rows if r.user_id}
    rid_set = {r.room_id for r in rows if r.room_id}
    users_map = {
        u.id: u for u in db.scalars(select(User).where(User.id.in_(uid_set))).all()
    } if uid_set else {}
    rooms_map = {
        rm.id: rm for rm in db.scalars(select(ChatRoom).where(ChatRoom.id.in_(rid_set))).all()
    } if rid_set else {}

    row_by_id = {r.id: r for r in rows}
    visible_roots: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    replies: list[tuple[DocAnnotation, dict[str, Any]]] = []

    for r in rows:
        if r.parent_id:
            parent_row = row_by_id.get(r.parent_id)
            if parent_row is not None and not _can_view_ann(parent_row, user, room_roles):
                continue
            if parent_row is None and not _can_view_ann(r, user, room_roles):
                continue
        else:
            if not _can_view_ann(r, user, room_roles):
                continue

        item = _ser_ann(
            r,
            user=user,
            room_roles=room_roles,
            users_map=users_map,
            rooms_map=rooms_map,
        )
        item["replies"] = []
        by_id[r.id] = item
        if r.parent_id:
            replies.append((r, item))
        else:
            visible_roots.append(item)

    for _r, rep in replies:
        parent = by_id.get(rep["parent_id"])
        if parent is not None:
            parent["replies"].append(rep)
        else:
            visible_roots.append(rep)

    page_counts: dict[str, int] = {}
    for item in visible_roots:
        k = str(item["page"])
        page_counts[k] = page_counts.get(k, 0) + 1

    visible_roots.reverse()  # 最新批注在前
    return visible_roots, page_counts


@collab_router.get("/api/documents/{doc_id}/annotations")
def list_annotations(
    doc_id: str,
    scope: str = Query(default="all", max_length=16),       # all / mine / public / group
    room_id: str = Query(default="", max_length=24),
    page: int = Query(default=0, ge=0),
    color: str = Query(default="", max_length=16),
    tag: str = Query(default="", max_length=24),
    status: str = Query(default="all", max_length=16),      # all / open / resolved
    q: str = Query(default="", max_length=120),
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    all_roots, page_counts = _load_visible_tree(db, doc_id, user)
    total_all = len(all_roots)
    filtered = all_roots

    if scope == "mine" and user:
        filtered = [x for x in filtered if x["user_id"] == user.id]
    elif scope == "public":
        filtered = [x for x in filtered if x["visibility"] == "public"]
    elif scope == "group":
        filtered = [x for x in filtered if x["visibility"] == "group"]
    elif scope == "private" and user:
        filtered = [x for x in filtered if x["visibility"] == "private" and x["user_id"] == user.id]

    if room_id:
        filtered = [x for x in filtered if x["room_id"] == room_id]
    if page > 0:
        filtered = [x for x in filtered if int(x["page"]) == page]
    if color in _ALLOWED_COLORS:
        filtered = [x for x in filtered if x["color"] == color]
    if tag in _ALLOWED_TAGS:
        filtered = [x for x in filtered if x["tag"] == tag]
    if status in _ALLOWED_STATUS:
        filtered = [x for x in filtered if x["status"] == status]

    kw = q.strip().lower()
    if kw:
        def _hit(it: dict[str, Any]) -> bool:
            if kw in (it.get("quote") or "").lower() or kw in (it.get("note") or "").lower() or kw in (it.get("author") or "").lower():
                return True
            return any(kw in (rp.get("note") or "").lower() or kw in (rp.get("author") or "").lower() for rp in it.get("replies") or [])
        filtered = [x for x in filtered if _hit(x)]

    return {
        "doc_id": doc_id,
        "count": len(filtered),
        "total_all": total_all,
        "page_counts": page_counts,
        "items": filtered,
    }


@collab_router.post("/api/documents/{doc_id}/annotations")
def create_annotation(
    doc_id: str,
    body: AnnotationIn,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文献不存在")

    color = body.color if body.color in _ALLOWED_COLORS else "yellow"
    tag = body.tag if body.tag in _ALLOWED_TAGS else "note"
    parent_id = (body.parent_id or "").strip()[:24]
    visibility = body.visibility if body.visibility in _ALLOWED_VISIBILITY else "public"
    room_id = (body.room_id or "").strip()[:24]
    page = max(1, int(body.page or 1))
    rects = _sanitize_rects(body.rects) if not parent_id else []

    room_roles = _user_room_roles(db, user)
    if parent_id:
        parent = db.get(DocAnnotation, parent_id)
        if not parent or parent.doc_id != doc_id:
            raise HTTPException(404, "父批注不存在")
        if not _can_view_ann(parent, user, room_roles):
            raise HTTPException(403, "无权回复该分组或私密批注")
        visibility = parent.visibility if parent.visibility in _ALLOWED_VISIBILITY else "public"
        room_id = parent.room_id or ""
        page = parent.page or page
    else:
        if visibility == "private":
            if not user:
                raise HTTPException(401, "创建仅自己可见批注需要先登录")
            room_id = ""
        elif visibility == "group":
            if not user:
                raise HTTPException(401, "创建研究分组批注需要先登录")
            if not room_id or room_id not in room_roles:
                raise HTTPException(403, "您不是该研究分组成员，无法在此分组发布批注")
        else:
            room_id = ""

    author_name = (
        (user.nickname or user.username)[:64]
        if user
        else ((body.author or "").strip()[:64] or "研究员")
    )

    ann = DocAnnotation(
        doc_id=doc_id,
        user_id=user.id if user else "",
        page=page,
        quote="" if parent_id else (body.quote or "").strip()[:2000],
        note=body.note.strip()[:2000],
        author=author_name,
        color=color,
        tag=tag,
        status="open",
        visibility=visibility,
        room_id=room_id,
        rects_json=json.dumps(rects, separators=(",", ":")),
        parent_id=parent_id,
    )
    db.add(ann)
    db.commit()
    db.refresh(ann)

    shared_msg_id = ""
    if body.share_to_room and not parent_id and visibility == "group" and room_id and user:
        room = db.get(ChatRoom, room_id)
        if room:
            payload = {
                "ann_id": ann.id,
                "doc_id": doc_id,
                "doc_title": (doc.title or doc.filename or "")[:160],
                "page": ann.page,
                "quote": ann.quote[:500],
                "note": ann.note[:1000],
                "color": ann.color,
                "tag": ann.tag,
                "rects": rects[:8],
            }
            cm = ChatMessage(
                room_id=room.id,
                sender_id=user.id,
                msg_type="annotation_card",
                content=f"在《{(doc.title or doc.filename or '论文')[:40]}》第 {ann.page} 页发布了分组批注",
                payload_json=json.dumps(payload, ensure_ascii=False),
            )
            db.add(cm)
            room.updated_at = datetime.now()
            my_mem = db.scalar(
                select(ChatMember).where(ChatMember.room_id == room.id, ChatMember.user_id == user.id)
            )
            if my_mem:
                my_mem.last_read_at = datetime.now()
            db.commit()
            db.refresh(cm)
            shared_msg_id = cm.id
            members = list(db.scalars(select(ChatMember.user_id).where(ChatMember.room_id == room.id)).all())
            _schedule_broadcast(
                members,
                {"event": "new_message", "room_id": room.id, "message": _serialize_message(db, cm, sender=user)},
            )

    _broadcast_ann_event(
        db,
        action="created",
        doc_id=doc_id,
        ann_id=ann.id,
        visibility=visibility,
        room_id=room_id,
        actor_user_id=user.id if user else "",
    )

    rooms_map = {room_id: db.get(ChatRoom, room_id)} if room_id else {}
    rooms_map = {k: v for k, v in rooms_map.items() if v is not None}
    users_map = {user.id: user} if user else {}
    out = _ser_ann(ann, user=user, room_roles=room_roles, users_map=users_map, rooms_map=rooms_map)
    out["replies"] = []
    if shared_msg_id:
        out["shared_message_id"] = shared_msg_id
    return out


@collab_router.patch("/api/annotations/{ann_id}")
def update_annotation(
    ann_id: str,
    body: AnnotationPatchIn,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    ann = db.get(DocAnnotation, ann_id)
    if not ann:
        raise HTTPException(404, "批注不存在")

    room_roles = _user_room_roles(db, user)
    if not _can_view_ann(ann, user, room_roles):
        raise HTTPException(403, "无权操作该批注")

    is_content_edit = any(
        v is not None for v in (body.note, body.color, body.tag, body.visibility, body.room_id)
    )
    is_author = (not ann.user_id) or (user is not None and ann.user_id == user.id)

    if is_content_edit and not is_author:
        raise HTTPException(403, "只有批注作者可以编辑内容或可见范围")

    old_vis = ann.visibility or "public"
    old_room = ann.room_id or ""

    if body.note is not None:
        cleaned = body.note.strip()
        if not cleaned:
            raise HTTPException(400, "批注内容不能为空")
        ann.note = cleaned[:2000]
    if body.color is not None and body.color in _ALLOWED_COLORS:
        ann.color = body.color
    if body.tag is not None and body.tag in _ALLOWED_TAGS:
        ann.tag = body.tag
    if body.status is not None and body.status in _ALLOWED_STATUS:
        if not is_author and not user:
            raise HTTPException(401, "请先登录后再变更批注状态")
        ann.status = body.status

    if body.visibility is not None and body.visibility in _ALLOWED_VISIBILITY and not ann.parent_id:
        new_vis = body.visibility
        new_room = (body.room_id if body.room_id is not None else ann.room_id or "").strip()[:24]
        if new_vis == "private":
            if not user:
                raise HTTPException(401, "设置仅自己可见需要先登录")
            ann.visibility = "private"
            ann.room_id = ""
        elif new_vis == "group":
            if not user or not new_room or new_room not in room_roles:
                raise HTTPException(403, "请选择您已加入的研究分组")
            ann.visibility = "group"
            ann.room_id = new_room
        else:
            ann.visibility = "public"
            ann.room_id = ""
        # 同步子回复的可见范围
        children = db.scalars(select(DocAnnotation).where(DocAnnotation.parent_id == ann.id)).all()
        for ch in children:
            ch.visibility = ann.visibility
            ch.room_id = ann.room_id

    ann.updated_at = datetime.now()
    db.commit()
    db.refresh(ann)

    _broadcast_ann_event(
        db,
        action="updated",
        doc_id=ann.doc_id,
        ann_id=ann.id,
        visibility=ann.visibility or "public",
        room_id=ann.room_id or "",
        actor_user_id=user.id if user else "",
    )
    if old_vis == "group" and old_room and old_room != (ann.room_id or ""):
        _broadcast_ann_event(
            db,
            action="updated",
            doc_id=ann.doc_id,
            ann_id=ann.id,
            visibility="group",
            room_id=old_room,
            actor_user_id=user.id if user else "",
        )

    users_map = {ann.user_id: db.get(User, ann.user_id)} if ann.user_id else {}
    users_map = {k: v for k, v in users_map.items() if v is not None}
    rooms_map = {ann.room_id: db.get(ChatRoom, ann.room_id)} if ann.room_id else {}
    rooms_map = {k: v for k, v in rooms_map.items() if v is not None}
    return _ser_ann(ann, user=user, room_roles=room_roles, users_map=users_map, rooms_map=rooms_map)


@collab_router.delete("/api/annotations/{ann_id}")
def delete_annotation(
    ann_id: str,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    ann = db.get(DocAnnotation, ann_id)
    if not ann:
        raise HTTPException(404, "批注不存在")

    room_roles = _user_room_roles(db, user)
    if ann.user_id:
        if not user:
            raise HTTPException(401, "请先登录后再删除批注")
        is_author = ann.user_id == user.id
        is_group_owner = (
            ann.visibility == "group"
            and bool(ann.room_id)
            and room_roles.get(ann.room_id) == "owner"
        )
        if not (is_author or is_group_owner):
            raise HTTPException(403, "仅批注作者或分组群主可删除")

    doc_id = ann.doc_id
    vis = ann.visibility or "public"
    room_id = ann.room_id or ""

    # 级联删除该批注下的回复
    children = db.execute(
        select(DocAnnotation).where(DocAnnotation.parent_id == ann_id)
    ).scalars().all()
    for c in children:
        db.delete(c)
    db.delete(ann)
    db.commit()

    _broadcast_ann_event(
        db,
        action="deleted",
        doc_id=doc_id,
        ann_id=ann_id,
        visibility=vis,
        room_id=room_id,
        actor_user_id=user.id if user else "",
    )
    return {"ok": True, "id": ann_id}


@collab_router.get("/api/documents/{doc_id}/annotations/export")
def export_annotations_markdown(
    doc_id: str,
    scope: str = Query(default="all", max_length=16),
    room_id: str = Query(default="", max_length=24),
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文献不存在")

    roots, _ = _load_visible_tree(db, doc_id, user)
    if scope == "mine" and user:
        roots = [x for x in roots if x["user_id"] == user.id]
    elif scope == "public":
        roots = [x for x in roots if x["visibility"] == "public"]
    elif scope == "group":
        roots = [x for x in roots if x["visibility"] == "group"]
    if room_id:
        roots = [x for x in roots if x["room_id"] == room_id]

    title = doc.title or doc.filename or doc_id
    lines: list[str] = [
        f"# 课题组阅读批注纪要 · {title}",
        "",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- 共计批注：{len(roots)} 条",
        "",
    ]
    by_page: dict[int, list[dict[str, Any]]] = {}
    for item in reversed(roots):  # 导出按页码与时间顺序
        by_page.setdefault(int(item["page"]), []).append(item)

    for pg in sorted(by_page.keys()):
        lines.append(f"## 第 {pg} 页")
        lines.append("")
        for it in by_page[pg]:
            st_badge = "✓ 已解决" if it["status"] == "resolved" else "○ 待讨论"
            tag_lbl = _TAG_LABELS.get(it["tag"], "笔记")
            vis_lbl = (
                f"分组·{it['room_name']}"
                if it["visibility"] == "group"
                else ("仅自己" if it["visibility"] == "private" else "公开")
            )
            lines.append(
                f"### [{tag_lbl}] {it['author']} · {it['created_at']} · `{vis_lbl}` · {st_badge}"
            )
            if it["quote"]:
                lines.append(f"> {it['quote']}")
                lines.append("")
            lines.append(it["note"])
            lines.append("")
            for rep in it.get("replies") or []:
                lines.append(f"- **{rep['author']}**（{rep['created_at']}）：{rep['note']}")
            if it.get("replies"):
                lines.append("")

    md = "\n".join(lines).strip() + "\n"
    safe_name = "".join(ch if ch.isalnum() or ch in "-_ ." else "_" for ch in title)[:48].strip() or doc_id
    return {"ok": True, "doc_id": doc_id, "count": len(roots), "filename": f"{safe_name}_批注纪要.md", "markdown": md}


@collab_router.post("/api/share")
def create_share(body: ShareIn, db: Session = Depends(get_db)):
    # 裁剪证据避免过大快照
    ev_slim = [
        {
            "ref_num": e.get("ref_num"),
            "doc_name": str(e.get("doc_name") or "")[:120],
            "page": e.get("page"),
            "text": str((e.get("focus") or [e.get("text") or ""])[0])[:320],
        }
        for e in (body.evidence or [])[:12]
        if isinstance(e, dict)
    ]
    payload = {
        "question": body.question.strip(),
        "answer": body.answer.strip(),
        "author": (body.author or "").strip()[:64] or "研究员",
        "meta": body.meta.strip(),
        "doc_title": body.doc_title.strip(),
        "verify": body.verify or {},
        "evidence": ev_slim,
    }
    snap = SharedSnapshot(
        title=payload["question"][:255],
        author=payload["author"],
        payload_json=json.dumps(payload, ensure_ascii=False),
    )
    db.add(snap)
    db.commit()
    db.refresh(snap)
    return {
        "id": snap.id,
        "url": f"/share/{snap.id}",
        "created_at": snap.created_at.strftime("%Y-%m-%d %H:%M") if snap.created_at else "",
    }


@collab_router.get("/api/share/{share_id}")
def get_share_json(share_id: str, db: Session = Depends(get_db)):
    snap = db.get(SharedSnapshot, share_id)
    if not snap:
        raise HTTPException(404, "分享链接不存在或已失效")
    try:
        payload = json.loads(snap.payload_json or "{}")
    except json.JSONDecodeError:
        payload = {}
    return {
        "id": snap.id,
        "created_at": snap.created_at.strftime("%Y-%m-%d %H:%M") if snap.created_at else "",
        **payload,
    }


@collab_router.get("/share/{share_id}", response_class=HTMLResponse)
def view_share_page(share_id: str, db: Session = Depends(get_db)):
    snap = db.get(SharedSnapshot, share_id)
    if not snap:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;padding:48px;text-align:center;color:#475569'>"
            "<h2>分享链接不存在</h2><p><a href='/'>返回 SciAgent 工作台</a></p></body></html>",
            status_code=404,
        )
    data = json.loads(snap.payload_json or "{}")
    q = html.escape(data.get("question") or snap.title or "")
    ans = html.escape(data.get("answer") or "").replace("\n", "<br/>")
    author = html.escape(data.get("author") or "研究员")
    meta = html.escape(data.get("meta") or "")
    doc_title = html.escape(data.get("doc_title") or "")
    created = snap.created_at.strftime("%Y-%m-%d %H:%M") if snap.created_at else ""
    v = data.get("verify") or {}
    v_total = int(v.get("total") or 0)
    v_valid = int(v.get("valid") or 0)
    bad_n = v.get("bad_numbers") or []
    badge_txt = (
        f"引用核验 {v_valid}/{v_total} · 数值绑核 ✓"
        if v_total and not bad_n
        else (f"引用核验 {v_valid}/{v_total} · {len(bad_n)} 处待复核" if v_total else "只读验证快照")
    )
    badge_cls = "ok" if (not bad_n) else "warn"

    ev_html_parts = []
    for idx, e in enumerate(data.get("evidence") or [], 1):
        ref = e.get("ref_num") or idx
        pg = html.escape(str(e.get("page") or "-"))
        dn = html.escape(str(e.get("doc_name") or ""))
        tx = html.escape(str(e.get("text") or ""))
        ev_html_parts.append(
            f"<div class='ev'><div class='ev-h'><span class='ev-i'>[{ref}]</span>"
            f"<span class='ev-p'>p{pg}</span><span class='ev-d'>{dn}</span></div>"
            f"<div class='ev-t'>{tx}</div></div>"
        )
    ev_block = (
        "<section class='card'><div class='sec-t'>原文证据片段</div>" + "".join(ev_html_parts) + "</section>"
        if ev_html_parts else ""
    )

    page_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>SciAgent 可验证科研问答分享 · {q[:36]}</title>
  <style>
    body{{margin:0;background:#f5f6f8;color:#1e293b;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.65}}
    .top{{background:#fff;border-bottom:1px solid #e6e8ee;padding:12px 20px;display:flex;align-items:center;justify-content:space-between}}
    .brand{{display:flex;align-items:center;gap:8px;font-weight:600;color:#0f172a;text-decoration:none}}
    .logo{{width:26px;height:26px;border-radius:7px;background:#2f5bd7;color:#fff;display:inline-flex;align-items:center;justify-content:center;font-size:12px}}
    .go{{color:#2f5bd7;font-size:13px;text-decoration:none;font-weight:500}}
    .wrap{{max-width:820px;margin:24px auto;padding:0 16px 48px}}
    .card{{background:#fff;border:1px solid #e6e8ee;border-radius:12px;padding:20px 24px;margin-bottom:16px;box-shadow:0 2px 10px rgba(15,23,42,.03)}}
    .meta{{font-size:12px;color:#64748b;display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px}}
    .badge{{padding:2px 9px;border-radius:999px;font-size:12px;font-weight:500}}
    .badge.ok{{background:#ecfdf5;color:#047857;border:1px solid #a7f3d0}}
    .badge.warn{{background:#fffbeb;color:#b45309;border:1px solid #fde68a}}
    h1{{font-size:18px;margin:0 0 12px;color:#0f172a}}
    .ans{{font-size:14.5px;color:#1e293b;white-space:normal;word-break:break-word}}
    .sec-t{{font-size:13px;font-weight:600;color:#475569;margin-bottom:12px}}
    .ev{{padding:10px 12px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;margin-bottom:8px}}
    .ev-h{{display:flex;align-items:center;gap:6px;font-size:12px;margin-bottom:4px}}
    .ev-i{{color:#2f5bd7;font-weight:600}}
    .ev-p{{background:#e0e7ff;color:#3730a3;padding:0 6px;border-radius:4px;font-weight:500}}
    .ev-d{{color:#475569}}
    .ev-t{{font-size:12.5px;color:#334155}}
  </style>
</head>
<body>
  <header class="top">
    <a class="brand" href="/"><span class="logo">Sci</span><span>SciAgent · 可验证科研问答分享</span></a>
    <a class="go" href="/">进入工作台 →</a>
  </header>
  <main class="wrap">
    <article class="card">
      <div class="meta">
        <span>分享者：<b>{author}</b></span>
        <span>时间：{created}</span>
        {f'<span>文献：{doc_title}</span>' if doc_title else ''}
        {f'<span>{meta}</span>' if meta else ''}
        <span class="badge {badge_cls}">{badge_txt}</span>
      </div>
      <h1>{q}</h1>
      <div class="ans">{ans}</div>
    </article>
    {ev_block}
  </main>
</body>
</html>"""
    return HTMLResponse(page_html)
