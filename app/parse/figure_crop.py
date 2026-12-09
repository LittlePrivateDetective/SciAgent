"""从 PDF 页裁剪图/表区域，供对照视图内嵌预览。

为什么需要：对照视图按 chunks 表的纯文字段落渲染，论文里的图是矢量绘制、
表格是网格线 + 文本行，chunk.text 只有图注/网格文字，视觉内容一条都没进库。
阅读器能看图是因为它渲染整页 PNG，对照视图必须单独裁一块出来。

裁剪规则：
- figure：图注在图**下方**，裁图注上方的矢量图形本体；图注文字由段落渲染。
- table：表题在图**上方**，裁表题下方的网格 + 矢量线；表题文字由段落渲染。
- 底边/顶边会在同栏下一个块开始前收住，避免把相邻图表裁进来。
- 缓存按 (doc_id, chunk_id, dpi) 落 PNG，二次打开直接读盘。
"""
from __future__ import annotations

from pathlib import Path

import pymupdf

from app.core.logger import get_logger

log = get_logger(__name__)

_MAX_LOOKUP = 260.0
CROP_DPI = 150


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


def _clip_rect(page, caption_bbox: str, kind: str,
               drawings: list[dict], neighbor_top: float | None,
               neighbor_bottom: float | None) -> pymupdf.Rect:
    x0, y0, x1, y1 = (float(v) for v in (caption_bbox or "0,0,0,0").split(","))
    span = max(x1 - x0, 1.0)
    rects = [d["rect"] for d in drawings]

    if kind == "table":
        # chunker 已把表格网格行合并进 bbox（高度通常 >40pt）——直接裁 bbox 即可，
        # 再向下找矢量线会把同页下一个表/图卷进来（实测 Table 1 裁进了 Table 2 + Figure 4）。
        # 只有纯表题（bbox 很矮、网格没进来）才向下找矢量线补齐。
        bottom = y1
        if (y1 - y0) < 40:
            below = [r for r in rects
                     if _overlap(r.x0, r.x1, x0, x1) > span * 0.3
                     and r.y0 >= y1 - 3 and r.y0 < y1 + _MAX_LOOKUP
                     and (r.y1 - r.y0) > 1]
            bottom = max((r.y1 for r in below), default=y1 + 60)
        if neighbor_top is not None and neighbor_top > y1:
            bottom = min(bottom, neighbor_top - 2)
        return pymupdf.Rect(
            max(page.rect.x0, x0 - 6), max(page.rect.y0, y0 - 6),
            min(page.rect.x1, x1 + 6), max(y1 + 8, min(page.rect.y1, bottom)),
        )

    # figure：图注在下、图形在上；裁到图注文字开始前，避免重复渲染图注
    above = [r for r in rects
             if _overlap(r.x0, r.x1, x0, x1) > span * 0.35
             and r.y1 <= y0 + 3 and r.y1 > y0 - _MAX_LOOKUP
             and (r.y1 - r.y0) > 4]
    top = min((r.y0 for r in above), default=max(page.rect.y0, y0 - 140.0))
    if neighbor_bottom is not None and neighbor_bottom < y0:
        top = max(top, neighbor_bottom + 2)
    return pymupdf.Rect(
        max(page.rect.x0, x0 - 6), max(page.rect.y0, top - 6),
        min(page.rect.x1, x1 + 6), max(y0 - 2, min(page.rect.y1, y0 - 2)),
    )


def render_figure_png(pdf_path: str, page_no: int, caption_bbox: str, kind: str,
                      neighbor_top: float | None = None,
                      neighbor_bottom: float | None = None) -> bytes:
    """渲染一张图/表预览 PNG。"""
    doc = pymupdf.open(pdf_path)
    try:
        if not (1 <= page_no <= doc.page_count):
            raise ValueError(f"页码越界：{page_no}/{doc.page_count}")
        page = doc[page_no - 1]
        clip = _clip_rect(page, caption_bbox, kind, page.get_drawings(),
                          neighbor_top, neighbor_bottom)
        pix = page.get_pixmap(clip=clip, dpi=CROP_DPI, colorspace=pymupdf.csRGB, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def render_bbox_png(pdf_path: str, page_no: int, bbox: str,
                    pad: float = 8.0, dpi: int = 200) -> bytes:
    """按任意块 bbox 裁剪高清 PNG（供公式 VLM 转 LaTeX 等按需识别使用）。"""
    x0, y0, x1, y1 = (float(v) for v in (bbox or "0,0,0,0").split(","))
    doc = pymupdf.open(pdf_path)
    try:
        if not (1 <= page_no <= doc.page_count):
            raise ValueError(f"页码越界：{page_no}/{doc.page_count}")
        page = doc[page_no - 1]
        clip = pymupdf.Rect(
            max(page.rect.x0, x0 - pad),
            max(page.rect.y0, y0 - pad),
            min(page.rect.x1, x1 + pad),
            min(page.rect.y1, y1 + pad),
        )
        if clip.is_empty or clip.width < 2 or clip.height < 2:
            raise ValueError("公式区域 bbox 无效")
        pix = page.get_pixmap(clip=clip, dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def cache_path(root: Path, doc_id: str, chunk_id: str, dpi: int = CROP_DPI) -> Path | None:
    try:
        return root / "cache" / "figures" / f"{doc_id}_{chunk_id}_{dpi}.png"
    except Exception:  # noqa: BLE001 不可写目录退化成每次现裁
        return None


def formula_cache_path(root: Path, doc_id: str, chunk_id: str) -> Path | None:
    try:
        return root / "cache" / "formula_latex" / f"{doc_id}_{chunk_id}.tex"
    except Exception:  # noqa: BLE001
        return None
