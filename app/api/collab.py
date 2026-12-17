"""课题组多用户轻量协同路由：
1. 句级锚点共享批注（/api/documents/{doc_id}/annotations）
2. 可验证问答一键只读分享（/api/share 与 /share/{share_id}）
"""
from __future__ import annotations

import html
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import DocAnnotation, Document, SharedSnapshot
from app.db.session import get_db

collab_router = APIRouter()

_ALLOWED_COLORS = {"yellow", "blue", "green", "rose"}


class AnnotationIn(BaseModel):
    page: int = 1
    quote: str = Field(default="", max_length=2000)
    note: str = Field(..., min_length=1, max_length=2000)
    author: str = Field(default="研究员", max_length=64)
    color: str = Field(default="yellow", max_length=16)
    parent_id: str = Field(default="", max_length=24)


class ShareIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    answer: str = Field(..., min_length=1, max_length=20000)
    author: str = Field(default="研究员", max_length=64)
    meta: str = Field(default="", max_length=160)
    doc_title: str = Field(default="", max_length=255)
    verify: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)


def _ser_ann(a: DocAnnotation) -> dict[str, Any]:
    return {
        "id": a.id,
        "doc_id": a.doc_id,
        "page": a.page,
        "quote": a.quote,
        "note": a.note,
        "author": a.author or "研究员",
        "color": a.color if a.color in _ALLOWED_COLORS else "yellow",
        "parent_id": a.parent_id or "",
        "created_at": a.created_at.strftime("%Y-%m-%d %H:%M") if a.created_at else "",
    }


@collab_router.get("/api/documents/{doc_id}/annotations")
def list_annotations(doc_id: str, db: Session = Depends(get_db)):
    rows = db.execute(
        select(DocAnnotation)
        .where(DocAnnotation.doc_id == doc_id)
        .order_by(DocAnnotation.created_at.asc())
    ).scalars().all()
    roots: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    replies: list[dict[str, Any]] = []
    for r in rows:
        item = _ser_ann(r)
        item["replies"] = []
        by_id[r.id] = item
        if r.parent_id:
            replies.append(item)
        else:
            roots.append(item)
    for rep in replies:
        parent = by_id.get(rep["parent_id"])
        if parent is not None:
            parent["replies"].append(rep)
        else:
            roots.append(rep)
    roots.reverse()  # 最新批注在前
    return {"doc_id": doc_id, "count": len(roots), "items": roots}


@collab_router.post("/api/documents/{doc_id}/annotations")
def create_annotation(doc_id: str, body: AnnotationIn, db: Session = Depends(get_db)):
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文献不存在")
    color = body.color if body.color in _ALLOWED_COLORS else "yellow"
    ann = DocAnnotation(
        doc_id=doc_id,
        page=max(1, int(body.page or 1)),
        quote=(body.quote or "").strip()[:2000],
        note=body.note.strip()[:2000],
        author=(body.author or "").strip()[:64] or "研究员",
        color=color,
        parent_id=(body.parent_id or "").strip()[:24],
    )
    db.add(ann)
    db.commit()
    db.refresh(ann)
    out = _ser_ann(ann)
    out["replies"] = []
    return out


@collab_router.delete("/api/annotations/{ann_id}")
def delete_annotation(ann_id: str, db: Session = Depends(get_db)):
    ann = db.get(DocAnnotation, ann_id)
    if not ann:
        raise HTTPException(404, "批注不存在")
    # 级联删除该批注下的回复
    children = db.execute(
        select(DocAnnotation).where(DocAnnotation.parent_id == ann_id)
    ).scalars().all()
    for c in children:
        db.delete(c)
    db.delete(ann)
    db.commit()
    return {"ok": True, "id": ann_id}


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
