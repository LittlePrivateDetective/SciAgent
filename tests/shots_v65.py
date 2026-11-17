"""补拍 v65 新增功能的截图（作品介绍文档用）。

基线脚本 `shots_for_doc.py` 覆盖的是老功能；这里只拍新增或改版过的场景，
并且**每个可能挂住的调用都带 JS 层超时**——上一轮跑基线时 `genOutline()`
的 Promise 一直不 settle，CDP 的 Runtime.evaluate 就跟着等，整条流水线卡死
八分钟。Promise.race 之后至少能拿到"超时"这个结果，继续拍下一张。

用法：
    ./.venv/Scripts/python.exe tests/shots_v65.py
    ./.venv/Scripts/python.exe tests/shots_v65.py --only future,subgraph
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from shots_for_doc import BASE, OUT, Browser  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    OUT.mkdir(parents=True, exist_ok=True)

    b = Browser(scale=1.0)
    rows: list[dict] = []

    def take(name: str) -> None:
        info = b.shot(name)
        rows.append(info)
        print(f"  [OK] {name:24s} {info['kb']:4d} KB")

    def run(js: str, timeout_s: int = 60) -> None:
        """在 JS 侧加超时：表达式本身返回 Promise 时，最多等 timeout_s 秒。"""
        wrapped = (
            "(async()=>{const __p=(async()=>{%s})();"
            "const __t=new Promise((_,r)=>setTimeout(()=>r(new Error('js-timeout')),%d));"
            "try{return await Promise.race([__p,__t]);}catch(e){return 'ERR:'+e.message;}})()"
            % (js, timeout_s * 1000)
        )
        r = b.js(wrapped)
        if isinstance(r, str) and r.startswith("ERR:"):
            print(f"     ! {r}")

    def want(key: str) -> bool:
        return (not only) or key in only

    try:
        b.goto(BASE + "/")
        if not b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60):
            print("首页未就绪")
            return 2
        b.wait("!window.__sciagent.warmHint", 40)

        # ---------- 20 作者核对：模型先答、再按首页署名纠正 ----------
        if want("author"):
            run("""const vm=window.__sciagent;
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='qa'; vm.selection=[d.id]; await vm.openDoc(d);
                await new Promise(r=>setTimeout(r,600));
                vm.ask('Attention Is All You Need的第6作者是谁，在哪个公司/机构工作');""", 120)
            b.wait("!window.__sciagent.loading && window.__sciagent.messages.length>0", 150, 0.6)
            run("""const el=document.querySelector('.chat-list')||document.querySelector('.qa-wrap');
                if(el) el.scrollTop=0;""", 10)
            time.sleep(1.0)
            take("20_author_check")

        # ---------- 21 悬停译：直接触发词层 handler，省掉真实鼠标轨迹 ----------
        if want("hover"):
            run("""const vm=window.__sciagent;
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='reader'; await vm.openDoc(d);
                vm.page=4; await vm.loadTextLayer();
                await new Promise(r=>setTimeout(r,900));
                vm.hover.on=true;
                const ws=vm.tl.words||[];
                const sents=vm.tl.sents||[];
                const i=ws.findIndex(w=>!w.cite && w.si!=null && sents[w.si] && (sents[w.si].text||'').length>50);
                if(i>=0) vm.onWordEnter(ws[i], i, {});
                return i;""", 60)
            time.sleep(4.0)          # 翻译要等模型回一轮
            take("21_hover_trans")

        # ---------- 22 子图重建：清空后只选 5 篇 ----------
        if want("subgraph"):
            run("""const vm=window.__sciagent; vm.centerView='graph';
                await vm.loadGraph(false);""", 90)
            b.wait("(()=>{const c=document.querySelector('.graph-canvas');"
                   "if(!c||!window.echarts)return false;"
                   "const ch=window.echarts.getInstanceByDom(c);"
                   "return ch&&window.__sciagent.graph.nodes.length>20;})()", 60, 0.4)
            run("""const vm=window.__sciagent;
                vm.openGraphPick(); vm.graphPickNone();
                const want=['1706.03762','1810.04805','2005.14165','1607.06450','2205.14135'];
                want.forEach(k=>{const d=vm.docs.find(x=>x.filename.startsWith(k)); if(d) vm.graphPick.ids.push(d.id);});
                await vm.applyGraphPick();""", 120)
            time.sleep(3.0)          # 力导向布局动画
            take("22_subgraph")

        # ---------- 23 未来工作方向（后继比对的结论因此有据可查） ----------
        if want("future"):
            run("await window.__sciagent.openFutureWork();", 120)
            b.wait("window.__sciagent.fw.visible && (window.__sciagent.fw.items||[]).length>0", 90, 0.5)
            time.sleep(1.4)
            take("23_future_work")
            run("window.__sciagent.fw.visible=false;", 10)

        # ---------- 24 新论文推荐（v65 改成全库画像，条数 1 → 5~6） ----------
        if want("rec"):
            run("""const vm=window.__sciagent;
                vm.centerView='reader'; await new Promise(r=>setTimeout(r,300));
                vm.openDiscover('rec'); await vm.loadRec();""", 150)
            b.wait("(window.__sciagent.disc.recItems||[]).length>0", 120, 0.6)
            time.sleep(1.2)
            take("24_recommend")
            run("window.__sciagent.disc.visible=false;", 10)

        # ---------- 25 本地 3B 切换：顶栏按钮 + 切换后的提示 ----------
        if want("local"):
            run("""const vm=window.__sciagent;
                vm.centerView='qa';
                if(vm.askRoute!=='local') await vm.setAskRoute('local');""", 90)
            time.sleep(1.6)
            take("25_local_mode")
            run("""const vm=window.__sciagent;
                if(vm.askRoute!=='cloud') await vm.setAskRoute('cloud');""", 90)
    finally:
        b.close()

    mf = OUT / "manifest_v65.json"
    mf.write_text(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "base": BASE,
                              "viewport": "1680x1050 @1x", "shots": rows},
                             ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n共 {len(rows)} 张 -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
