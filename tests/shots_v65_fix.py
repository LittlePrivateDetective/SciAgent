"""重拍四张失败的截图（作者核对 / 悬停译 / 子图 / 推荐）。

上一轮失败的原因分三类，逐个针对：
1. **残留污染**：作者题那次 SSE 没跑完，"Agent 正在执行…"一直挂在右栏，
   后面每张图都带着它。→ 每个场景开始前清空对话与弹窗状态。
2. **等错了东西**：`messages.length>0` 在用户消息 push 的瞬间就成立，
   真正的完成信号是 `loading` 变 false 且助手消息有内容。→ 改成轮询。
3. **一次干了太多步**：openDoc + 跳页 + 载入文本层挤在一个 await 里，
   页码会被异步渲染覆盖回 1。→ 拆成两步，中间等 `tl.loaded`。

另外子图那次只选中 4 篇：BERT 在本库里是 ACL 版（`N19-1423.pdf`），
文件名不含 arXiv 号，按 `1810.04805` 前缀找不到。→ 改按标题模糊匹配。

用法（**不要和其它请求并行跑**，会抢 Ollama）：
    ./.venv/Scripts/python.exe tests/shots_v65_fix.py
    ./.venv/Scripts/python.exe tests/shots_v65_fix.py --only author,hover
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from shots_for_doc import BASE, OUT, Browser  # noqa: E402

# 清场：关掉所有浮层、清空对话、解除 loading 残留
RESET = """
const vm=window.__sciagent;
vm.messages=[]; vm.loading=false;
vm.disc.visible=false; vm.fw.visible=false;
vm.survey.visible=false; vm.graphPick.visible=false;
vm.hover.on=false; vm.hover.text='';
1
"""

# 等"真的答完"：loading 落了且最后一条助手消息有正文
WAIT_DONE = """
const vm=window.__sciagent;
const t0=Date.now();
await new Promise(res=>{
  const iv=setInterval(()=>{
    const last=(vm.messages||[]).filter(m=>m.role==='assistant').pop();
    const has=(last&&(last.html||'').length>20);
    if((!vm.loading&&has)||Date.now()-t0>240000){clearInterval(iv);res();}
  },400);
});
const last=(vm.messages||[]).filter(m=>m.role==='assistant').pop();
JSON.stringify({loading:vm.loading, chars:(last&&(last.html||'').length)||0});
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    def want(k: str) -> bool:
        return (not only) or k in only

    b = Browser(scale=1.0)
    rows: list[dict] = []

    def take(name: str) -> None:
        info = b.shot(name)
        rows.append(info)
        print(f"  [OK] {name:24s} {info['kb']:4d} KB")

    def run(js: str, timeout_s: int = 120, label: str = "") -> str:
        wrapped = (
            "(async()=>{const __p=(async()=>{%s})();"
            "const __t=new Promise((_,r)=>setTimeout(()=>r(new Error('js-timeout')),%d));"
            "try{return await Promise.race([__p,__t]);}catch(e){return 'ERR:'+e.message;}})()"
            % (js, timeout_s * 1000)
        )
        r = b.js(wrapped)
        if label:
            print(f"     {label}: {r}")
        if isinstance(r, str) and r.startswith("ERR:"):
            print(f"     ! {r}")
        return r if isinstance(r, str) else ""

    try:
        # ---------------- 20 作者核对 ----------------
        if want("author"):
            b.goto(BASE + "/")
            if not b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60):
                print("首页未就绪")
                return 2
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            run("""const vm=window.__sciagent;
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='qa'; vm.selection=[d.id]; await vm.openDoc(d);
                await new Promise(r=>setTimeout(r,900));
                vm.ask('Attention Is All You Need的第6作者是谁，在哪个公司/机构工作');""", 60)
            print("     等答案…")
            run(WAIT_DONE, 260, "done")
            run("""const el=document.querySelector('.chat-list')||document.querySelector('.qa-wrap');
                if(el) el.scrollTop=0;""", 10)
            time.sleep(1.2)
            take("20_author_check")

        # ---------------- 21 悬停译 ----------------
        if want("hover"):
            b.goto(BASE + "/")
            b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            # 第一步：只打开文献，等页数就绪
            run("""const vm=window.__sciagent;
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='reader'; vm.selection=[d.id]; await vm.openDoc(d);""", 60)
            b.wait("window.__sciagent.pageCount>0", 60, 0.4)
            # 第二步：单独跳页并载入文本层（合在一起会被异步渲染打回第 1 页）
            run("""const vm=window.__sciagent;
                vm.page=4; await vm.loadTextLayer();""", 60)
            b.wait("window.__sciagent.tl.loaded && window.__sciagent.page===4", 60, 0.4)
            time.sleep(0.8)
            # 第三步：用真实鼠标移到句子上。直接调 onWordEnter 不带 clientX/clientY，
            # 浮层会算到视口外；必须让浏览器自己触发 mouseenter。
            pos = b.js("""(async()=>{const vm=window.__sciagent;
                vm.hover.on=true;
                const ws=vm.tl.words||[], sents=vm.tl.sents||[];
                const i=ws.findIndex(w=>!w.cite && w.si!=null && sents[w.si] && (sents[w.si].text||'').length>60);
                if(i<0) return 'no-word';
                const el=document.querySelectorAll('.tw')[i];
                if(!el) return 'no-el';
                // 文本层坐标是整页坐标，不滚到视口内会算出 4000+px 的浮层位置
                el.scrollIntoView({block:'center'});
                await new Promise(r=>setTimeout(r,600));
                const r=el.getBoundingClientRect();
                return JSON.stringify({i, x:r.left+r.width/2, y:r.top+r.height/2});})()""")
            if isinstance(pos, str) and pos.startswith("ERR:"):
                print(f"     ! {pos}")
            else:
                p = json.loads(pos)
                # 用程序触发但必须带 clientX/clientY：浮层按光标定位，
                # 不带坐标会算到视口外；带坐标则和真实悬停效果一致。
                b.js("""(()=>{const vm=window.__sciagent;
                    const ws=vm.tl.words||[], i=%d, x=%f, y=%f;
                    vm.onWordEnter(ws[i], i, {clientX:x, clientY:y}); return 1;})()"""
                    % (p["i"], p["x"], p["y"]))
                b.wait("window.__sciagent.hover.zh && window.__sciagent.hover.zh.length>4", 25, 0.3)
                # 再触发一次（此时命中翻译缓存，立即显示），避免上一次的 mouseleave 延迟把浮层收起
                b.js("""(()=>{const vm=window.__sciagent;
                    const ws=vm.tl.words||[], i=%d, x=%f, y=%f;
                    vm.onWordEnter(ws[i], i, {clientX:x, clientY:y}); return 1;})()"""
                    % (p["i"], p["x"], p["y"]))
                time.sleep(0.35)
            # 不能走 take()：它会把鼠标移到 (4,4) 来清 hover，浮层正好被 mouseleave 关掉。
            diag = b.js("""(()=>{const vm=window.__sciagent;
                const el=document.querySelector('.hover-tip');
                const r=el&&el.getBoundingClientRect();
                return JSON.stringify({visible:vm.hover.visible,
                  zh:(vm.hover.zh||'').slice(0,24), style:vm.hover.style,
                  tip:!!el, rect:r&&[Math.round(r.left),Math.round(r.top),Math.round(r.width),Math.round(r.height)]});})()""")
            print("     hover-diag:", diag)
            info = b.shot("21_hover_trans")
            rows.append(info)
            print(f"  [OK] {'21_hover_trans':24s} {info['kb']:4d} KB")

        # ---------------- 25 本地模式 ----------------
        if want("localmode"):
            b.goto(BASE + "/")
            b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            run("""const vm=window.__sciagent;
                window.__SCIAGENT_NO_CACHE=true;   // 不让"命中缓存 0.0s"进截图
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='reader'; vm.selection=[d.id]; await vm.openDoc(d);
                await vm.setAskRoute('local');
                vm.page=1; await vm.loadTextLayer();
                await new Promise(r=>setTimeout(r,800));""", 120, "switch")
            # 第一问只用来把 3B 模型加载进显存，不截图
            run("window.__sciagent.ask('这篇论文的标题是什么？');", 20)
            run(WAIT_DONE, 260, "warm-done")
            run("window.__sciagent.messages=[]; window.__sciagent.loading=false;", 10)
            run("window.__sciagent.ask('Attention Is All You Need 里多头注意力的头数 h 是多少？');", 20)
            run(WAIT_DONE, 260, "local-done")
            run("""const el=document.querySelector('.chat-list')||document.querySelector('.qa-wrap');
                if(el) el.scrollTop=0;""", 10)
            time.sleep(1.2)
            take("25_local_mode")

        # ---------------- 22 子图重建（按标题选 5 篇） ----------------
        if want("subgraph"):
            b.goto(BASE + "/")
            b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            run("""const vm=window.__sciagent; vm.centerView='graph';
                await vm.loadGraph(false);""", 120)
            b.wait("(()=>{const c=document.querySelector('.graph-canvas');"
                   "if(!c||!window.echarts)return false;"
                   "const ch=window.echarts.getInstanceByDom(c);"
                   "return ch&&window.__sciagent.graph.nodes.length>20;})()", 60, 0.4)
            # 按标题模糊匹配：BERT 是 ACL 版，文件名不含 arXiv 号
            r = run("""const vm=window.__sciagent;
                const keys=['Attention Is All You Need','BERT','Few-Shot','Layer Normalization','FlashAttention'];
                vm.openGraphPick(); vm.graphPickNone();
                for(const k of keys){
                  const d=vm.docs.find(x=>((x.title||'')+x.filename).toLowerCase().includes(k.toLowerCase()));
                  if(d && !vm.graphPick.ids.includes(d.id)) vm.graphPick.ids.push(d.id);
                }
                await vm.applyGraphPick();
                return JSON.stringify({picked:vm.graphPick.ids.length, nodes:(vm.graph.nodes||[]).length});""",
                120, "subgraph")
            time.sleep(3.2)   # 力导向布局收敛
            take("22_subgraph")

        # ---------------- 23 未来工作方向 ----------------
        if want("future"):
            b.goto(BASE + "/")
            b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            run("""const vm=window.__sciagent;
                await vm.openFutureWork();
                const t0=Date.now();
                while(!vm.fw.visible && Date.now()-t0<180000){
                  await new Promise(r=>setTimeout(r,600));
                }
                return JSON.stringify({visible:vm.fw.visible,
                                       items:(vm.fw.items||[]).length,
                                       stats:vm.fw.stats||null});""", 200, "future")
            time.sleep(1.4)
            take("23_future_work")

        # ---------------- 24 新论文推荐 ----------------
        if want("rec"):
            b.goto(BASE + "/")
            b.wait("window.__sciagent && window.__sciagent.docs.length > 0", 60)
            b.wait("!window.__sciagent.warmHint", 40)
            run(RESET, 10)
            run("""const vm=window.__sciagent;
                const d=vm.docs.find(x=>x.filename.startsWith('1706.03762'))||vm.docs[0];
                vm.centerView='reader'; await vm.openDoc(d);
                await new Promise(r=>setTimeout(r,500));
                vm.openDiscover('rec');""", 60)
            run("""const vm=window.__sciagent;
                await vm.loadRec();
                const t0=Date.now();
                while((vm.disc.recItems||[]).length===0 && !vm.disc.recNote && Date.now()-t0<180000){
                  await new Promise(r=>setTimeout(r,800));
                }
                return JSON.stringify({items:(vm.disc.recItems||[]).length,
                                       topics:(vm.disc.recTopics||[]).length,
                                       note:vm.disc.recNote||''});""", 200, "rec")
            time.sleep(1.4)
            take("24_recommend")
    finally:
        b.close()

    print(f"\n共 {len(rows)} 张")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
