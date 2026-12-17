"""写作助手 v3 路由：版本历史快照持久化（支持无损回退）+ 数据图表自然语言迭代修改。"""
from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.api.auth import get_current_user_optional
from app.core.llm import gateway
from app.db.models import User, WriteVersion
from app.db.session import get_db
from app.tools.chart import convert as convert_chart

write_v3_router = APIRouter(prefix="/api/write", tags=["write_v3"])

_VALID_TOOLS = {"outline", "topology", "chart"}


class SaveVersionIn(BaseModel):
    tool_type: str = Field(..., description="outline / topology / chart")
    session_key: str = Field(default="default", max_length=64)
    instruction: str = Field(default="初稿生成", max_length=300)
    title: str = Field(default="", max_length=255)
    payload: dict[str, Any] = Field(default_factory=dict)


@write_v3_router.get("/versions")
def list_write_versions(
    tool_type: str = Query(..., description="outline / topology / chart"),
    session_key: str = Query(default="default", max_length=64),
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if tool_type not in _VALID_TOOLS:
        raise HTTPException(400, "无效的 tool_type")
    uid = user.id if user else "default"
    rows = list(
        db.scalars(
            select(WriteVersion)
            .where(
                WriteVersion.user_id == uid,
                WriteVersion.tool_type == tool_type,
                WriteVersion.session_key == (session_key or "default"),
            )
            .order_by(WriteVersion.version_num.asc())
            .limit(50)
        ).all()
    )
    return {"ok": True, "versions": [r.to_dict(include_payload=True) for r in rows]}


@write_v3_router.post("/versions")
def save_write_version(
    body: SaveVersionIn,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    if body.tool_type not in _VALID_TOOLS:
        raise HTTPException(400, "无效的 tool_type")
    uid = user.id if user else "default"
    skey = (body.session_key or "default")[:64]
    max_ver = (
        db.scalar(
            select(func.max(WriteVersion.version_num)).where(
                WriteVersion.user_id == uid,
                WriteVersion.tool_type == body.tool_type,
                WriteVersion.session_key == skey,
            )
        )
        or 0
    )
    row = WriteVersion(
        user_id=uid,
        tool_type=body.tool_type,
        session_key=skey,
        version_num=int(max_ver) + 1,
        instruction=(body.instruction or "初稿生成").strip()[:300],
        title=(body.title or "").strip()[:255],
        payload_json=json.dumps(body.payload or {}, ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "version": row.to_dict(include_payload=True)}


@write_v3_router.delete("/versions/{version_id}")
def delete_write_version(
    version_id: str,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    row = db.get(WriteVersion, version_id)
    if not row:
        raise HTTPException(404, "版本记录不存在")
    uid = user.id if user else "default"
    if row.user_id != uid:
        raise HTTPException(403, "无权删除他人版本记录")
    db.delete(row)
    db.commit()
    return {"ok": True}


class ChartRefineIn(BaseModel):
    csv: str = Field(..., min_length=3, max_length=20000)
    kind: str = Field(default="bar")
    format: str = Field(default="mermaid")
    title: str = Field(default="实验结果", max_length=200)
    instruction: str = Field(..., min_length=2, max_length=500)


def _sort_csv_by_metric(raw_csv: str, desc_order: bool = True) -> str:
    """按第一个数值列排序 CSV，保证离线/确定性场景也能精准响应“降序/升序”。"""
    rows = list(csv.reader(io.StringIO(raw_csv.strip())))
    if len(rows) < 3:
        return raw_csv
    header, body = rows[0], rows[1:]
    num_col = -1
    for ci in range(1, len(header)):
        try:
            float(str(body[0][ci]).replace("%", "").strip())
            num_col = ci
            break
        except Exception:
            continue
    if num_col < 0:
        return raw_csv

    def _key(r: list[str]) -> float:
        try:
            return float(str(r[num_col]).replace("%", "").strip())
        except Exception:
            return -1e18 if desc_order else 1e18

    body_sorted = sorted(body, key=_key, reverse=desc_order)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(body_sorted)
    return buf.getvalue().strip()


@write_v3_router.post("/chart/refine")
def refine_chart(body: ChartRefineIn):
    """自然语言迭代修改数据图表：支持切换图型、排序、配色/标签偏好与标题润色。"""
    inst = body.instruction.strip()
    kind = body.kind
    fmt = body.format
    title = body.title.strip() or "实验结果"
    csv_text = body.csv.strip()
    visual_hints: dict[str, Any] = {}

    # 1. 规则快速解析明确指令（零延迟 + 100% 确定性）
    low = inst.lower()
    if any(k in inst for k in ("雷达", "radar")):
        kind = "radar"
        fmt = "matplotlib"
    elif any(k in inst for k in ("折线", "趋势", "line")):
        kind = "line"
    elif any(k in inst for k in ("三线表", "表格", "table", "latex")):
        kind = "table"
        fmt = "latex"
    elif any(k in inst for k in ("柱状", "条形", "bar")):
        kind = "bar"

    if any(k in inst for k in ("降序", "从大到小", "从高到低")):
        csv_text = _sort_csv_by_metric(csv_text, desc_order=True)
    elif any(k in inst for k in ("升序", "从小到大", "从低到高")):
        csv_text = _sort_csv_by_metric(csv_text, desc_order=False)

    if "nature" in low:
        visual_hints["palette"] = "nature"
    elif "ieee" in low:
        visual_hints["palette"] = "ieee"
    elif "science" in low:
        visual_hints["palette"] = "science"
    elif "莫兰迪" in inst or "morandi" in low:
        visual_hints["palette"] = "morandi"

    if any(k in inst for k in ("数值标签", "显示数字", "标出数值")):
        visual_hints["showLabels"] = True
    elif any(k in inst for k in ("隐藏数值", "去掉数字", "不要标签")):
        visual_hints["showLabels"] = False

    if any(k in inst for k in ("平滑", "smooth")):
        visual_hints["smooth"] = True
    if any(k in inst for k in ("堆叠", "stack")):
        visual_hints["stack"] = True

    # 2. 若指令涉及标题润色或需要语义理解，尝试轻量 LLM 微调标题（失败自动回退规则结果）
    m_title = re.search(r"标题(?:改|换|设)?(?:为|成)?[「“\"']?([^」”\"'\n，,。；;]{2,60})[」”\"']?", inst)
    if m_title:
        title = m_title.group(1).strip()
    elif any(k in inst for k in ("润色", "双语", "英文标题", "学术标题")) and gateway.route() != "mock":
        try:
            prompt = (
                f"当前科研图表标题：「{title}」。用户要求：「{inst}」。\n"
                "请只输出修改后的简洁学术图表标题（一行，不要引号和解释）。"
            )
            res = gateway.chat([{"role": "user", "content": prompt}], max_tokens=80, temperature=0.2)
            cand = (res.text or "").strip().splitlines()[0].strip(" 「」\"'")
            if 2 <= len(cand) <= 100:
                title = cand
        except Exception:
            pass

    # 确保 fmt 与 kind 匹配
    if kind == "table" and fmt not in ("latex", "markdown"):
        fmt = "latex"
    elif kind == "radar" and fmt not in ("tikz", "matplotlib"):
        fmt = "matplotlib"
    elif kind in ("bar", "line") and fmt not in ("mermaid", "tikz", "matplotlib"):
        fmt = "mermaid"

    try:
        out = {"ok": True, **convert_chart(csv_text, fmt, title, kind=kind, caption=True)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    out["refined_csv"] = csv_text
    out["visual_hints"] = visual_hints
    out["applied_instruction"] = inst
    return out
