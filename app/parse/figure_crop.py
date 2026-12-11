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
import re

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
                    pad: float = 8.0, dpi: int = 200,
                    pad_y: float | None = None,
                    expand_col_x: bool = False) -> bytes:
    """按任意块 bbox 裁剪高清 PNG（供公式预览与 VLM 转 LaTeX 使用）。

    两个关键几何保护：
    1. `expand_col_x=True` 时只横向扩到**同一栏、同一垂直行带 `[y0-2, y1+2]` 内非长正文**的公式片段与右对齐公式编号（如 `)V`、`(3)`），
       既保证右侧变量/编号永不截断，又避免整栏留白导致公式视觉偏右或吞入同行正文。
    2. 上下边缘自动按同栏相邻正文行的底边/顶边夹紧（neighbor clamping），杜绝上行下伸字母或下行上伸字母漏进公式截图。
    """
    x0, y0, x1, y1 = (float(v) for v in (bbox or "0,0,0,0").split(","))
    py = pad if pad_y is None else pad_y
    doc = pymupdf.open(pdf_path)
    try:
        if not (1 <= page_no <= doc.page_count):
            raise ValueError(f"页码越界：{page_no}/{doc.page_count}")
        page = doc[page_no - 1]
        pw = float(page.rect.width or 612.0)
        mid = pw * 0.5

        raw_lines: list[tuple[float, float, float, float, str]] = []
        for blk in page.get_text("dict").get("blocks", []):
            if blk.get("type") != 0:
                continue
            for ln in blk.get("lines", []):
                spans = ln.get("spans", [])
                if not spans:
                    continue
                txt = "".join(s.get("text", "") for s in spans).strip()
                if not txt:
                    continue
                lx0, ly0, lx1, ly1 = (float(v) for v in ln["bbox"])
                raw_lines.append((lx0, ly0, lx1, ly1, txt))

        # 判断页面分栏归属，限定水平搜索与上下邻居避让的栏边界
        col_min_w = pw * 0.16
        left_p = sum(1 for lx0, _, lx1, _, t in raw_lines if lx1 <= mid + 18 and (lx1 - lx0) >= col_min_w and len(t) >= 14)
        right_p = sum(1 for lx0, _, lx1, _, t in raw_lines if lx0 >= mid - 18 and (lx1 - lx0) >= col_min_w and len(t) >= 14)
        span_p = sum(1 for lx0, _, lx1, _, t in raw_lines if lx0 < mid - pw * 0.10 and lx1 > mid + pw * 0.10 and len(t) >= 28)
        two_col = (left_p >= 3 and right_p >= 3) and not (span_p >= 3 and span_p > (left_p + right_p))

        if two_col and not (x0 < mid - 20 and x1 > mid + 20):
            in_left = (x0 + x1) * 0.5 < mid
            col_lo = page.rect.x0 if in_left else mid - 10.0
            col_hi = mid + 10.0 if in_left else page.rect.x1
        else:
            col_lo = max(page.rect.x0, pw * 0.07)
            col_hi = min(page.rect.x1, pw * 0.95)

        col_lines = [
            item for item in raw_lines
            if item[2] > col_lo + 2.0 and item[0] < col_hi - 2.0
        ]

        ex0, ex1 = x0, x1
        ey0, ey1 = y0, y1
        if expand_col_x:
            for lx0, ly0, lx1, ly1, txt in col_lines:
                ov = min(ey1, ly1) - max(ey0, ly0)
                lh = max(ly1 - ly0, 1.0)
                if ov <= 0.25 * min(max(ey1 - ey0, 1.0), lh) and not (ly0 >= ey0 - 2.0 and ly1 <= ey1 + 2.0):
                    continue
                # 排除与公式无关的长句英文正文
                low_words = [w for w in re.findall(r"\b[a-z]{4,}\b(?!\s*\()", txt) if w not in {"where", "with", "softmax", "merging"}]
                if len(low_words) >= 4 and (lx0 < x0 - 20.0 or lx1 > x1 + 40.0):
                    continue
                ex0 = min(ex0, lx0)
                ex1 = max(ex1, lx1)
                ey0 = min(ey0, ly0)
                ey1 = max(ey1, ly1)

        cx0 = max(page.rect.x0, col_lo, ex0 - pad)
        cx1 = min(page.rect.x1, col_hi, ex1 + pad)
        cy0 = max(page.rect.y0, ey0 - py)
        cy1 = min(page.rect.y1, ey1 + py)

        # 上下相邻行夹紧：不把上一行正文的下伸笔锋或下一行正文的上伸笔锋裁进公式图
        above_bottoms = [
            ly1 for lx0, ly0, lx1, ly1, _ in col_lines
            if ly1 <= ey0 + 1.2 and ly0 < ey0 - 3.0 and min(cx1, lx1) - max(cx0, lx0) > 6.0
        ]
        if above_bottoms:
            cy0 = max(cy0, min(ey0 - 0.5, max(above_bottoms) + 1.0))

        below_tops = [
            ly0 for lx0, ly0, lx1, ly1, _ in col_lines
            if ly0 >= ey1 - 1.2 and ly1 > ey1 + 3.0 and min(cx1, lx1) - max(cx0, lx0) > 6.0
        ]
        if below_tops:
            cy1 = min(cy1, max(ey1 + 0.5, min(below_tops) - 1.0))

        clip = pymupdf.Rect(cx0, cy0, cx1, cy1)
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
