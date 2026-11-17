"""重拍数据图表四种类型：柱状 / 折线 / 雷达 / 表格（Markdown）。

用途：作品介绍 3.12 要展示四种图型，不能只放一张柱状图。
截图基址通过 SHOT_BASE 指定（默认 8013），本次用云端模式实例 8014。

用法：
    SHOT_BASE=http://127.0.0.1:8014 ./.venv/Scripts/python.exe tests/shots_charts.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from shots_for_doc import BASE, OUT, Browser  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CSV_DIR = ROOT / "docs" / "samples" / "demo_charts"

CASES = [
    ("09_chart_bar", "01_bar_attention_bleu.csv", "bar", "mermaid", "WMT 2014 BLEU 对比"),
    ("09_chart_line", "02_line_llama2_scaling.csv", "line", "mermaid", "Llama 2 规模扩展"),
    ("09_chart_radar", "03_radar_7b_vs_baselines.csv", "radar", "tikz", "7B 级模型六维对比"),
    ("09_chart_table", "05_table_simple.csv", "table", "markdown", "三种方法指标对比"),
]


def main() -> int:
    b = Browser(scale=1.0)
    rows = []
    try:
        b.goto(BASE + "/")
        if not b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60):
            print("首页未就绪")
            return 2
        b.wait("!window.__sciagent.warmHint", 40)
        b.js("window.__sciagent.centerView='write'; window.__sciagent.wr.tab='chart'; 1")

        for name, csv_name, kind, fmt, title in CASES:
            csv_text = (CSV_DIR / csv_name).read_text(encoding="utf-8")
            b.js(
                """(async()=>{const vm=window.__sciagent;
                    vm.centerView='write'; vm.wr.tab='chart';
                    vm.wv.csv=%s; vm.wv.cKind=%s; vm.wv.cFmt=%s; vm.wv.cTitle=%s;
                    await vm.genChart();
                    await new Promise(r=>setTimeout(r,1500));
                    return 1;})()"""
                % (json.dumps(csv_text), json.dumps(kind), json.dumps(fmt), json.dumps(title))
            )
            ok = b.wait(
                "window.__sciagent.wv.chart && !window.__sciagent.wv.cLoading",
                180,
                0.5,
            )
            if not ok:
                print(f"  [FAIL] {name} 生成超时")
                continue
            time.sleep(1.6)
            info = b.shot(name)
            rows.append(info)
            print(f"  [OK] {name:16s} {info['kb']:4d} KB  {kind}/{fmt}")
    finally:
        b.close()

    mf = OUT / "manifest_v65.json"
    old = {}
    if mf.exists():
        try:
            old = {r["file"]: r for r in json.loads(mf.read_text(encoding="utf-8")).get("shots", [])}
        except Exception:
            old = {}
    merged = {**old, **{r["file"]: r for r in rows}}
    mf.write_text(
        json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "base": BASE,
                    "shots": sorted(merged.values(), key=lambda r: r["file"])},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"\n共 {len(rows)} 张 -> {OUT}")
    return 0 if len(rows) == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
