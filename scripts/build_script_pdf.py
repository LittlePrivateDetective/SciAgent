"""把 docs/录屏脚本-终版.md 渲染成录制时能摊在手边的 PDF。

与技术文档那份的区别：这是**操作手册**，不是论文。
- 口播稿用左侧色条 + 浅底标出来，录制时一眼能找到"现在该念哪一段"
- 表格按内容自适应，时间轴表不跨页断
- 不强制每章另起一页（脚本要连续翻着看，插页反而碍事）

用法：
    ./.venv/Scripts/python.exe scripts/build_script_pdf.py
产物：
    docs/录屏脚本-终版.html
    docs/录屏脚本-终版.pdf
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_doc import EDGE_CANDIDATES, ROOT, smart_quotes  # noqa: E402

import markdown  # noqa: E402
import re  # noqa: E402

DOCS = ROOT / "docs"
STEM = "录屏脚本-终版"
SRC_MD = DOCS / f"{STEM}.md"
OUT_HTML = DOCS / f"{STEM}.html"
OUT_PDF = DOCS / f"{STEM}.pdf"

CSS = r"""
@page { size: A4; margin: 16mm 15mm 15mm 15mm; }

* { box-sizing: border-box; }
html { -webkit-print-color-adjust: exact; print-color-adjust: exact; }

body {
  margin: 0;
  font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
  font-size: 10pt;
  line-height: 1.62;
  color: #1f2937;
}

h1 {
  font-size: 18pt;
  color: #1e3a8a;
  margin: 0 0 5mm 0;
  padding-bottom: 2.4mm;
  border-bottom: 1.8pt solid #1e3a8a;
  page-break-after: avoid;
}

h2 {
  font-size: 13pt;
  color: #ffffff;
  background: #1e3a8a;
  padding: 2mm 3mm;
  margin: 7mm 0 3.4mm 0;
  page-break-after: avoid;
  border-radius: 1.5pt;
}

/* 小节标题（时间段）与它下面那句「操作/口播」必须同页，否则录制时会翻页找 */
h3 {
  font-size: 11.4pt;
  color: #b91c1c;
  margin: 5mm 0 2.2mm 0;
  padding-left: 2.6mm;
  border-left: 3.4pt solid #b91c1c;
  page-break-after: avoid;
  break-after: avoid;
}
h3 + p, h4 + p { page-break-before: avoid; break-before: avoid; }

h4 {
  font-size: 10.6pt;
  color: #1e293b;
  margin: 4mm 0 1.8mm 0;
  page-break-after: avoid;
  break-after: avoid;
}

p { margin: 0 0 2.2mm 0; orphans: 2; widows: 2; }
strong { color: #b91c1c; }
em { font-style: normal; color: #1e3a8a; }

/* ---------- 口播稿：录制时最常看的部分 ---------- */
blockquote {
  margin: 2mm 0 4.4mm 0;
  padding: 2mm 3.6mm 0.6mm 3.6mm;
  background: #f7f9fc;
  border-left: 3.4pt solid #6366f1;
  border-radius: 0 2pt 2pt 0;
  color: #111827;
  font-size: 9.8pt;
  line-height: 1.75;
}
blockquote p { margin-bottom: 1.3mm; }
blockquote strong { color: #4338ca; }

/* ---------- 表格 ---------- */
table {
  width: 100%;
  border-collapse: collapse;
  margin: 2.4mm 0 3.6mm 0;
  font-size: 8.6pt;
  line-height: 1.5;
  page-break-inside: avoid;
}
thead { display: table-header-group; }
tr { page-break-inside: avoid; }
th {
  background: #eef2ff;
  color: #1e3a8a;
  font-weight: 600;
  text-align: left;
  padding: 1.6mm 2mm;
  border: 0.5pt solid #c7d2fe;
}
td {
  padding: 1.4mm 2mm;
  border: 0.5pt solid #d1d5db;
  vertical-align: top;
}
tbody tr:nth-child(even) { background: #fbfcff; }

/* ---------- 代码块（curl 命令） ---------- */
pre {
  background: #0f172a;
  color: #e2e8f0;
  border-radius: 2.5pt;
  padding: 2.6mm 3mm;
  font-family: Consolas, "Courier New", monospace;
  font-size: 8.4pt;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: break-word;
  page-break-inside: avoid;
  margin: 2.2mm 0 3.4mm 0;
}
code {
  font-family: Consolas, "Courier New", monospace;
  font-size: 8.8pt;
  background: #eef2f7;
  padding: 0.2mm 1.2mm;
  border-radius: 1.5pt;
  color: #b91c1c;
}
pre code { background: none; padding: 0; color: inherit; }

/* ---------- 列表 ---------- */
ul, ol { margin: 0 0 2.4mm 0; padding-left: 6.5mm; }
li { margin: 0.8mm 0; }

/* ---------- 分隔线：分段落，但不断页 ---------- */
hr { border: none; border-top: 0.6pt dashed #cbd5e1; margin: 3.4mm 0; }

/* 第一条引用（文档头的说明）弱化处理 */
body > blockquote:first-of-type {
  background: #fffbeb;
  border-left-color: #d97706;
  font-size: 9.2pt;
  color: #57534e;
}
body > blockquote:first-of-type strong { color: #b45309; }

/* 不可分块：「口播：」+ 紧跟的稿子 */
.keep { page-break-inside: avoid; break-inside: avoid; break-before: avoid; }
.keep > blockquote { page-break-before: avoid; break-before: avoid; }

/* 小节首行（时间窗/开场标题 + 后面一两行）单独成块，避免只把标题推上一页、正文留空 */
.head { page-break-inside: avoid; break-inside: avoid; page-break-after: avoid; break-after: avoid; }
"""


_KEEP_RE = re.compile(
    r'(<p>(?:<strong>)?口播(?:</strong>)?[:：]</p>)\s*(<blockquote>.*?</blockquote>)',
    re.S,
)

# 时间窗小节：<h3>…</h3> 后面最多跟一个 <h4> 和一个首行段落
_HEAD_RE = re.compile(
    r'(<h3>[^<]*(?:<[^>]+>[^<]*)*</h3>)(\s*(?:<h4>.*?</h4>\s*)?(?:<p>.*?</p>|<div class="keep">.*?</div>)?)',
    re.S,
)


def main() -> None:
    # 支持处理另一份脚本：python scripts/build_script_pdf.py 录屏脚本-7分钟版
    global SRC_MD, OUT_HTML, OUT_PDF
    stem = sys.argv[1] if len(sys.argv) > 1 else STEM
    SRC_MD = DOCS / f"{stem}.md"
    OUT_HTML = DOCS / f"{stem}.html"
    OUT_PDF = DOCS / f"{stem}.pdf"

    if not SRC_MD.exists():
        raise SystemExit(f"源文件不存在：{SRC_MD}")

    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "sane_lists"],
        output_format="html5",
    )
    body = smart_quotes(md.convert(SRC_MD.read_text(encoding="utf-8")))

    # ① 先把「口播：」与紧跟的引用块包进同一个不可分容器
    body = _KEEP_RE.sub(r'<div class="keep">\1\2</div>', body)
    # ② 再让每个时间窗小节与它的首行同页（保护发生在 .keep 之外，所以顺序不能反）
    body = _HEAD_RE.sub(r'<div class="head">\1\2</div>', body)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>SciAgent 录屏脚本</title>
<style>{CSS}</style></head>
<body>
{body}
</body>
</html>
"""
    OUT_HTML.write_text(html, encoding="utf-8")
    print(f"[1/3] HTML：{OUT_HTML.name}　{len(html):,} 字节")

    edge = next((p for p in EDGE_CANDIDATES if Path(p).exists()), None)
    if not edge:
        raise SystemExit("未找到 msedge.exe，无法打印 PDF")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_pdf = Path(tmp) / "doc.pdf"
        cmd = [
            edge, "--headless=new", "--disable-gpu", "--no-sandbox",
            "--no-first-run", "--no-pdf-header-footer",
            "--run-all-compositor-stages-before-draw",
            "--virtual-time-budget=12000",
            f"--user-data-dir={Path(tmp) / 'profile'}",
            f"--print-to-pdf={tmp_pdf}",
            OUT_HTML.as_uri(),
        ]
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if not tmp_pdf.exists():
            print(r.stdout[-1500:], r.stderr[-1500:])
            raise SystemExit("PDF 未生成")
        shutil.copy2(tmp_pdf, OUT_PDF)
        print(f"[2/3] PDF：{OUT_PDF.name}　耗时 {time.time() - t0:.1f}s")

    try:
        import pymupdf

        doc = pymupdf.open(OUT_PDF)
        chars = sum(len(p.get_text()) for p in doc)
        print(f"[3/3] {doc.page_count} 页　{chars:,} 字　{OUT_PDF.stat().st_size / 1024:.0f} KB")
    except ImportError:
        print("[3/3] 未装 pymupdf，跳过统计")


if __name__ == "__main__":
    main()
