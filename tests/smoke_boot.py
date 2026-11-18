"""首屏冒烟：验证 defer + 骨架屏改造后页面仍能正常挂载、无 JS 报错。

跑法：python tests/smoke_boot.py [url]
输出：控制台指标 + 一张 /tmp/boot_check.png
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import shots_for_doc as S  # noqa: E402
from shots_for_doc import Browser  # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8013"
S.OUT = Path("/tmp")

COLLECT = """
window.__errs = [];
window.addEventListener('error', function (e) {
  window.__errs.push('error: ' + (e.message || e.target && e.target.src || 'unknown'));
});
window.addEventListener('unhandledrejection', function (e) {
  window.__errs.push('reject: ' + String(e.reason));
});
"""


def main() -> None:
    b = Browser(scale=1)
    try:
        b.call("Page.addScriptToEvaluateOnNewDocument", {"source": COLLECT})
        t0 = time.time()
        b.goto(URL)

        # 骨架屏应该在脚本执行前就存在（纯 CSS，不依赖 JS）
        time.sleep(0.35)
        boot_early = b.js("!!document.getElementById('boot')")

        # 等 Vue 挂载 + 文献列表加载完
        ok = b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
        t_ready = time.time() - t0
        time.sleep(0.8)

        info = b.js("""(() => {
            const nav = performance.getEntriesByType('navigation')[0] || {};
            const paints = {};
            performance.getEntriesByType('paint').forEach(p => { paints[p.name] = Math.round(p.startTime); });
            const res = performance.getEntriesByType('resource');
            const js = res.filter(r => /\\.js/.test(r.name)).map(r => ({
                n: r.name.split('/').pop().slice(0, 28),
                ms: Math.round(r.duration), kb: Math.round((r.transferSize || 0) / 1024)
            }));
            return JSON.stringify({
                bootGone: !document.getElementById('boot'),
                docs: (window.__sciagent.docs || []).length,
                paints,
                dcl: Math.round(nav.domContentLoadedEventEnd || 0),
                load: Math.round(nav.loadEventEnd || 0),
                jsCount: js.length,
                jsSlow: js.sort((a, b) => b.ms - a.ms).slice(0, 5),
                errs: window.__errs || [],
                hasApp: !!document.querySelector('.layout') || !!document.querySelector('.topbar')
            });
        })()""")
        d = json.loads(info)

        print(f"骨架屏（脚本执行前）存在 : {boot_early}")
        print(f"骨架屏（挂载后）已移除   : {d['bootGone']}")
        print(f"Vue 挂载 + 文献加载完成  : {ok}（{t_ready:.2f}s）")
        print(f"文献数                   : {d['docs']}")
        print(f"主界面已渲染             : {d['hasApp']}")
        print(f"首屏绘制                 : {d['paints']}")
        print(f"DOMContentLoaded         : {d['dcl']} ms")
        print(f"load                     : {d['load']} ms")
        print(f"JS 资源 {d['jsCount']} 个，最慢 5 个：")
        for j in d["jsSlow"]:
            print(f"   {j['n']:30} {j['ms']:5} ms  {j['kb']:4} KB")
        print(f"JS 错误                  : {d['errs'] if d['errs'] else '无'}")

        b.shot("boot_check")
        print(f"截图                     : /tmp/boot_check.png")
    finally:
        b.close()


if __name__ == "__main__":
    main()
