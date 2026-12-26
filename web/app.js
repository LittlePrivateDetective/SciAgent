/* SciAgent 前端：Vue3 + Element Plus，单文件无构建链。
 * 设计取舍：不上 React/Vite，因为 8 天工期里构建链是纯风险项；
 * 但保留了"组件化 + 状态驱动"的结构，后续换框架只替换视图层。
 */

/* ---------- 演示令牌透传（对应后台「访问令牌校验」） ----------
 * 后台把 guard_mode 切成 enforce 后，所有请求都要带令牌。这里统一包一层
 * window.fetch，而不是去改二十几处调用点——改漏一处就是"只有那个功能 401"，
 * 而以后新增的接口还会继续漏。
 * 地址栏里的 token 读完立刻从 URL 抹掉：用户截图、复制链接时不该把令牌带出去。
 */
(() => {
  const u = new URL(location.href);
  const fromUrl = u.searchParams.get("token");
  if (fromUrl) {
    try { localStorage.setItem("sciagent_token", fromUrl); } catch (_) { /* 隐私模式下忽略 */ }
    u.searchParams.delete("token");
    history.replaceState({}, "", u.pathname + (u.search ? u.search : "") + u.hash);
  }
  const raw = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const headers = new Headers(init.headers || {});
    try {
      const demoToken = fromUrl || localStorage.getItem("sciagent_token") || "";
      if (demoToken && !headers.has("X-Demo-Token")) headers.set("X-Demo-Token", demoToken);
      const authToken = localStorage.getItem("sciagent_auth_token")
        || sessionStorage.getItem("sciagent_auth_token") || "";
      if (authToken && !headers.has("Authorization")) {
        headers.set("Authorization", `Bearer ${authToken}`);
      }
    } catch (_) { /* ignore */ }
    return raw(input, { ...init, headers });
  };
})();

const { createApp, reactive, nextTick } = Vue;

// ECharts 实例放在组件外：它持有大量 DOM 引用，放进响应式对象会被深度代理拖慢
let _chart = null;

/* ---------- 写作助手的三种出图格式（官方 1.6.2 / 1.6.3） ----------
 * 格式清单与后端 FORMATS 表一一对应；前端先按 kind 过滤，用户就不会选到
 * "雷达图 + Mermaid" 这种后端一定拒绝的组合，省掉一次 400 往返。
 */
const TOPO_FMTS = [
  { k: "mermaid", label: "Mermaid" },
  { k: "dot", label: "Graphviz" },
  { k: "tikz", label: "TikZ" },
  { k: "matplotlib", label: "Matplotlib" },
];
const CHART_FMTS = {
  bar: [
    { k: "mermaid", label: "Mermaid" },
    { k: "tikz", label: "TikZ" },
    { k: "matplotlib", label: "Matplotlib" },
  ],
  line: [
    { k: "mermaid", label: "Mermaid" },
    { k: "tikz", label: "TikZ" },
    { k: "matplotlib", label: "Matplotlib" },
  ],
  radar: [
    { k: "tikz", label: "TikZ（polaraxis）" },
    { k: "matplotlib", label: "Matplotlib" },
  ],
  table: [
    { k: "latex", label: "LaTeX 三线表" },
    { k: "markdown", label: "Markdown" },
  ],
};
const EXT = { mermaid: "mmd", dot: "gv", tikz: "tex", matplotlib: "py", latex: "tex", markdown: "md", bib: "bib" };

// 架构图预览的 ECharts 实例。和引用图谱一样放在组件外：
// 它持有 canvas 与大量内部对象，进响应式代理后每次 setOption 都会被深拷贝一遍。
let _topoChart = null;
let _chartChart = null;   // 数据图表预览（自己画，不用 mermaid）
let _outlineMindmap = null; // 论文框架思维导图 ECharts 实例
let _chatWs = null;
let _chatWsTimer = null;

const CHART_PALETTES = {
  nature: ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"],
  ieee: ["#1d4ed8", "#0284c7", "#0f766e", "#4f46e5", "#64748b", "#38bdf8"],
  science: ["#3B4992", "#EE0000", "#008B45", "#631879", "#008280", "#BB0021"],
  morandi: ["#5c7cfa", "#e5989b", "#6b9080", "#b5838d", "#e9c46a", "#84a59d"],
};
const TOPO_THEMES = {
  ieee: { primaryColor: "#eef5ff", primaryTextColor: "#1e3a8a", primaryBorderColor: "#3b82f6", lineColor: "#2563eb", secondaryColor: "#f8fafc", tertiaryColor: "#eff6ff" },
  nature: { primaryColor: "#ecfdf5", primaryTextColor: "#064e3b", primaryBorderColor: "#10b981", lineColor: "#059669", secondaryColor: "#f0fdf4", tertiaryColor: "#d1fae5" },
  slate: { primaryColor: "#f8fafc", primaryTextColor: "#0f172a", primaryBorderColor: "#64748b", lineColor: "#475569", secondaryColor: "#f1f5f9", tertiaryColor: "#e2e8f0" },
  violet: { primaryColor: "#f5f3ff", primaryTextColor: "#4c1d95", primaryBorderColor: "#8b5cf6", lineColor: "#7c3aed", secondaryColor: "#faf5ff", tertiaryColor: "#ede9fe" },
};

/* ---------- 重型库按需加载 ----------
   mermaid 3.18 MB + echarts 0.98 MB，只在"流程图/图表/写作"面板用到。
   首屏引进来 = 用户点开链接要白等几秒。改成第一次真要用时才注入 <script>，
   同一个库只会加载一次（Promise 缓存）。 */
const _vendorLoading = {};
function loadVendor(name, src) {
  if (_vendorLoading[name]) return _vendorLoading[name];
  _vendorLoading[name] = new Promise((resolve) => {
    const el = document.createElement("script");
    el.src = src;
    el.async = true;
    el.onload = () => resolve(true);
    el.onerror = () => {
      console.warn("按需加载失败：", src);
      delete _vendorLoading[name];   // 允许下次重试（比如临时断网）
      resolve(false);
    };
    document.head.appendChild(el);
  });
  return _vendorLoading[name];
}

async function ensureEcharts() {
  if (window.echarts) return true;
  return loadVendor("echarts", "/static/vendor/echarts.min.js");
}

async function ensureMermaid() {
  if (window.mermaid) return true;
  const ok = await loadVendor("mermaid", "/static/vendor/mermaid.min.js");
  if (ok && window.mermaid) {
    window.mermaid.initialize({
      startOnLoad: false,
      theme: "neutral",
      securityLevel: "loose",
      flowchart: { htmlLabels: true, useMaxWidth: true, curve: "basis" },
    });
  }
  return ok;
}

/* ---------- 极简 Markdown 渲染（够用即止：表格 / 粗体 / 行内代码 / 换行） ---------- */
function escHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function mdToHtml(md) {
  if (!md) return "";
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const lines = esc(md).split("\n");
  let html = "";
  let inTable = false;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (/^\|.*\|$/.test(line)) {
      const cells = line.replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      if (cells.every((c) => /^:?-{2,}:?$/.test(c))) continue; // 分隔行
      if (!inTable) {
        // 表格必须包一层可横向滚动的容器：右栏只有 360px，6 列表格若按
        // width:100% 挤压，每列只剩 50 多像素，中文会被挤成"一字一行"
        // （实测截图把 1706.03762v1_img.pdf 竖排成一列字符）。
        html += '<div class="md-table-wrap"><table class="md-table"><thead><tr>' +
          cells.map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>";
        inTable = true;
      } else {
        html += "<tr>" + cells.map((c) => `<td>${c}</td>`).join("") + "</tr>";
      }
      continue;
    }
    if (inTable) { html += "</tbody></table></div>"; inTable = false; }
    if (!line) { html += "<br>"; continue; }
    // 标题与分隔线：中译英产出的英文版是 Markdown 文档（# 标题 / ## 小节），
    // 不认 `#` 的话预览区就是一堆带井号的裸文本
    const h = /^(#{1,3})\s+(.+)$/.exec(line);
    if (h) {
      const lv = h[1].length;
      html += `<h${lv}>${h[2].replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")}</h${lv}>`;
      continue;
    }
    if (/^(-{3,}|_{3,})$/.test(line)) { html += "<hr>"; continue; }
    if (line.startsWith("&gt; ")) {
      const qtxt = line.slice(5).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`(.+?)`/g, "<code>$1</code>");
      const cls = qtxt.includes("AVL 数值自纠补正") ? "avl-fix-note" : "md-quote";
      html += `<div class="${cls}">${qtxt}</div>`;
      continue;
    }
    html += line.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`(.+?)`/g, "<code>$1</code>") + "<br>";
  }
  if (inTable) html += "</tbody></table></div>";

  // 锚点做成可点击徽章：[p3@120,480,468,512]
  return html.replace(
    /\[p(\d+)@(-?\d+),(-?\d+),(-?\d+),(-?\d+)\]/g,
    (m, p, x0, y0, x1, y1) =>
      `<span class="anchor" data-page="${p}" data-bbox="${x0},${y0},${x1},${y1}">p${p} ▸</span>`
  );
}

/* ---------- 句级精确高亮：用词级文本层把一句话还原成"贴着行"的几个小框 ---------- */

// 词形归一：保留字母、数字与汉字，展开 PDF 常见连字（ﬁ/ﬂ/ﬀ/ﬃ/ﬄ）。
function normTok(s) {
  return String(s || "")
    .replace(/\ufb00/g, "ff")
    .replace(/\ufb01/g, "fi")
    .replace(/\ufb02/g, "fl")
    .replace(/\ufb03/g, "ffi")
    .replace(/\ufb04/g, "ffl")
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fff]+/g, "");
}

/**
 * 把命中词下标按"行"聚成矩形。
 * words: [{x, y, w, h}]（PDF pt），idxs: 升序的命中下标。
 * 同一行（y 中心相差不超过 0.6 行高）且词间距不大时并成一个框；
 * 间距过大就断开——否则一句话跨栏/跨表格时会把中间无关内容一起涂黄。
 */
function lineRects(words, idxs) {
  const rects = [];
  let cur = null;
  for (const i of idxs) {
    const w = words[i];
    if (!w) continue;
    if (cur) {
      const sameLine = Math.abs(w.y + w.h / 2 - cur.yc) <= Math.max(2.5, cur.h * 0.6);
      const gap = w.x - cur.x1;
      if (sameLine && gap <= Math.max(10, cur.h * 1.1)) {
        cur.x1 = Math.max(cur.x1, w.x + w.w);
        cur.y0 = Math.min(cur.y0, w.y);
        cur.y1 = Math.max(cur.y1, w.y + w.h);
        continue;
      }
    }
    if (cur) rects.push(cur);
    cur = { x0: w.x, x1: w.x + w.w, y0: w.y, y1: w.y + w.h, yc: w.y + w.h / 2, h: w.h };
  }
  if (cur) rects.push(cur);
  return rects
    .filter((r) => r.x1 - r.x0 > 1 && r.y1 - r.y0 > 1)
    .map((r) => ({ x: r.x0, y: r.y0, w: r.x1 - r.x0, h: r.y1 - r.y0 }));
}

/* ---------- 公式渲染（KaTeX，修 D-66） ----------
 * 为什么不在 mdToHtml 里做：那里是纯字符串拼接，拿到的是已经转义的 HTML 片段；
 * KaTeX 要的是原始 TeX 文本，只能等 DOM 落地后再扫一遍。
 * 为什么要防抖：流式时每个 token 都会重建 innerHTML，逐帧调 KaTeX 会把主线程占满
 * （一个 60 字符的公式渲染约 3ms，一段答案里 8 个公式就是 24ms/帧，肉眼可见掉帧）。
 * CDN 没加载、公式语法有错，都必须安静降级成原文，不能影响正文可读性。
 */
const _mathTimers = new WeakMap();

function renderMath(el) {
  if (!el || typeof window.renderMathInElement !== "function") return;
  const txt = el.textContent || "";
  if (txt.indexOf("$") === -1 && txt.indexOf("\\(") === -1) return;
  try {
    window.renderMathInElement(el, {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "\\[", right: "\\]", display: true },
        { left: "$", right: "$", display: false },
        { left: "\\(", right: "\\)", display: false },
      ],
      throwOnError: false,
      errorColor: "#b91c1c",
      ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code", "option"],
    });
  } catch (e) {
    /* 渲染失败就保持原文，不打断阅读 */
  }
}

const vMath = {
  mounted(el) {
    renderMath(el);
  },
  updated(el) {
    const t = _mathTimers.get(el);
    if (t) clearTimeout(t);
    _mathTimers.set(
      el,
      setTimeout(() => {
        _mathTimers.delete(el);
        renderMath(el);
      }, 260)
    );
  },
};

const app = createApp({
  directives: { math: vMath },
  data() {
    return {
      warmHint: false,          // 冷启动预热中：超过 3 秒还没热完就显示提示条
      // 手机版当前显示哪一栏（docs/reader/qa）。桌面端三栏并排，这个值不起作用，
      // 只在 max-width:760px 的媒体查询里决定显示哪一块。
      mobilePane: "qa",
      info: {},
      // 正在解析入库的文件数：上传 25 页 PDF 要 13 秒，没有 loading 就会被当成"没反应"
      upQueue: 0,
      // 本次问答走哪个后端：cloud / local。只对"这一问"生效（请求头 X-LLM-Route），
      // 不是全局路由开关——全局那份在后台参数中心，动了会换掉所有人的模型。
      askRoute: "cloud",
      docs: [],
      // 勾选的文献 id：既是问答/写作的检索范围，也是批量删除的选中集
      selection: [],
      batchDeleting: false,
      activeDoc: null,
      page: 1,
      pageCount: 1,
      // 连续滚动的页面尺寸固定为"铺满宽度"。
      // 以前还有一个 fit=一页约一屏的档位，但它按屏高算宽度：面板宽 800 左右时
      // 只有 530 宽，正文小到看不清，读者还得再点一次切回来，索性去掉这个档位。
      // 在此基础上再乘一个缩放比例（%）。只改 CSS 宽度不改布局结构，
      // 放大后由阅读区横向滚动承接，文字层靠同一个 scale 自动跟随。
      zoom: 100,
      // 阅读区实测宽度（像素）。frameStyle 用它算页宽，见 measureStage()
      stageW: 0,
      pageSizes: {},
      sections: [],
      showTree: false,
      highlights: [],
      // 点章节树跳转时高亮 1 秒：secFlashPage 是"没有文字层时可退化的整页描边"
      secFlashPage: 0,
      // 页内文本层：words 里每项带预处理好的 style，避免每帧现算 200+ 个词的定位。
      // scale 由图片实际渲染宽度换算，文本层内部一律按 PDF 原始 pt 布局。
      tl: { words: [], sents: [], loaded: false, scale: 1, W: 0, H: 0, page: 0, zhLoading: false },
      // 页图加载失败：原来是浏览器默认的破图标，什么信息都不给。
      // 换成明确的一句"这一页没加载出来 + 重新加载"，评委知道是环境问题还是内容问题。
      imgFailed: false,
      // 连续滚动下每页都可能单独失败；记录到页码上，滚回去还能看到重试入口
      failedPages: {},
      imgNonce: 0,          // 重试用：拼在 URL 上绕开浏览器缓存
      refIndex: {},   // 引用编号 → {index,page,bbox,text}
      // 对话模式：false=快速（直接作答），true=深思（模型先推理再作答）。
      // 默认深思：官方要求展示思考过程，而快速模式下模型不产出推理内容，
      // 界面上就只剩几条管线阶段——那不叫"思考"。觉得慢可以点一下切成快速。
      // 推理深度模式：auto（默认，基于 SciBench-30 & LongDoc-20 实测边界自适应路由）| fast | deep
      thinkMode: "auto",
      // 写作 Copilot：模型只写论述 + [n]，References 条目全部由服务端从库内元数据拼出
      wr: {
        idea: "", lang: "en", topK: 6, loading: false, rLoading: false,
        refineSec: "all", refineInst: "", result: null, error: "", tab: "outline",
      },
      // 文献库实时筛选关键词
      docQuery: "",
      // 写作助手 Tab 04（论文翻译）：中英自动识别互译 + LaTeX 公式保护
      wt: { src: "", out: "", style: "polish", dir: "en", loading: false, error: "" },
      // 写作多会话工作区 + 生成记录历史（自动持久化到 localStorage）
      wrSessions: [],
      wrActiveId: "",
      wrSessPop: false,
      wrHistory: [],
      wrHistOpen: false,
      wrHistFilter: "all",
      // 工作台三栏折叠与顶栏/更多菜单浮层（方案 A）
      leftCollapsed: false,
      rightCollapsed: false,
      rightReadPref: false,   // 记住用户在阅读/对照模式下是否手动收起了右栏
      sysPop: false,
      leftMorePop: false,
      chatMorePop: false,
      multiDocPop: false,
      multiDocQuery: "",
      docMgr: { visible: false, query: "" },
      // 课题组共享句级锚点批注（阶段 4：原位 PDF 高亮 + 分组可见 + 实时协同 + 状态流转 + 纪要导出）
      ann: {
        open: false, loading: false, saving: false, exporting: false,
        items: [], pageCounts: {},
        author: (function () { try { return localStorage.getItem("sciagent.author") || "研究员"; } catch (e) { return "研究员"; } })(),
        page: 1, quote: "", note: "", color: "yellow", tag: "note",
        visibility: "public", roomId: "", shareToRoom: true, rects: [],
        showOnPdf: true,
        scope: "all",
        filterRoomId: "",
        filterTag: "",
        query: "",
        focusId: "",
        hoverId: "",
        editId: "", editNote: "", editColor: "yellow", editTag: "note",
        replyTo: "", replyText: "",
      },
      // 全界面阅读字号 / 视图缩放（%）
      writeZoom: 100,
      chatZoom: 100,
      graphZoom: 100,
      // 右侧智能问答多开会话
      chatSessions: [],
      chatActiveId: "",
      chatSessPop: false,
      // 架构拓扑图（1.6.2）+ 数据图表与图注（1.6.3）：两块共用一套代码/预览布局
      wv: {
        idea: "", tLang: "zh", refine: "", rLoading: false,
        tLoading: false, tError: "", topology: null, tFmt: "mermaid", svg: "",
        csv: "",
        cKind: "bar", cFmt: "mermaid", cTitle: "实验结果",
        cLoading: false, cError: "", chart: null, chartSvg: "", chartStale: false,
        cRefine: "", cRLoading: false,
        docTables: [], docTablesDocId: "", docTablesLoading: false, pickedTable: "",
        sampleCsv: "Model,BLEU,Params\nTransformer,28.4,65\nBERT,34.5,110\nGPT-3,41.0,175",
      },
      // 阶段 2：写作高可视化配置 & 持久化版本历史（v1 -> v2 -> v3 无损回退）
      wViz: {
        outlineView: "tree",
        collapsedSecs: {},
        topoView: "mermaid",
        topoTheme: "ieee",
        chartPalette: "nature",
        chartLabels: true,
        chartStack: false,
        chartSmooth: true,
      },
      wVer: {
        outline: { list: [], activeId: "" },
        topology: { list: [], activeId: "" },
        chart: { list: [], activeId: "" },
      },
      // 阶段 3：类抖音私信 & 研究分组群聊 + 通用富卡片转发
      chat: {
        open: false,
        filter: "all",
        rooms: [],
        activeRoomId: "",
        messages: [],
        msgFilter: "all",
        searchQuery: "",
        docsOpen: false,
        pendingRequests: 0,
        requestsOpen: false,
        requests: [],
        replyTo: null,
        mentionOpen: false,
        mentionQuery: "",
        uploading: false,
        loadingMsgs: false,
        membersOpen: false,
        loadingMembers: false,
        members: [],
        myRole: "",
        draft: "",
        sending: false,
        totalUnread: 0,
        addModal: false,
        addMode: "friend",
        friendRid: "",
        lookupLoading: false,
        lookupUser: null,
        lookupError: "",
        profileOpen: false,
        profileLoading: false,
        profileUser: null,
        profileReq: null,
        inviteOpen: false,
        inviteLoading: false,
        inviteFriends: [],
        inviteRid: "",
        invitingId: "",
        groupName: "",
        groupMembers: "",
        joinCode: "",
        submitting: false,
      },
      forward: {
        open: false,
        msgType: "",
        badge: "",
        title: "",
        subtitle: "",
        payload: null,
        note: "",
        sending: false,
      },
      sel: { visible: false, loading: false, src: "", zh: "", title: "划词翻译", style: {}, truncated: false, dragging: false, x: 0, y: 0 },
      citePop: { visible: false, index: 0, page: 1, bbox: null, text: "", style: {}, x: 0, y: 0, cites: [], occ: 0 },
      // 悬停翻译（官方 1.3.3.1）：默认关，打开后鼠标停 0.4 秒译整句。
      // cache 是为了"同一句反复悬停不重复请求"——一页读下来常见句子会被来回扫。
      // rects：当前悬停那一句在页面上的矩形（按行拆），用来把原句框出来
      hover: { on: false, visible: false, loading: false, src: "", zh: "", note: "", style: {},
               timer: null, hideTimer: null, cache: {}, si: null, rects: [], crossPage: 0, crossRects: [] },
      // 回答正文内 [pN ▸] 锚点徽标悬停预览浮窗
      anchorPop: { visible: false, page: 0, docName: "", text: "", style: {} },
      // 中文译本（官方 1.3.3.2）：读 translations 缓存拼 Markdown，可预览可下载
      zh: {
        visible: false, loading: false, markdown: "", chars: 0, total: 0,
        translated: 0, missing: 0, verbatim: 0, ratio: 0, title: "", docId: "", truncated: false,
      },
      // 运行模式：cloud / offline。offline 会同时换掉查询向量、向量表、重排和生成，
      // 是"纯本地版"的总开关；和下面只切生成模型的 askRoute 不是一回事。
      offlineMode: false,
      offlineSwitching: false,
      offlineInfo: {},
      offlineExpose: false,
      // v3.0：平滑云端/本地 Ollama 模式切换与接口配置
      localOfflineUi: false,
      localCfg: {
        open: false,
        baseUrl: "http://127.0.0.1:11434",
        model: "qwen2.5:3b",
        testing: false,
      },
      // v3.0：纯净账号系统（免验证码 + 记住密码 + 自动分配科研 ID）
      auth: {
        checked: false,
        user: null,
        mode: "login",
        username: "",
        password: "",
        nickname: "",
        remember: true,
        loading: false,
        error: "",
        profilePop: false,
        editingNick: false,
        nickDraft: "",
      },
      messages: [],
      // 消息自增 id：模板的 :key 用它而不是下标。删中间一条时，下标会让
      // 后面的节点复用前一条的 DOM（气泡里是 v-html），出现"删了 A 却显示 B"。
      msgSeq: 0,
      question: "",
      mode: "qa",   // 保留字段兼容后端；前端不再暴露"对比"开关
      scope: "all",
      // 流式默认开：官方要求能展示思考过程，而检索/通读/推理这几步只有流式
      // 才逐个推得出来（非流式是一次性返回整段，用户只看到一个 loading 圈）。
      // 关掉仍可用：一次性返回，适合网络差时兜底。
      streamMode: true,
      trash: { visible: false, items: [], purging: false },
      // 论文发现与推荐（官方 1.4）：三个 tab 各自独立加载，互不阻塞
      disc: {
        visible: false, tab: "search", q: "", searching: false, searched: false,
        results: [], searchMs: 0,
        refLoading: false, refItems: [], refSelected: [], refTotal: 0, refMatched: 0,
        job: null, jobTimer: null,
        recLoading: false, recItems: [], recTopics: [], recDays: 180, recNote: "",
        userId: "default",
        cfActive: false,
        importing: "",
        watch: null,
        watchRunning: false,
      },
      formulaLatex: {},
      // 整篇中译英（官方 1.6.4）：后台任务 + 轮询，产出 Markdown
      en: {
        visible: false, running: false, done: 0, total: 0, error: "",
        text: "", chars: 0, ms: 0, segments: 0, skipped: 0,
        docId: "", docTitle: "", timer: null,
      },
      loading: false,
      rescanning: false,
      centerView: "reader",
      // 中英对照状态：segs 是"已加载的段落序列"，按页追加
      bi: {
        segs: [],
        loaded: 0,
        loadingMore: false,
        sync: true,
        cur: 0,
        // 鼠标指向的段落：左右两栏同时高亮同一段，这是"指哪看哪"的唯一依据。
        // 之前用滚动位置算高亮，滚动时整段反复闪，反而看不出对应关系。
        hover: -1,
        // 对照区字号缩放（%）。只改 font-size，不改栏宽与段落结构，
        // 否则两侧同一段的相对位置会变，联动算出来的落点就偏了。
        zoom: 100,
        cached: { total: 0, done: 0, ratio: 0 },
        job: { running: false, done: 0, total: 0, error: "" },
        docId: "",
      },
      graph: { nodes: [], edges: [], stats: null, insights: null, clusters: [] },
      // 图谱的文献筛选：applied 为空数组 = 全库（默认）；非空 = 只在这些文献之间建图。
      // 注意不是"隐藏其他节点"，后端会在子图上重算 PageRank / 角色 / 社区。
      graphPick: { visible: false, ids: [], applied: [], loading: false },
      graphLoading: false,
      selectedNode: null,
      dup: { visible: false, message: "", items: [], pendingId: "" },
      survey: { visible: false, html: "", papers: [], loading: false },
      // 未来工作探索（赛题 1.5.4）：后端从各篇 Future Work / Limitations 原句里抽，
      // 前端只负责列出来并标出处。不缓存结果——库一变（新论文、重解析）就该跟着变。
      fw: { visible: false, items: [], method: "", stats: null, loading: false },
      // 推荐问题自带前提，点下去必须先满足前提，否则必错：
      //   前三条问的是 Transformer 原文里的作者/GPU/BLEU，只有对着那一篇才答得对；
      //   最后一条是跨文献对比，只有当库里有 BERT 与 Transformer 两篇时才成立。
      // 实测（4 题 × 2 范围 × 2 模式）：固定用「当前文献」点第 4 条，会在无关文献里
      // 检索并编出"承袭关系"；固定用「全部文献」点前三条，会答成"机构未提及"。
    };
  },
  computed: {
    biTranslateLabel() {
      if (this.bi.job && this.bi.job.running) {
        return `翻译中 ${this.bi.job.done}/${this.bi.job.total}`;
      }
      const tot = (this.bi.cached && this.bi.cached.total) || 0;
      const done = (this.bi.cached && this.bi.cached.done) || 0;
      if (tot > 0 && done > 0 && done < tot) {
        return `续译剩余 ${tot - done} 段`;
      }
      if (tot > 0 && done >= tot) {
        return "已全译 ✓";
      }
      return "整篇翻译";
    },
    biTranslateTitle() {
      const tot = (this.bi.cached && this.bi.cached.total) || 0;
      const done = (this.bi.cached && this.bi.cached.done) || 0;
      if (tot > 0 && done > 0 && done < tot) {
        const rem = tot - done;
        const sec = Math.max(5, Math.ceil(rem * 1.2));
        return `已缓存 ${done}/${tot} 段，点击断点续译剩余 ${rem} 段（预计约 ${sec} 秒）`;
      }
      const est = Math.max(10, Math.ceil((this.pageCount || 1) * 4.5));
      return `使用加强翻译模型并发翻译整篇（${this.pageCount || 1} 页预计约 ${est} 秒，已译段落自动跳过）`;
    },
    quickPrompts() {
      if (this.selection.length >= 2) {
        return [
          { label: "方法对比", q: "对比已勾选的这几篇论文的核心方法、优缺点与适用场景" },
          { label: "指标对比", q: "对比这些论文的主要实验基准与核心指标差异" },
          { label: "演进脉络", q: "梳理这些工作之间的技术承袭与关键演进变化" },
        ];
      }
      if (this.scope === "all" && this.docs.length) {
        return [
          { label: "跨篇对比", q: "对比库中不同代表性模型在核心架构与注意力机制上的演进差异" },
          { label: "基准汇总", q: "汇总库中多篇论文在主要公开基准上的实验指标与对比结论" },
          { label: "方法脉络", q: "梳理本库文献从基础架构到大模型扩展的关键技术路线" },
          { label: "共性局限", q: "总结库中多篇论文共同提到的局限性与未来研究方向" },
        ];
      }
      if (this.activeDoc) {
        return [
          { label: "核心方法", q: "这篇论文的核心方法、架构设计和主要创新点是什么？" },
          { label: "实验指标", q: "论文在主要基准上的实验结果和基线对比数据有哪些？" },
          { label: "作者机构", q: "这篇论文的作者和所属机构是谁？" },
          { label: "局限展望", q: "论文讨论了哪些局限性或未来研究方向？" },
        ];
      }
      return [
        { label: "跨库对比", q: "对比 Transformer 与 Swin Transformer 的注意力复杂度和设计差异" },
        { label: "优化器参数", q: "Attention Is All You Need 使用了什么优化器及超参数？" },
      ];
    },
    activeDocId() { return this.activeDoc ? this.activeDoc.id : ""; },
    // 本地模型是否真的可用：开关 + Ollama 端口可达 + 模型名在本机，三条件后端合判。
    // 公网实例答案是 false，这里就不渲染切换按钮——不给点了必错的选项。
    localReady() { return !!(this.info.local && this.info.local.available); },

    // 选中节点的邻居：谁引用了它、它引用了谁。侧卡里把标题列出来，
    // 图上标签一多会互相压着，列表才是能逐条读清的地方。
    gNeighbors() {
      const sel = this.selectedNode;
      if (!sel) return { cites: [], citedBy: [] };
      const byId = {};
      (this.graph.nodes || []).forEach((n) => { byId[n.id] = n; });
      const cites = [], citedBy = [];
      for (const e of this.graph.edges || []) {
        if (e.source === sel.id && byId[e.target]) cites.push(byId[e.target]);
        else if (e.target === sel.id && byId[e.source]) citedBy.push(byId[e.source]);
      }
      return { cites, citedBy };
    },
    // 本地不可用时按钮改成灰色常显，靠这条说明"为什么点不了"。
    // 原来三条件不满足就整块不渲染，用户第一反应是"功能被删了"——已经遇到三次。
    localHint() {
      const l = this.info.local;
      if (!l) return "还在读取本地模型状态";
      if (!l.enabled) return "后台未启用本地模型：把 deploy/.env 的 OLLAMA_ENABLED 改成 1 再重启服务";
      if (!l.reachable) return "连不上 Ollama（" + l.url + "）。双击 Ollama 桌面应用启动后刷新本页";
      if (!(l.models || []).length) return "Ollama 里没有模型：确认 OLLAMA_MODELS 指向 D:////ollama-models";
      return l.reason || "本地模型暂不可用";
    },
    uploading() { return this.upQueue > 0; },
    // 当前生效的模型名：按钮旁边那一行小字。切到本地就显示自训模型名，
    // 让"这一问到底谁答的"在界面上有字面证据，而不是只靠耗时猜。
    wtDetectedTarget() {
      const s = (this.wt && this.wt.src || "").trim();
      if (!s) return "en";
      const zhN = (s.match(/[\u4e00-\u9fff]/g) || []).length;
      const enN = (s.match(/[A-Za-z]/g) || []).length;
      // 中文字符占比高则译英，否则英文译中
      return zhN >= 2 && zhN * 2 >= enN * 0.4 ? "en" : (enN >= 4 ? "zh" : "en");
    },
    activeModelName() {
      if (!this.info.llm) return "";
      if (this.askRoute === "local" && this.info.local) return this.info.local.model;
      return this.info.llm.mock ? "模拟" : this.info.llm.model;
    },
    viewTitle() {
      return { reader: "阅读器", bilingual: "中英对照", graph: "引用图谱", write: "写作助手" }[this.centerView] || "阅读器";
    },
    activeWrSessionTitle() {
      const cur = (this.wrSessions || []).find((s) => s.id === this.wrActiveId);
      return (cur && cur.title) || "写作 1";
    },
    thinkLabel() {
      if (this.askRoute === "local") return "快速";
      return { auto: "自动", fast: "快速", deep: "深思" }[this.thinkMode] || "自动";
    },
    thinkBtnTitle() {
      if (this.askRoute === "local") {
        return "本地 3B 不支持深思：它没有思维链，自动与深思均收敛为快速直出";
      }
      if (this.thinkMode === "auto") {
        return "自动模式（点击切换为「快速」）：基于文档页数与问题意图自适应路由——百页以上长文献或中长篇公式推导自动深思，短文与跨篇对比自动快速";
      }
      if (this.thinkMode === "fast") {
        return "快速模式（点击切换为「深思」）：跳过长思考，3–5s 极速直出，适合查值、作者与跨篇对比";
      }
      return "深思模式（点击切回「自动」）：强制开启思维链推理与审稿，适合复杂公式与长书归纳";
    },
    activeChatSessionTitle() {
      const cur = (this.chatSessions || []).find((s) => s.id === this.chatActiveId);
      return (cur && cur.title) || "新对话";
    },
    selectedDocSummary() {
      if (!this.selection.length) return "";
      const names = this.docs
        .filter((d) => this.selection.includes(d.id))
        .map((d) => {
          const t = d.title || d.filename || "";
          return t.length > 16 ? t.slice(0, 16) + "…" : t;
        });
      if (names.length <= 2) return names.join("、");
      return `${names.slice(0, 2).join("、")} 等 ${names.length} 篇`;
    },
    selectedDocTitles() {
      return this.docs
        .filter((d) => this.selection.includes(d.id))
        .map((d) => d.title || d.filename)
        .join(" / ");
    },
    chatPlaceholder() {
      if (this.selection.length >= 2) {
        return `对比已选 ${this.selection.length} 篇文献…`;
      }
      if (this.scope === "all") {
        return this.docs.length ? `问全库 ${this.docs.length} 篇文献…` : "问全部文献…";
      }
      if (this.activeDoc) {
        const raw = this.activeDoc.title || this.activeDoc.filename || "";
        const short = raw.length > 10 ? raw.slice(0, 10) + "…" : raw;
        return `问《${short}》…`;
      }
      return "问点什么…（Enter 发送）";
    },
    pageUrl() {
      return this.pageUrlFor(this.page);
    },
    /// 连续滚动要一次列出全部页码：渲染成 1..pageCount 的占位框，图片按需加载。
    pageList() {
      const n = Math.max(1, this.pageCount || 1);
      return Array.from({ length: n }, (_, i) => i + 1);
    },
    enHtml() {
      return mdToHtml(this.en.text || "");
    },
    zhHtml() {
      return mdToHtml(this.zh.markdown || "");
    },
    topoFmts() { return TOPO_FMTS; },
    topoCode() {
      const t = this.wv.topology;
      return t && t.formats && t.formats[this.wv.tFmt] ? t.formats[this.wv.tFmt].code : "";
    },
    chartFmts() { return CHART_FMTS[this.wv.cKind] || CHART_FMTS.bar; },
    chartFmtLabel() {
      const f = this.chartFmts.find((x) => x.k === this.wv.cFmt);
      return f ? f.label : "图表代码";
    },
    // 代码区标题必须描述"页面上这份结果"，而不是当前下拉框：
    // 切换类型/格式后旧结果还在，用下拉值当标题会出现"标题 Mermaid、正文 TikZ"的错位。
    chartResultLabel() {
      const c = this.wv.chart;
      if (!c) return "图表代码";
      const kind = { bar: "柱状", line: "折线", radar: "雷达", table: "表格" }[c.kind] || c.kind;
      const f = (CHART_FMTS[c.kind] || []).find((x) => x.k === c.format);
      return `${kind} · ${f ? f.label : c.format}`;
    },
    filteredWriteHistory() {
      if (this.wrHistFilter === "all") return this.wrHistory;
      return this.wrHistory.filter((x) => x.kind === this.wrHistFilter);
    },
    filteredDocs() {
      const q = (this.docQuery || "").trim().toLowerCase();
      if (!q) return this.docs;
      return this.docs.filter((d) => {
        const hay = `${d.title || ""} ${d.filename || ""} ${d.authors || ""}`.toLowerCase();
        return hay.includes(q);
      });
    },
    filteredMultiDocs() {
      const q = (this.multiDocQuery || "").trim().toLowerCase();
      if (!q) return this.docs;
      return this.docs.filter((d) => `${d.title || ""} ${d.filename || ""}`.toLowerCase().includes(q));
    },
    filteredDocMgrItems() {
      const q = (this.docMgr.query || "").trim().toLowerCase();
      if (!q) return this.docs;
      return this.docs.filter((d) => `${d.title || ""} ${d.filename || ""}`.toLowerCase().includes(q));
    },
    activeDocLabel() {
      const d = this.activeDoc;
      if (!d) return "";
      const raw = (d.title || "").trim();
      if (raw) return raw;
      return String(d.filename || "").replace(/^[0-9a-f]{6,12}_/i, "");
    },
    filteredChatRooms() {
      const f = this.chat.filter || "all";
      if (f === "all") return this.chat.rooms || [];
      return (this.chat.rooms || []).filter((r) => r.kind === f);
    },
    annGroupRooms() {
      return (this.chat.rooms || []).filter((r) => r.kind === "group");
    },
    annFilteredItems() {
      let list = this.ann.items || [];
      const sc = this.ann.scope || "all";
      const myUid = this.auth && this.auth.user ? this.auth.user.id : "";
      if (sc === "page") list = list.filter((x) => Number(x.page) === Number(this.page || 1));
      else if (sc === "mine" && myUid) list = list.filter((x) => x.user_id === myUid);
      else if (sc === "group") list = list.filter((x) => x.visibility === "group");
      else if (sc === "open") list = list.filter((x) => (x.status || "open") !== "resolved");
      if (sc === "group" && this.ann.filterRoomId) {
        list = list.filter((x) => x.room_id === this.ann.filterRoomId);
      }
      if (this.ann.filterTag) {
        list = list.filter((x) => (x.tag || "note") === this.ann.filterTag);
      }
      const q = (this.ann.query || "").trim().toLowerCase();
      if (q) {
        list = list.filter((x) => {
          const hay = `${x.quote || ""} ${x.note || ""} ${x.author || ""} ${x.room_name || ""}`.toLowerCase();
          if (hay.includes(q)) return true;
          return (x.replies || []).some((rp) => `${rp.note || ""} ${rp.author || ""}`.toLowerCase().includes(q));
        });
      }
      return list;
    },
    annByPage() {
      const map = {};
      const items = this.ann.items || [];
      for (const a of items) {
        const pg = Number(a.page || 1);
        if (!map[pg]) map[pg] = [];
        map[pg].push(a);
      }
      // 为每页计算侧边图钉垂直坐标（带防重叠推挤），并保留原位 rects
      Object.keys(map).forEach((pg) => {
        const arr = map[pg].slice().sort((a, b) => {
          const ay = (a.rects && a.rects.length) ? a.rects[0][1] : 0.03;
          const by = (b.rects && b.rects.length) ? b.rects[0][1] : 0.03;
          return ay - by;
        });
        let lastTop = -0.05;
        map[pg] = arr.map((a) => {
          const hasRects = Array.isArray(a.rects) && a.rects.length > 0;
          let pinY = hasRects ? a.rects[0][1] : Math.max(0.035, lastTop + 0.042);
          if (pinY - lastTop < 0.038) pinY = lastTop + 0.038;
          pinY = Math.min(0.94, Math.max(0.02, pinY));
          lastTop = pinY;
          return { ...a, _pinTopPct: (pinY * 100).toFixed(2) + "%" };
        });
      });
      return map;
    },
    activeChatRoom() {
      return (this.chat.rooms || []).find((r) => r.id === this.chat.activeRoomId) || null;
    },
    filteredChatMessages() {
      const f = this.chat.msgFilter || "all";
      const q = (this.chat.searchQuery || "").trim().toLowerCase();
      let list = this.chat.messages || [];
      if (f === "qa") list = list.filter((m) => m.msg_type === "qa_card");
      else if (f === "write") list = list.filter((m) => ["outline_card", "topology_card", "chart_card", "translate_card"].includes(m.msg_type));
      else if (f === "annotation") list = list.filter((m) => m.msg_type === "annotation_card");
      if (q) {
        list = list.filter((m) => {
          const p = m.payload || {};
          const hay = [
            m.content || "",
            p.question || "",
            p.answer || "",
            p.title || "",
            p.summary || "",
            p.quote || "",
            p.note || "",
            (m.sender && m.sender.nickname) || "",
          ].join(" ").toLowerCase();
          return hay.includes(q);
        });
      }
      return list;
    },
    roomCollectedDocs() {
      const seen = new Map();
      for (const m of (this.chat.messages || [])) {
        if (m.msg_type !== "qa_card" || !m.payload || !Array.isArray(m.payload.docs)) continue;
        for (const d of m.payload.docs) {
          if (!d || !d.id) continue;
          const cur = seen.get(d.id);
          if (cur) {
            cur.count += 1;
          } else {
            seen.set(d.id, {
              id: d.id,
              title: d.title || d.filename || d.id,
              filename: d.filename || "",
              download_url: d.download_url || `/api/documents/${d.id}/download`,
              count: 1,
            });
          }
        }
      }
      return Array.from(seen.values());
    },
    filteredMentionMembers() {
      const rm = this.activeChatRoom;
      if (!rm || rm.kind !== "group") return [];
      const meId = this.auth.user && this.auth.user.id;
      const q = (this.chat.mentionQuery || "").toLowerCase();
      const map = new Map();
      for (const m of (rm.members || [])) {
        if (m && m.id) map.set(m.id, m);
      }
      for (const m of (this.chat.members || [])) {
        const key = m && (m.id || m.user_id);
        if (key && !map.has(key)) map.set(key, { ...m, id: key });
      }
      return Array.from(map.values()).filter((m) => {
        if (m.id === meId) return false;
        if (!q) return true;
        return ((m.nickname || m.display_name || m.username || "") + " " + (m.research_id || "")).toLowerCase().includes(q);
      });
    },
  },
  mounted() {
    // 冷启动预热：云平台上服务空闲会休眠，唤醒后第一个请求要多等 20–40 秒。
    // 页面一打开就静默打一次，等用户读完标题点"发送"时后端已经是热的。
    // 不 await、不提示、失败也不打扰（本机跑时它就是一次 200ms 的自我检查）。
    const warmTimer = setTimeout(() => { this.warmHint = true; }, 3000);
    fetch("/api/warm")
      .catch(() => {})
      .finally(() => { clearTimeout(warmTimer); this.warmHint = false; });

    // 「快速 / 深思」默认深思（要看得到推理），不再跟随后端的 LLM_THINKING 覆盖：
    // 那个开关控制的是"默认要不要思维链"，是给批处理/脚本用的；界面上的默认值
    // 要服从"评委打开就能看到思考过程"这个目标。用户点了就只对本次生效，
    // 不写 localStorage——否则上次为某道题开了深思，下次所有问题都变慢。
    fetch("/api/system/info").catch(() => {});

    // Mermaid 用 startOnLoad:false —— 让它在切换 tab / 点生成时按需渲染，
    // 否则页面一进来就去扫全站 DOM，白白多一次布局。
    // Mermaid 现在按需加载（见 ensureMermaid），这里不再初始化；
    // 初始化动作跟着首次加载一起做，避免进来就扫全站 DOM。
    // 悬停翻译是"高频花钱"的功能，偏好必须跨会话记住：
    // 否则每次刷新都回到关闭，用户每次都要重新打开
    try {
      this.hover.on = localStorage.getItem("sciagent.hoverTrans") === "1";
    } catch (e) {
      this.hover.on = false;
    }
    this.initAuth().then(() => {
      if (this.auth.user) {
        this.loadInfo();
        this.loadDocs();
      }
    });
    this.restoreZooms();
    this.restoreWriteWorkspace();
    this.restoreChatState();
    window.addEventListener("beforeunload", () => {
      try { this.saveWriteSessions(); } catch (_) {}
    });
    // 回答正文内 [pN ▸] 锚点徽标悬停预览原句（类似 Perplexity / NotebookLM 体验）
    document.addEventListener("mouseover", (e) => {
      const el = e.target && e.target.closest ? e.target.closest(".anchor") : null;
      if (!el) return;
      const page = Number(el.dataset.page);
      const bbox = String(el.dataset.bbox || "").split(",").map(Number);
      const ev = this.evidenceAt(page, bbox);
      if (!ev) return;
      const r = el.getBoundingClientRect();
      const W = 320;
      let left = r.left;
      if (left + W > window.innerWidth - 12) left = Math.max(12, window.innerWidth - W - 12);
      const top = r.top > 150 ? Math.max(12, r.top - 118) : r.bottom + 8;
      this.anchorPop = {
        visible: true,
        page,
        docName: ev.doc_name || "当前文献",
        text: (ev.focus && ev.focus[0]) || (ev.text || "").slice(0, 180),
        style: { left: left + "px", top: top + "px" },
      };
    });
    document.addEventListener("mouseout", (e) => {
      const el = e.target && e.target.closest ? e.target.closest(".anchor") : null;
      if (el) this.anchorPop.visible = false;
    });
    document.addEventListener("click", async (e) => {
      const wc = e.target.closest(".wcite");
      if (wc) {
        const idx = Number(wc.dataset.i);
        const ref = ((this.wr.result && this.wr.result.references) || [])
          .find((r) => r.index === idx);
        if (ref && ref.doc_id) {
          // 写作页正文的 [n] 点下去就是"去读原文"：直接切阅读器并打开该文献。
          // 不能要求用户先手动点"阅读"——对照/图谱视图下也没有 .write-ref 可滚。
          const d = this.docs.find((x) => x.id === ref.doc_id);
          this.centerView = "reader";
          if (d) await this.openDoc(d);
          else this.onViewChange("reader");
          return;
        }
        this.jumpToRef(idx);
        return;
      }
      const el = e.target.closest(".anchor");
      if (!el) return;
      // 锚点常点在写作/对照/图谱视图里：先切回阅读器并等 DOM 挂载，
      // 否则 jump() 找不到阅读器节点，表现就是"点了没反应"。
      if (this.centerView !== "reader") {
        this.centerView = "reader";
        this.onViewChange("reader");
        await this.$nextTick();
      }
      const [x0, y0, x1, y1] = el.dataset.bbox.split(",").map(Number);
      const page = Number(el.dataset.page);
      const bbox = [x0, y0, x1, y1];
      // 锚点字符串里只有页码和坐标，没有文献 id。原先直接用「当前打开的文献」，
      // 于是点 Transformer 论文的 p7 ▸ 会跳到正在读的 ViT 第 7 页同一块坐标上——
      // 高亮跑到完全无关的段落，用户截图反馈的"高亮明显错了"就是这个。
      const ev = this.evidenceAt(page, bbox);
      this.jump({
        page,
        bbox,
        doc_id: ev ? ev.doc_id : this.activeDocId,
        text: ev ? ev.text : "",
        focus: ev ? ev.focus : null,
      });
    });
    // 点空白处收起划词翻译浮层（浮层自身点击不冒泡到这里）
    document.addEventListener("mousedown", (e) => {
      if (this.sel.visible && !e.target.closest(".sel-pop")) this.sel.visible = false;
      if (this.citePop.visible && !e.target.closest(".cite-pop") && !e.target.closest(".tw.cite")) {
        this.citePop.visible = false;
      }
    });
    // 图谱在容器尺寸变化后必须重算布局，否则窗口一缩节点就叠在左上角
    window.addEventListener("resize", () => {
      this._resizeCanvases();
    });
    // Ctrl/⌘ + / - / 0：只影响页图缩放。输入框里打字不拦截，
    // 否则在问题框里按 Ctrl+减号会被当成缩放，输入法符号打不出来。
    document.addEventListener("keydown", (e) => {
      if (!(e.ctrlKey || e.metaKey) || this.centerView !== "reader") return;
      const tag = (e.target && e.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || (e.target && e.target.isContentEditable)) return;
      if (e.key === "=" || e.key === "+") { e.preventDefault(); this.zoomBy(1); }
      else if (e.key === "-" || e.key === "_") { e.preventDefault(); this.zoomBy(-1); }
      else if (e.key === "0") { e.preventDefault(); this.setZoom(100); }
    });
  },
  methods: {
    // mdToHtml 是模块级函数，模板里访问不到实例外的东西，必须挂到 methods 上
    mdToHtml,

    async loadInfo() {
      const r = await fetch("/api/system/info").then((x) => x.json());
      this.info = r;
      this.offlineMode = r.mode === "offline";
      this.offlineInfo = r.offline || {};
      this.offlineExpose = r.expose_offline === true;
      if (r.local) {
        if (r.local.url) this.localCfg.baseUrl = r.local.url;
        if (r.local.model) this.localCfg.model = r.local.model;
      }
      if (this.offlineMode || (r && r.llm && r.llm.route === "local")) {
        this.askRoute = "local";
        this.localOfflineUi = true;
      }
      if (this.askRoute === "local" && !this.localOfflineUi && this.info.local && !this.info.local.available) {
        this.askRoute = "cloud";
      }
    },
    /* ---------------- 整篇中译英（官方 1.6.4） ---------------- */

    openEn() {
      this.en.visible = true;
      if (!this.activeDoc) return;
      // 已经生成过就直接展示，没有才开始跑——重复点不该再烧一次模型额度
      if (this.en.docId === this.activeDoc.id && this.en.chars) return;
      this.checkEnStatus(true);
    },

    async checkEnStatus(autoStart) {
      const doc = this.activeDoc;
      if (!doc) return;
      this.en.docId = doc.id;
      this.en.docTitle = doc.title || doc.filename;
      try {
        const s = await fetch(`/api/documents/${doc.id}/translate-en`).then((x) => x.json());
        this.applyEn(s);
        if (s.running) this.pollEn(doc.id);
        else if (!s.chars && autoStart) this.startEn();
      } catch (e) {
        this.en.error = "读取英文版状态失败";
      }
    },

    applyEn(s) {
      this.en.running = !!s.running;
      this.en.done = s.done || 0;
      this.en.total = s.total || 0;
      this.en.error = s.error || "";
      this.en.chars = s.chars || 0;
      this.en.ms = s.ms || 0;
      this.en.segments = s.segments || 0;
      this.en.skipped = s.skipped || 0;
      if (s.preview) this.en.text = s.preview;
    },

    async startEn() {
      const doc = this.activeDoc;
      if (!doc || this.en.running) return;
      this.en.visible = true;
      this.en.docId = doc.id;
      this.en.docTitle = doc.title || doc.filename;
      this.en.error = "";
      this.en.text = "";
      this.en.chars = 0;
      try {
        const r = await fetch(`/api/documents/${doc.id}/translate-en`, { method: "POST" }).then((x) => x.json());
        this.applyEn(r);
        this.pollEn(doc.id);
      } catch (e) {
        this.en.error = "启动译英失败，请检查服务";
      }
    },

    pollEn(docId) {
      clearInterval(this.en.timer);
      const tick = async () => {
        try {
          const s = await fetch(`/api/documents/${docId}/translate-en`).then((x) => x.json());
          this.applyEn(s);
          if (!s.running) {
            clearInterval(this.en.timer);
            this.en.timer = null;
            if (s.error) ElementPlus.ElMessage.error(s.error);
            else if (s.chars) ElementPlus.ElMessage.success(`英文版已生成（${s.chars} 字符）`);
          }
        } catch (e) {
          /* 轮询抖动不打断，下一轮再取 */
        }
      };
      tick();
      this.en.timer = setInterval(tick, 1500);
    },

    downloadEn() {
      if (!this.en.docId) return;
      window.open(`/api/documents/${this.en.docId}/translate-en.md`, "_blank", "noopener");
    },

    /* ---------------- 论文发现与推荐（官方 1.4） ---------------- */

    openDiscover(tab) {
      if (this.localOfflineUi || this.askRoute === "local") {
        this.alertLocalUnavailable("arXiv 论文发现与推荐");
        return;
      }
      this.disc.visible = true;
      if (tab) this.disc.tab = tab;
      this.onDiscTab(this.disc.tab);
    },

    onDiscTab(name) {
      // 切到哪个 tab 才去拉哪个 tab 的数据：推荐要调模型（3 秒），不该在打开抽屉时就烧掉
      if (name === "refs" && this.activeDoc && !this.disc.refItems.length) this.loadRefs();
      if (name === "rec" && !this.disc.recItems.length) this.loadRec();
    },

    async doSearch() {
      const q = (this.disc.q || "").trim();
      if (!q || this.disc.searching) return;
      this.disc.searching = true;
      try {
        const r = await fetch(`/api/discover/search?q=${encodeURIComponent(q)}&max=8`).then((x) => x.json());
        this.disc.results = r.items || [];
        this.disc.searchMs = r.ms || 0;
        // 后端现在会区分"没搜到"和"arXiv 挂了"：后者必须说出来，
        // 否则用户盯着空列表会去改关键词，而真正该做的是等一会儿再试。
        if (r.ok === false && r.error) {
          ElementPlus.ElMessage.warning(r.error);
        } else if (r.note && !this.disc.results.length) {
          ElementPlus.ElMessage.info(r.note);
        }
      } catch (e) {
        ElementPlus.ElMessage.error("arXiv 检索失败，检查网络后重试");
      } finally {
        this.disc.searching = false;
        this.disc.searched = true;
      }
    },

    async importPaper(it) {
      if (this.disc.importing) return;
      this.disc.importing = it.arxiv_id;
      try {
        const r = await fetch("/api/discover/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ arxiv_id: it.arxiv_id, title: it.title || "" }),
        }).then((x) => x.json());
        if (r.ok) {
          ElementPlus.ElMessage.success(`已入库：${r.title || it.title}（${r.chunks || 0} 段）`);
          it.in_library = true;
          it.doc_id = r.doc_id || "";
          await this.loadDocs();
        } else if (r.stage === "exists") {
          ElementPlus.ElMessage.info(r.message || "库里已有这篇");
          it.in_library = true;
          it.doc_id = r.doc_id || "";
        } else if (r.stage === "duplicate") {
          // 库里有同族版本：不硬塞，让用户去左栏按版本处理
          ElementPlus.ElMessage.warning(r.message || "库中已有相近版本");
        } else {
          ElementPlus.ElMessage.error(r.error || r.message || "下载入库失败");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("下载失败，检查网络后重试");
      } finally {
        this.disc.importing = "";
      }
    },

    async openFromDisc(it) {
      this.disc.visible = false;
      let d = this.docs.find((x) => x.id === it.doc_id);
      if (!d && it.doc_id) {
        try {
          await fetch(`/api/documents/${encodeURIComponent(it.doc_id)}/save-to-library`, { method: "POST" });
        } catch (_) {}
        await this.loadDocs();
        d = this.docs.find((x) => x.id === it.doc_id);
      }
      if (d) this.openDoc(d);
      else await this.loadDocs();
    },

    openArxiv(url) {
      if (url) window.open(url, "_blank", "noopener");
    },

    async loadRefs() {
      if (!this.activeDoc || this.disc.refLoading) return;
      this.disc.refLoading = true;
      try {
        const r = await fetch(`/api/discover/references?doc_id=${this.activeDoc.id}&limit=8`).then((x) => x.json());
        this.disc.refItems = r.items || [];
        this.disc.refTotal = r.total_refs || 0;
        this.disc.refMatched = r.matched || 0;
        // 默认勾上能下的前 5 条：多数人点开就是想"补齐"，不该让他逐个勾
        this.disc.refSelected = (r.items || [])
          .filter((i) => i.arxiv_id && !i.in_library)
          .slice(0, 5)
          .map((i) => i.arxiv_id);
      } catch (e) {
        ElementPlus.ElMessage.error("参考文献分析失败，稍后重试");
      } finally {
        this.disc.refLoading = false;
      }
    },

    toggleRef(it) {
      if (!it.arxiv_id || it.in_library) return;
      const i = this.disc.refSelected.indexOf(it.arxiv_id);
      if (i >= 0) this.disc.refSelected.splice(i, 1);
      else this.disc.refSelected.push(it.arxiv_id);
    },

    async importRefs() {
      if (!this.disc.refSelected.length || this.disc.job) return;
      const titles = {};
      for (const it of this.disc.refItems) if (it.arxiv_id) titles[it.arxiv_id] = it.title || "";
      try {
        const r = await fetch("/api/discover/references/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ arxiv_ids: this.disc.refSelected, titles }),
        }).then((x) => x.json());
        if (!r.ok) {
          ElementPlus.ElMessage.error(r.detail || "任务创建失败");
          return;
        }
        this.disc.job = { total: r.total, done: 0, ok: 0, failed: 0, current: "", items: [], state: "running" };
        this.pollJob(r.job_id);
      } catch (e) {
        ElementPlus.ElMessage.error("批量下载启动失败");
      }
    },

    pollJob(jobId) {
      clearInterval(this.disc.jobTimer);
      this.disc.jobTimer = setInterval(async () => {
        try {
          const s = await fetch(`/api/discover/jobs/${jobId}`).then((x) => x.json());
          this.disc.job = { ...this.disc.job, ...s };
          if (s.state === "done") {
            clearInterval(this.disc.jobTimer);
            this.disc.jobTimer = null;
            ElementPlus.ElMessage.success(`补全完成：成功 ${s.ok} 篇，失败 ${s.failed} 篇`);
            await this.loadDocs();
            await this.loadRefs();
          }
        } catch (e) {
          /* 轮询失败不打断：下一轮再试，用户看到的是进度停住而不是报错弹窗 */
        }
      }, 1500);
    },

    async loadWatchStatus() {
      try {
        const r = await fetch("/api/discover/watch").then((x) => x.json());
        if (r && typeof r === "object") this.disc.watch = r;
      } catch (_) {}
    },

    async runWatchScan() {
      if (this.disc.watchRunning) return;
      this.disc.watchRunning = true;
      try {
        const r = await fetch("/api/discover/watch/run", { method: "POST" }).then((x) => x.json());
        if (r && r.status) this.disc.watch = r.status;
        if (r && r.ok) {
          ElementPlus.ElMessage.success(`arXiv 追踪扫描完成：发现 ${(r.items || []).length} 篇新论文`);
          if ((r.items || []).length) this.loadRec();
        } else {
          ElementPlus.ElMessage.warning((r && r.error) || "扫描冷却中，请稍后再试");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("追踪扫描请求失败");
      } finally {
        this.disc.watchRunning = false;
      }
    },

    async loadRec() {
      if (this.disc.recLoading) return;
      this.disc.recLoading = true;
      this.disc.recNote = "";
      this.loadWatchStatus();
      try {
        // 不传 doc_id：以「当前打开的那篇」作种子会把主题收窄到单篇（BERT 种子实测 12 条候选
        // 过完关键词/领域/语义三道闸只剩 1 条），三档时间窗都只剩零星结果。
        // 全库兴趣画像 + 多用户 User-CF 才是「新论文推荐」该有的语义。
        const uid = encodeURIComponent(this.disc.userId || "default");
        const q = `limit=6&days=${this.disc.recDays}&user_id=${uid}`;
        const r = await fetch(`/api/discover/recommend?${q}`).then((x) => x.json());
        this.disc.recItems = r.items || [];
        this.disc.recTopics = r.topics || [];
        this.disc.cfActive = !!r.cf_active;
        this.disc.recNote = r.note || r.error || "";
      } catch (e) {
        this.disc.recNote = "推荐加载失败，检查网络后重试";
      } finally {
        this.disc.recLoading = false;
      }
    },

    async sendFeedback(it, action) {
      try {
        await fetch("/api/discover/feedback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            arxiv_id: it.arxiv_id,
            action,
            reason: it.reason || "",
            user_id: this.disc.userId || "default",
          }),
        });
        if (action === "like") {
          it.liked = true;
          ElementPlus.ElMessage.success("已标记为有用，下次推荐将优先相似方向");
        } else {
          this.disc.recItems = this.disc.recItems.filter((x) => x.arxiv_id !== it.arxiv_id);
          ElementPlus.ElMessage.info("已隐藏该论文，后续将减少同类推荐");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("反馈提交失败");
      }
    },

    async loadDocs() {
      const r = await fetch("/api/documents").then((x) => x.json());
      this.docs = (r.documents || []).map((d) => ({ ...d, _sel: this.selection.includes(d.id) }));
      // 顶栏的「文献 N / 片段 N」原先只等 /api/system/info。那个接口要探一次本地
      // Ollama（装了但没启动的机器上实测 2.1 s），于是左边列表已经列出 36 篇、
      // 顶栏还写着「文献 0 / 片段 0」——截图里就是这个样子。
      // 列表本身就带每篇的片段数，先加总填上；system/info 回来后仍以它的权威值为准。
      if (this.docs.length) {
        const prev = this.info || {};
        this.info = {
          ...prev,
          counts: {
            ...(prev.counts || {}),
            documents: this.docs.length,
            chunks: this.docs.reduce((s, d) => s + (d.chunks || 0), 0),
          },
        };
      }
      if (!this.activeDoc && this.docs.length) {
        await this.openDoc(this.docs[0]);
        // 手机版首屏停在「问答」：手机上打开就该能直接提问，而不是先看到一页 PDF。
        // 桌面端三栏并排，这个值不参与布局。
        this.mobilePane = "qa";
        // 深链：#bi 直接进对照视图，评审可以收藏链接直接演示
        if (location.hash === "#bi") {
          this.centerView = "bilingual";
          this.loadBi(true);
        }
      }
    },
    syncSelection() {
      const prev = this.selection.length;
      this.selection = this.docs.filter((d) => d._sel).map((d) => d.id);
      if (this.selection.length >= 2) this.scope = "multi";
      this._notifySelectionChange(prev, this.selection.length);
    },

    openDocMgr() {
      this.docMgr.query = "";
      this.docMgr.visible = true;
    },

    toggleSelectAll() {
      if (!this.docs.length) return;
      const prev = this.selection.length;
      const all = this.selection.length === this.docs.length;
      this.docs.forEach((d) => { d._sel = !all; });
      this.selection = all ? [] : this.docs.map((d) => d.id);
      this._notifySelectionChange(prev, this.selection.length);
    },

    clearSelection() {
      const prev = this.selection.length;
      this.docs.forEach((d) => { d._sel = false; });
      this.selection = [];
      this._notifySelectionChange(prev, 0);
    },

    _notifySelectionChange(prevLen, nextLen) {
      if (nextLen >= 2) {
        this.pushSystemNotice("selection", `已锁定勾选的 ${nextLen} 篇文献用于对比检索`);
      } else if (prevLen >= 2 && nextLen < 2) {
        const curName = this.scope === "all"
          ? `全部文献（${this.docs.length} 篇）`
          : (this.activeDoc ? `当前文献《${(this.activeDoc.title || this.activeDoc.filename || "").slice(0, 22)}》` : "当前文献");
        this.pushSystemNotice("selection", `已取消多文献锁定，恢复为「${curName}」`);
      }
    },

    pushSystemNotice(kind, text) {
      if (!text || !this.messages.length) return;
      const last = this.messages[this.messages.length - 1];
      if (last && last.role === "system" && last.kind === kind) {
        last.text = text;
      } else {
        this.messages.push(reactive({
          id: ++this.msgSeq,
          role: "system",
          kind,
          text,
        }));
      }
      this.saveChatState();
      this.scrollChat();
    },

    onScopeChange(val) {
      if (val === "all") {
        this.multiDocPop = false;
        const msg = `已切换检索范围：全部文献（共 ${this.docs.length} 篇），支持跨论文对比`;
        if (this.messages.length) this.pushSystemNotice("scope", msg);
        else ElementPlus.ElMessage.info({ message: msg, duration: 2000 });
      } else if (val === "multi") {
        if (!this.selection.length) {
          this.$nextTick(() => { this.multiDocPop = true; });
        }
        const msg = this.selection.length
          ? `已切换检索范围：多选文献（已选 ${this.selection.length} 篇）`
          : "已切换至多选文献，请在下方勾选要检索的论文";
        if (this.messages.length) this.pushSystemNotice("scope", msg);
        else ElementPlus.ElMessage.info({ message: msg, duration: 2000 });
      } else {
        this.multiDocPop = false;
        const raw = this.activeDoc ? (this.activeDoc.title || this.activeDoc.filename || "") : "当前文献";
        const short = raw.length > 26 ? raw.slice(0, 26) + "…" : raw;
        const msg = `已切换检索范围：当前文献《${short}》`;
        if (this.messages.length) this.pushSystemNotice("scope", msg);
        else ElementPlus.ElMessage.info({ message: msg, duration: 2000 });
      }
    },

    onBiSyncChange(v) {
      ElementPlus.ElMessage.info({
        message: v ? "双栏联动已开启：滚动任意一栏将自动对齐" : "双栏联动已关闭：可独立滚动原文与译文",
        duration: 1800,
      });
    },

    /// 批量删除选中项。走 /batch-delete 一次收口，失败项单独报。
    async removeSelected() {
      const ids = [...this.selection];
      if (!ids.length || this.batchDeleting) return;
      const picked = this.docs.filter((d) => ids.includes(d.id));
      const names = picked.slice(0, 3).map((d) => d.title || d.filename).join("、");
      const more = picked.length > 3 ? ` 等 ${picked.length} 篇` : "";
      // 全选删除等于清空语料，这种操作必须在确认框里说清后果，
      // 否则回车一按，问答就再没有可检索的东西了
      const warn = ids.length === this.docs.length && this.docs.length > 1
        ? `这是文献库里的全部 ${this.docs.length} 篇，删完就没有可检索的语料了。\n\n`
        : "";
      try {
        await ElementPlus.ElMessageBox.confirm(
          `${warn}将把 ${ids.length} 篇移入回收站：\n${names}${more}\n\n源文件保留，可在左栏「回收」里恢复。`,
          `删除 ${ids.length} 篇文献`,
          { type: "warning", confirmButtonText: "移入回收站", cancelButtonText: "取消" }
        );
      } catch (e) {
        return;
      }

      this.batchDeleting = true;
      try {
        const r = await fetch("/api/documents/batch-delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids, reason: "ui_batch_delete" }),
        }).then((x) => x.json());
        if (!r.ok) {
          ElementPlus.ElMessage.error(r.detail || "批量删除失败");
          return;
        }
        ElementPlus.ElMessage.success(r.message || `已移入回收站 ${r.deleted} 篇`);
        if ((r.failed || []).length) {
          ElementPlus.ElMessage.warning(`${r.failed.length} 篇没能删除，列表里仍然保留`);
        }
        // 正在读的那篇被删了：清干净，否则阅读器停在一个已不存在的文档上
        if (this.activeDoc && ids.includes(this.activeDoc.id)) {
          this.activeDoc = null;
          this.highlights = [];
          this.tl = { ...this.tl, words: [], sents: [], loaded: false };
        }
        this.selection = [];
        await this.loadDocs();
        this.loadInfo();
      } catch (e) {
        ElementPlus.ElMessage.error("批量删除失败：" + e);
      } finally {
        this.batchDeleting = false;
      }
    },

    doUpload(opt) {
      // 批量多选 PDF 时按顺序串行上传，避免同时并发撞后端解析锁 (HTTP 429) 和 Embedding 限流
      this.upQueue += 1;
      const runOne = async () => {
        const fd = new FormData();
        fd.append("file", opt.file);
        try {
          const resp = await fetch("/api/documents/upload", { method: "POST", body: fd });
          const r = await resp.json().catch(() => ({}));
          if (!resp.ok) {
            throw new Error(r.detail || r.error || `HTTP ${resp.status}`);
          }
          if (r.stage === "duplicate") {
            this.dup = { visible: true, message: r.message, items: r.duplicates || [], pendingId: r.pending_id };
            return;
          }
          if (!r.ok) {
            ElementPlus.ElMessage.error(r.detail || r.error || "上传失败");
            return;
          }
          if (r.reused) {
            ElementPlus.ElMessage.success(`已秒速加入文献库：${(r.doc && r.doc.title) || opt.file.name}`);
          } else {
            ElementPlus.ElMessage.success(`入库成功：切成 ${r.chunks || 0} 段原文，用时 ${r.elapsed_ms || 0}ms`);
          }
          this.loadDocs();
          this.loadInfo();
        } catch (e) {
          ElementPlus.ElMessage.error(`上传失败：${(e && e.message) || e}`);
        } finally {
          this.upQueue = Math.max(0, this.upQueue - 1);
        }
      };
      this._uploadChain = (this._uploadChain || Promise.resolve()).then(runOne, runOne);
      return this._uploadChain;
    },

    async resolveDup(action) {
      const target = this.dup.items.length ? this.dup.items[0].doc_id : null;
      const resp = await fetch("/api/documents/resolve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pending_id: this.dup.pendingId, action, target_doc_id: target }),
      });
      const r = await resp.json().catch(() => ({}));
      this.dup.visible = false;
      if (resp.ok && r.ok) {
        ElementPlus.ElMessage.success(r.message || "已处理");
        this.loadDocs();
      } else {
        ElementPlus.ElMessage.error(r.detail || r.error || "处理失败");
      }
    },

    async rescan() {
      this.rescanning = true;
      const askedAt = Math.floor(Date.now() / 1000);
      const r = await fetch("/api/library/rescan", { method: "POST" }).then((x) => x.json());
      ElementPlus.ElMessage.info(r.message || "已开始导入");
      // 后台任务，轮询几次让用户看到增长；跑完后把"入库 N 篇"和
      // "判重跳过 M 篇"一起报出来——只显示磁盘上的 39 篇而库里是 36 篇，
      // 用户会以为导入丢了论文。
      let n = 0;
      const timer = setInterval(async () => {
        await this.loadDocs();
        await this.loadInfo();
        try {
          const st = await fetch("/api/library/rescan/last").then((x) => x.json());
          if (st && st.total && (st.at || 0) >= askedAt - 1) {
            clearInterval(timer);
            this.rescanning = false;
            let msg = `导入完成：入库 ${st.ok} 篇`;
            if (st.dup) msg += `，判重跳过 ${st.dup} 篇`;
            if (st.failed) msg += `，失败 ${st.failed} 篇`;
            ElementPlus.ElMessage[st.failed ? "warning" : "success"](msg);
            const dups = st.duplicates || [];
            if (dups.length) {
              // 判重是正确行为，但必须说清"跟谁重复"，否则等于没解释
              console.info("判重跳过：", dups.map((d) => `${d.file} ≈ ${d.same_as}`).join("；"));
            }
            return;
          }
        } catch (e) { /* 还没跑完就继续轮询 */ }
        if (++n > 40) { clearInterval(timer); this.rescanning = false; }
      }, 3000);
    },

    /// 手机版切栏。切到问答时顺手滚到最新一条：否则从阅读器点引用回来，
    /// 看到的是上一次提问的开头，还以为没跳过来。
    goMobile(pane) {
      this.mobilePane = pane;
      if (pane === "qa") {
        this.$nextTick(() => {
          const el = this.$refs.chatList;
          if (el) el.scrollTop = el.scrollHeight;
        });
      }
    },

    async openDoc(d) {
      const prevDocId = this.activeDoc ? this.activeDoc.id : "";
      const prevScope = this.scope;
      this.activeDoc = d;
      this.mobilePane = "reader";   // 手机上点文献名 = 想看这篇，直接切过去
      this.scope = "doc";
      if (prevDocId && prevDocId !== d.id && this.messages.length && this.selection.length < 2) {
        const raw = d.title || d.filename || "";
        const short = raw.length > 26 ? raw.slice(0, 26) + "…" : raw;
        const suffix = prevScope === "all" ? "（检索范围已切回当前文献）" : "";
        this.pushSystemNotice("doc", `已切换当前文献：《${short}》${suffix}`);
      }
      this.page = 1;
      this.pageCount = d.page_count || 1;
      this.highlights = [];
      this.refIndex = {};           // 先清空上一篇的条目，避免角标临时指错文献
      this.failedPages = {};
      this.bi.segs = [];
      this.bi.loaded = 0;
      this.loadAnnotations(d.id);
      this.bi.docId = d.id;
      this.sel.visible = false;
      this.citePop.visible = false;
      const [pages, secs] = await Promise.all([
        fetch(`/api/documents/${d.id}/pages`).then((x) => x.json()),
        fetch(`/api/documents/${d.id}/sections`).then((x) => x.json()),
      ]);
      this.pageSizes = {};
      (pages.pages || []).forEach((p) => (this.pageSizes[p.page] = p));
      this.sections = secs.sections || [];
      // 引用索引按整篇加载一次即可：正文角标 → References 条目的映射与页码无关
      await this.loadRefIndex(d.id);
      this.loadTextLayer();
      // 换文献要从第 1 页看起：连续滚动下滚动位置不会自己归零，不重置会停在上一次的页码
      this.$nextTick(() => {
        this._scrollLock = 0;
        this.measureStage();      // 阅读区宽度可能因章节树开关而变，重算页宽
        this.scrollToPage(1, false);
      });
      // 对照视图下切文献要立刻换成新文献的段落，否则会继续显示上一篇
      if (this.centerView === "bilingual") this.loadBi(true);
    },

    pageUrlFor(p) {
      if (!this.activeDoc) return "";
      // 放大后按档位提高渲染 dpi：130dpi 的页图在 180% 以上会明显发虚，
      // 但每档都换 URL 会让所有已加载页重下，所以只用三档，不逐像素跟随。
      // 原来这里拼的是 Date.now()：每次重算都换 URL，翻回上一页也要重新下载 70KB。
      // 改成只有点「重新加载」才变（imgNonce），其余交给服务端的 max-age 缓存。
      const dpi = this.zoom >= 175 ? 220 : this.zoom >= 140 ? 165 : 130;
      return `/api/documents/${this.activeDoc.id}/page/${p}.png?dpi=${dpi}&v=${this.imgNonce}`;
    },

    /// 占位框按该页真实宽高比撑开，宽度 = 阅读区可用宽度（铺满）。
    /// 只有"铺满宽度"一种档位：一页一屏那个档位按屏高反算宽度，正文会小到看不清。
    /// 再乘上 zoom 才是最终宽度。
    ///
    /// 宽度必须用像素算，不能交一个百分数给 CSS：
    /// 100% 会被容器的 maxWidth 钳住，而放大到 110% 时又不钳了，
    /// 结果"从 100% 调到 110%"会突然跳一大截（实测 768px → 990px）。
    /// 这里先用容器可用宽算出基准像素，再乘档位，缩放就是严格线性的。
    frameStyle(p) {
      const meta = this.pageSizes[p];
      const w = (meta && meta.width) || 612;
      const h = (meta && meta.height) || 792;
      const ratio = w / h;
      const avail = Math.max(240, (this.stageW || 860) - 24);   // 减掉 .page-stage 左右 padding
      // 100% 基准宽度上限 880px：收起侧栏进入宽屏后文档居中保持舒适阅读比例，不再突然撑满变巨大；
      // 需要更大字号时，工具条缩放（50%–300%）仍按线性倍率自由放大。
      const base = Math.min(avail, 880);
      const z = this.zoom / 100;
      return {
        aspectRatio: `${w} / ${h}`,
        width: `${Math.round(base * z)}px`,
        maxWidth: "none",       // 基准已经算过容器宽度，这里再钳就会让放大失效
      };
    },

    /// 缩放档位：手点一次走一格，避免 1% 一格点几十次
    zoomSteps() {
      return [50, 67, 75, 80, 90, 100, 110, 125, 150, 175, 200, 250, 300];
    },

    /// 量一次阅读区可用宽度。frameStyle 需要它把页宽算成像素，
    /// 否则只能靠 CSS 百分比，而百分比在"基准宽度"和"放大宽度"两种算法下不一致。
    measureStage() {
      const st = this.$refs.pageStage;
      const w = st ? st.clientWidth : 0;
      if (w && w !== this.stageW) {
        this.stageW = w;
        this.$nextTick(() => this.syncTextScale());
      }
    },

    zoomBy(dir) {
      const steps = this.zoomSteps();
      const i = steps.findIndex((s) => s >= this.zoom);
      const cur = i < 0 ? steps.length - 1 : (steps[i] === this.zoom ? i : Math.max(0, i - 1));
      const next = steps[Math.min(steps.length - 1, Math.max(0, cur + dir))];
      this.setZoom(next);
    },

    /// 换缩放时保持"正在看的那一页的同一位置"不动：
    /// 直接重排会让视口跳到别的段落，放大一下还要重新找刚才读到哪儿。
    setZoom(v) {
      const z = Math.max(50, Math.min(300, Math.round(v)));
      if (z === this.zoom) return;
      const stage = this.$refs.pageStage;
      let anchor = null;
      if (stage) {
        const top = stage.scrollTop + 4;
        const frames = stage.querySelectorAll(".page-frame");
        let el = null;
        for (const f of frames) {
          if (f.offsetTop <= top) el = f;
          else break;
        }
        if (el) anchor = { page: Number(el.dataset.page), ratio: (top - el.offsetTop) / Math.max(el.offsetHeight, 1) };
      }
      this.zoom = z;
      this.$nextTick(() => {
        const st = this.$refs.pageStage;
        if (st && anchor) {
          const f = st.querySelector(`.page-frame[data-page="${anchor.page}"]`);
          if (f) {
            this._scrollLock = Date.now() + 400;
            st.scrollTop = f.offsetTop + anchor.ratio * f.offsetHeight - 4;
          }
        }
        this.syncTextScale();
      });
    },

    onStageWheel(e) {
      // Ctrl/⌘ + 滚轮：与浏览器缩放同一套习惯，但在阅读器内只缩放页图，
      // 不把整个界面（含左右两栏）一起放大，否则工具栏会被挤出屏幕。
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      this._wheelAcc = (this._wheelAcc || 0) + e.deltaY;
      if (Math.abs(this._wheelAcc) < 40) return;
      const dir = this._wheelAcc > 0 ? -1 : 1;
      this._wheelAcc = 0;
      this.zoomBy(dir);
    },

    goPage(p, opts) {
      if (p < 1 || p > this.pageCount) return;
      this.page = p;
      this.imgFailed = !!this.failedPages[p];
      this.highlights = [];
      this.sel.visible = false;
      this.citePop.visible = false;
      this.loadTextLayer();
      // noScroll：调用方自己决定滚到哪（章节跳转要把高亮居中，不能先滚到页顶）
      if (!(opts && opts.noScroll)) this.$nextTick(() => this.scrollToPage(p));
    },

    /* ---------------- 章节树跳转：跳过去 + 高亮 1 秒 ---------------- */

    /**
     * 点章节树：翻到该节所在页，并把**标题文字**高亮 1 秒。
     *
     * 为什么只闪标题而不是整页：541 页的书里翻到某一页，读者仍然不知道
     * "这一节的标题在哪一行"；把标题那几个词点亮，视线一下就落上去。
     * 定位用页面文本层的词坐标做匹配（章节表里没有 bbox，也不必为此改数据库）。
     * 匹配不到（扫描件没有文字层、或标题被拆行）时退化成整页描边闪一下。
     */
    async goSection(s) {
      if (!s) return;
      // 先别用"页顶对齐"这种方式滚：章节标题常在页面的中下部，页顶对齐后
      // 它正好掉到视口下面（放大页码时更明显），读者只看到高亮框一闪就没有了。
      // 这里先只换页，等拿到高亮词，再把高亮滚到视口中间。
      this.goPage(s.page, { noScroll: true });
      const page = this.page;
      const docId = this.activeDoc && this.activeDoc.id;
      const started = Date.now();
      // 等这一页的文本层到位：goPage 里是异步请求，最多等 1.5s 就放弃高亮
      while (Date.now() - started < 1500) {
        if (this.tl.page === page && this.tl.loaded) break;
        await new Promise((r) => setTimeout(r, 60));
      }
      if (!this.activeDoc || this.activeDoc.id !== docId || this.page !== page) return;
      this.flashSection(s, page);
    },

    flashSection(s, page) {
      clearTimeout(this._secFlashTimer);
      const ms = Number(localStorage.getItem("sciagent.secFlashMs")) || 1200;
      const words = this.page === page && this.tl.page === page ? this.tl.words : [];
      let hit = [];
      // 优先使用服务端精准定位的多行 bbox：彻底避免多行标题/双栏/图注同名子串误高亮
      if (Array.isArray(s.bbox) && s.bbox.length === 4) {
        const [bx0, by0, bx1, by1] = s.bbox.map(Number);
        if (bx1 > bx0 && by1 > by0) {
          if (words.length) {
            hit = words.filter((w) => {
              const cx = w.x + (w.w || 0) / 2;
              const cy = w.y + (w.h || 0) / 2;
              return cx >= bx0 - 4 && cx <= bx1 + 4 && cy >= by0 - 4 && cy <= by1 + 4;
            });
          } else {
            // 扫描件或无文本层时，直接用服务端 bbox 在页图上画临时高亮框
            this.highlights = [{ page, bbox: [bx0, by0, bx1, by1], label: s.title }];
            this.scrollToPage(page);
            this._secFlashTimer = setTimeout(() => { this.highlights = []; }, ms);
            return;
          }
        }
      }
      if (!hit.length && words.length) {
        hit = this.matchSectionWords(words, s.title);
      }
      if (hit.length) {
        hit.forEach((w) => { w.secflash = true; });
        this.centerOnFlash(ms);
        this._secFlashTimer = setTimeout(() => {
          hit.forEach((w) => { w.secflash = false; });
        }, ms);
        return;
      }
      // 实在定位不到：整页描边闪一下，绝不盲猜正文里的同名子串
      this.scrollToPage(page);
      this.secFlashPage = 0;
      this.$nextTick(() => {
        this.secFlashPage = page;
        this._secFlashTimer = setTimeout(() => { this.secFlashPage = 0; }, ms);
      });
    },

    /**
     * 把刚点亮的高亮滚到视口中间。
     *
     * 为什么不是"滚到那一页顶部"：章节标题在页面里的纵坐标是随机的，页顶对齐后
     * 高亮经常落在视口下缘之外——放大到 150% 时几乎必然被挡住，用户以为没跳过去。
     * 这里按高亮框的实际屏幕位置反算滚动量，让它的中心落在视口 45% 高度处
     * （略偏上，符合阅读习惯，也留出上方上下文）。
     * 高亮组比视口还高时（整节标题被拆成多行）以上边缘为准，避免滚过内容。
     */
    async centerOnFlash(holdMs = 1000) {
      const stage = this.$refs.pageStage;
      if (!stage) return;
      await this.$nextTick();
      const boxes = Array.from(stage.querySelectorAll(".tw.secflash"));
      if (!boxes.length) return;
      const sr = stage.getBoundingClientRect();
      const rects = boxes.map((b) => b.getBoundingClientRect());
      const top = Math.min(...rects.map((r) => r.top));
      const bottom = Math.max(...rects.map((r) => r.bottom));
      const h = bottom - top;
      const viewH = stage.clientHeight;
      // 程序化滚动会沿途触发 scroll，把"当前页"算成中间经过的页，先上锁
      this._scrollLock = Date.now() + 700;
      let target;
      if (h > viewH * 0.7) {
        target = stage.scrollTop + (top - sr.top) - viewH * 0.12;
      } else {
        const center = (top + bottom) / 2;
        target = stage.scrollTop + (center - sr.top) - viewH * 0.45;
      }
      // 别把当前页的页顶滚出视口上方：那样"当前页"会被算成上一页，页码乱跳。
      // 标题正好在页面顶端时，这条会把滚动量拉回"页顶对齐"，属预期行为。
      const frame = stage.querySelector(".page-frame.is-cur");
      if (frame) target = Math.max(target, frame.offsetTop - 8);
      stage.scrollTo({ top: Math.max(0, target), behavior: "smooth" });
      // 滚动期间锁住"当前页"计算，免得高亮刚亮起来就被切页清掉
      this._scrollLock = Date.now() + holdMs + 200;
    },

    /// 兜底：在页面词层里按栏用 1–4 行多行滑窗找出标题（去掉旧版 8 字符盲猜，杜绝误高亮正文）。
    matchSectionWords(words, title) {
      const normAlnum = (t) =>
        String(t || "")
          .replace(/\ufb01/g, "fi")
          .replace(/\ufb02/g, "fl")
          .replace(/[^a-zA-Z0-9\u4e00-\u9fff]+/g, "")
          .toLowerCase();
      const target = normAlnum(title);
      if (target.length < 2) return [];
      const coreTitle = String(title || "").replace(
        /^\s*(?:\d{1,2}(?:\.\d{1,2}){0,3}|[A-Z](?:\.\d{1,2}){0,3}|[IVXLCDM]{1,5})\.?\s+/,
        ""
      );
      const targetCore = normAlnum(coreTitle);
      const targets = [target];
      if (targetCore && targetCore !== target && targetCore.length >= 3) targets.push(targetCore);

      const PH = this.tl.H || 792;
      const PW = this.tl.W || 612;
      const rows = [];
      for (const w of words) {
        if (w.h > 40) continue;
        let row = rows.find((r) => Math.abs(r.y - w.y) < 3);
        if (!row) { row = { y: w.y, words: [] }; rows.push(row); }
        row.words.push(w);
      }
      const lines = [];
      const colGap = Math.max(16, PW * 0.028);
      for (const r of rows) {
        r.words.sort((a, b) => a.x - b.x);
        let seg = [r.words[0]];
        for (let i = 1; i < r.words.length; i++) {
          const prev = r.words[i - 1];
          const cur = r.words[i];
          const prevRight = prev.x + (prev.w || 0);
          if (cur.x - prevRight > colGap) {
            lines.push({ y: r.y, words: seg });
            seg = [cur];
          } else {
            seg.push(cur);
          }
        }
        if (seg.length) lines.push({ y: r.y, words: seg });
      }
      const mid = PW * 0.5;
      for (const l of lines) {
        l.x0 = l.words[0].x;
        const last = l.words[l.words.length - 1];
        l.x1 = last.x + (last.w || 0);
        l.y0 = Math.min(...l.words.map((w) => w.y));
        l.y1 = Math.max(...l.words.map((w) => w.y + (w.h || 10)));
        l.col = l.x0 < mid - 20 && l.x1 > mid + 20 ? 0 : (l.x0 + l.x1) * 0.5 < mid ? 1 : 2;
        l.text = normAlnum(l.words.map((w) => w.t).join(""));
        const hs = l.words.map((w) => w.h).sort((a, b) => a - b);
        l.size = hs[Math.floor(hs.length / 2)] || 0;
        l.band = l.y0 < PH * 0.11 || l.y1 > PH * 0.94;
      }
      lines.sort((a, b) => (a.col - b.col) || (a.y0 - b.y0) || (a.x0 - b.x0));

      const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const cands = [];
      for (let i = 0; i < lines.length; i++) {
        const win = [lines[i]];
        let winText = lines[i].text;
        for (let span = 1; span <= 4; span++) {
          if (span > 1) {
            const j = i + span - 1;
            if (j >= lines.length) break;
            const prev = win[win.length - 1];
            const nxt = lines[j];
            if (nxt.col !== prev.col) break;
            const lh = Math.max(prev.y1 - prev.y0, prev.size, 8);
            const vgap = nxt.y0 - prev.y1;
            if (vgap < -4 || vgap > Math.max(16, lh * 1.9)) break;
            win.push(nxt);
            winText += nxt.text;
          }
          if (!winText) continue;
          let matched = null;
          let at = -1;
          for (const t of targets) {
            const pos = winText.indexOf(t);
            if (pos >= 0) { matched = t; at = pos; break; }
          }
          if (!matched) continue;
          if (span > 1 && (win[0].text.includes(matched) || win[win.length - 1].text.includes(matched))) {
            continue;
          }
          const numExact = new RegExp(
            "^(?:\\d{1,2}(?:\\.\\d{1,2}){0,3}|[a-z](?:\\.\\d{1,2}){0,3}|[ivxlcdm]{1,5})" + escRe(matched) + "$"
          ).test(winText);
          const exact = winText === matched || numExact;
          const coverage = matched.length / Math.max(winText.length, 1);
          // 拒绝低覆盖率正文误命中（比如在长句中间只命中 "appendix" / "method"）
          if (!exact && coverage < 0.45) continue;
          const inBand = win.some((l) => l.band);
          const avgSize = win.reduce((s, l) => s + l.size, 0) / win.length;
          const score = (inBand ? -500 : 0) + (exact ? 1000 : 0) + coverage * 240 + (at <= 6 ? 80 : 0) + avgSize * 5 - (span - 1) * 4;
          cands.push({ win, exact, score });
        }
      }
      if (!cands.length) return [];
      cands.sort((a, b) => b.score - a.score);
      if (cands[0].score < 180) return [];
      return cands[0].win.flatMap((l) => l.words);
    },

    scrollToPage(p, smooth = true) {
      const stage = this.$refs.pageStage;
      const frame = stage && stage.querySelector(`.page-frame[data-page="${p}"]`);
      if (!stage || !frame) return;
      // 程序化滚动会一路触发 scroll 事件，沿途每一页都会被算成"当前页"，
      // 于是文本层被反复加载、页码乱跳。锁 700ms，让平滑滚动走完再交还给用户。
      this._scrollLock = Date.now() + 700;
      const top = Math.max(0, frame.offsetTop - 8);
      // 不用 CSS scroll-behavior：它会让"瞬移"也变平滑，跳引用时会横穿整篇文档
      if (smooth) stage.scrollTo({ top, behavior: "smooth" });
      else stage.scrollTop = top;
    },

    /// 连续滚动下不再有"翻页"，只做一件事：算出当前看的是第几页。
    /// 以视口中线所在的页为当前页——比"顶部对齐"更符合阅读直觉（正在读的那页）。
    onPageScroll(e) {
      if (this.centerView !== "reader" || !this.activeDoc) return;
      if (Date.now() < (this._scrollLock || 0)) return;
      const stage = e.target;
      if (!stage) return;
      if (this._pageRaf) return;
      this._pageRaf = requestAnimationFrame(() => {
        this._pageRaf = 0;
        const mid = stage.scrollTop + stage.clientHeight * 0.4;
        const frames = stage.querySelectorAll(".page-frame");
        let cur = this.page;
        for (const f of frames) {
          if (f.offsetTop <= mid) cur = Number(f.dataset.page);
          else break;
        }
        if (cur !== this.page) {
          this.page = cur;
          this.imgFailed = !!this.failedPages[cur];
          this.highlights = [];
          this.sel.visible = false;
          this.citePop.visible = false;
          this.hideHover(true);
          // 文本层只跟当前页，切页才请求；滚动中连续请求会被"页码对不上就丢弃"挡掉
          this.loadTextLayer();
        }
      });
    },

    /* ---------------- 页内文本层：让页图上的文字可选、角标可点 ---------------- */

    async loadRefIndex(docId) {
      // 不在这里清空：清空会让"索引已到但新的还没回来"的几百毫秒里，
      // 正文所有角标都退化成"不可跳"的橙色，用户正好在这时点就是一次误报。
      // 换文献时由 openDoc 同步清空，保证不会串到上一篇的条目上。
      try {
        const r = await fetch(`/api/documents/${docId}/references`).then((x) => x.json());
        if (!this.activeDoc || this.activeDoc.id !== docId) return;  // 期间切了文献
        const map = {};
        (r.entries || []).forEach((e) => (map[e.index] = e));
        this.refIndex = map;
      } catch (e) {
        console.warn("引用索引加载失败", e);
      }
    },

    /// 角标能不能跳，取决于"此刻"的引用索引。
    /// 原来在 makeWord 时算一次存进 w.refhit，索引晚到（并发加载/切换文献）
    /// 就会永久留成不可点的橙色角标，必须刷新页面才好——改成渲染时现查。
    isRefhit(w) {
      return !!w.cite && !!this.refIndex[w.refIndex];
    },

    async loadTextLayer() {
      const doc = this.activeDoc;
      if (!doc) {
        this.tl = { words: [], sents: [], loaded: false, scale: 1, W: 0, H: 0, page: 0 };
        return;
      }
      const page = this.page;
      if (!this._tlSentsCache) this._tlSentsCache = {};
      const ck = `${doc.id}:${page}`;
      const hit = this._tlSentsCache[ck];
      if (hit && hit.words) {
        hit.words.forEach((w) => { w.secflash = false; });
        this.tl = {
          words: hit.words,
          sents: hit.sents,
          loaded: true,
          scale: this.tl.scale || 1,
          W: hit.W,
          H: hit.H,
          page,
          zhLoading: false,
        };
        this.$nextTick(() => this.syncTextScale());
        this.prestitchCrossPage(doc.id, page, hit.sents);
        return;
      }
      this.tl = { words: [], sents: [], loaded: false, scale: this.tl.scale || 1, W: 0, H: 0, page, zhLoading: false };
      try {
        const r = await fetch(`/api/documents/${doc.id}/page/${page}/text`).then((x) => x.json());
        // 快速翻页时旧请求可能后到：页码或文献对不上就丢弃，否则会出现"第 5 页的
        // 文字叠在第 6 页图上"，比没有文本层更糟。
        if (this.page !== page || !this.activeDoc || this.activeDoc.id !== doc.id) return;
        const W = r.width || 612;
        const H = r.height || 792;
        const words = (r.words || []).map((w) => this.makeWord(w));
        const sents = this.buildSentences(words, W, H);
        if (Object.keys(this._tlSentsCache).length > 80) this._tlSentsCache = {};
        this._tlSentsCache[ck] = { words, sents, W, H };
        this.tl.W = W;
        this.tl.H = H;
        this.tl.words = words;
        this.tl.sents = sents;
        this.tl.loaded = true;
        this.$nextTick(() => this.syncTextScale());
        // 后台预拼接跨页整句：不阻塞渲染，鼠标移到页尾/页首时 0 延迟直接拿到完整句
        this.prestitchCrossPage(doc.id, page, sents);
      } catch (e) {
        console.warn("文本层加载失败", e);
        this.tl.loaded = true;
      }
    },

    /// 把一个 PDF 词转成绝对定位的 span 数据。
    /// 文本层内部一律按 PDF 原始 pt 布局（1pt = 1px），整体再靠 transform: scale
    /// 缩放到图片实际宽度——这样窗口缩放只需改一个 scale 值，不用重算几百个词的样式。
    makeWord(w) {
      const [t, x, y, ww, hh] = w;
      const h = Math.max(hh, 1);
      // 正文角标：LaTeX 常见 [11] [3, 7] [11], 三种形态，统一按首个数提取
      const m = /^\[(\d{1,3})[,\]]/.exec(t);
      const idx = m ? Number(m[1]) : 0;
      return {
        t,
        // 数值坐标留给"句级精确高亮"用：几何计算不能反复去 parse "12.3px" 字符串
        x,
        y,
        w: Math.max(ww, 1),
        h,
        cite: !!idx,
        refIndex: idx,
        refhit: !!idx && !!this.refIndex[idx],
        style: {
          left: x + "px",
          top: y + "px",
          width: Math.max(ww, 1) + "px",
          height: h + "px",
          fontSize: h + "px",
          lineHeight: h + "px",
          // 竖排文字（arXiv 侧边水印、页边竖排书名）的词框高度是正常行高的十几倍，
          // 会盖在正文词上面：鼠标停在正文上，命中的却是水印，悬停译出
          // "arXiv:2310.06825v1 [cs.CL] 2023年10月10日"（实测如此）。
          // 这类文字没有阅读价值，让指针穿透即可，不影响正文的选中与悬停。
          ...(h > 40 ? { pointerEvents: "none" } : {}),
        },
      };
    },

    syncTextScale() {
      // 连续滚动后一页对应一张图，ref 不能再写死成 pageImg；直接按页码取当前页那张
      const img = this.$refs["img" + this.page];
      const el = Array.isArray(img) ? img[0] : img;
      if (!el || !el.clientWidth || !this.tl.W) return;
      this.tl.scale = el.clientWidth / this.tl.W;
    },

    onWordClick(w, ev) {
      if (!w.cite) return;
      ev && ev.stopPropagation();
      const e = this.refIndex[w.refIndex];
      if (!e) {
        // 编号在 References 区找不到（引用编号错乱/OCR 缺失）时如实说明，
        // 不做"跳到 References 首页"这种假装成功的兜底。
        ElementPlus.ElMessage.warning(`References 区未找到第 [${w.refIndex}] 条`);
        return;
      }
      this.openRefEntry(e);
    },

    async openRefEntry(e) {
      this.citePop = {
        visible: true,
        index: e.index,
        page: e.page,
        bbox: e.bbox,
        text: e.text || "",
        style: {},
        x: 0,
        y: 0,
        cites: [],
        occ: 0,
      };
      // 反查"正文哪里引用了它"，与这次正跳并行：正跳是本地几何计算，很快；
      // 反查要扫全文，慢了就慢在列表上，不该拖住跳转。
      this.loadCites(e.index);
      await this.jump({ page: e.page, bbox: e.bbox, doc_id: this.activeDocId, text: e.text });
    },

    /** 第 n 条参考文献被正文哪些地方引用（官方 1.3.2 的「从 References 跳回去」）。 */
    async loadCites(index) {
      if (!this.activeDoc) return;
      const docId = this.activeDoc.id;
      try {
        const r = await fetch(`/api/documents/${docId}/references/${index}/cites`).then((x) => x.json());
        // 请求返回时用户可能已经点了别的条目：只认当前条目的结果，否则列表会串号
        if (!this.citePop.visible || this.citePop.index !== index) return;
        this.citePop.cites = r.hits || [];
        this.citePop.occ = r.occurrences || 0;
      } catch (e) {
        // 反查失败不影响正向跳转，保持静默：浮层里少一块，不等于功能坏了
      }
    },

    async jumpToCite(hit) {
      this.citePop.visible = false;
      const bbox = Array.isArray(hit.bbox) && hit.bbox.length === 4 ? hit.bbox : null;
      if (!bbox) {
        ElementPlus.ElMessage.warning("这条引用没有可用的坐标，已跳到对应页");
        this.goPage(hit.page);
        return;
      }
      await this.jump({
        page: hit.page,
        bbox,
        doc_id: this.activeDocId,
        text: hit.sentence || hit.context || "",
        // 带 focus 才会按句高亮；不带就只能按 bbox 内所有词逐行画
        focus: hit.sentence ? [hit.sentence] : null,
      });
    },

    /* ---------------- 悬停翻译（官方 1.3.3.1） ---------------- */

    saveHoverPref(v) {
      try {
        localStorage.setItem("sciagent.hoverTrans", v ? "1" : "0");
      } catch (e) {
        /* 隐私模式下 localStorage 会抛异常，功能不该因此失效 */
      }
      if (!v) this.hideHover(true);
      ElementPlus.ElMessage.info({
        message: v ? "悬停翻译已开启：将鼠标停在任意英文句子上约 0.4 秒即可翻译" : "悬停翻译已关闭",
        duration: v ? 2600 : 1500,
      });
    },

    /**
     * 按顺序把词拼成句子，并给每个词回填句子号。
     *
     * 为什么在前端切而不是后端：句子只服务于悬停，和检索、锚点无关；
     * 放在这里就不用改文本层接口，也不会让"页码/坐标"这套契约多一个字段。
     */
    buildSentences(words, pageW, pageH) {
      const sents = [];
      // 缩写尾匹配作用于整段累积文本 buf，正确覆盖 "et al." / "Table." / "Fig." / "Sec." / "Eq." / "e.g." / "i.e." / "vs." 等
      const ABBR_END = /(?:^|[\s(\[])(?:e\.g|i\.e|et\s+al|al|fig|figs|figure|eq|eqs|tab|table|sec|secs|section|ref|refs|vs|v\.s|no|nos|cf|approx|resp|dr|prof|mr|mrs|ms|etc|inc|ltd|corp|dept|univ|vol|pp|p|ch|art|app|alg|thm|lem|prop|cor|def|ex|st|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.$/i;
      // 独立节标题/图注边界：只认「新起一行」且「首字母大写」的节名，绝不误切句中小写词 "results" / "methods" / "discussion"
      const HEAD_LINE = /^(?:Abstract|Introduction|Background|Related|Methods?|Methodology|Approach|Experiments?|Experimental|Evaluation|Results?|Discussion|Conclusions?|Limitations?|References|Bibliography|Appendix|Acknowledg\w*|Figure|Fig\.|Table|Algorithm)$/;
      const PW = pageW || this.tl.W || 612;
      const PH = pageH || this.tl.H || 792;
      let cur = [];
      let buf = "";
      // 行高中位数：用来判断"下一行"是继续同一段，还是跳到了另一段/另一栏。
      const hs = words.map((w) => w.h).filter((h) => h > 0 && h < 36).sort((a, b) => a - b);
      const hMed = hs.length ? hs[Math.floor(hs.length / 2)] : 10;

      // 孤立页码只在同一视觉行没有其他词时才跳过（避免误删顶行正文里的 "Fig. 6" / "300 epochs"）
      const isIsolatedRow = (idx) => {
        const w = words[idx];
        for (let k = Math.max(0, idx - 6); k < Math.min(words.length, idx + 7); k++) {
          if (k !== idx && Math.abs(words[k].y - w.y) <= Math.max(4, hMed * 0.45)) return false;
        }
        return true;
      };

      // 识别侧边竖排水印词（如左页边旋转 90° 的 "arXiv:2106.02277v1 [cs.CV] 4 Jun 2021"）
      // 以及页顶/页底孤立页码（如页脚的 "4"），避免它们截断跨页整句拼接。
      const isIgnored = (w, idx) => {
        if (!w) return true;
        if (w.h > Math.max(18, hMed * 1.8) && w.h > (w.w || 1) * 1.05) return true;
        if ((w.x + (w.w || 0)) < PW * 0.08 && (/^arXiv:/i.test(w.t) || w.h > hMed * 1.6)) return true;
        if (PH > 200 && (w.y > PH * 0.90 || (w.y + w.h) < PH * 0.055) && /^\d{1,4}$/.test(w.t) && w.w < 36 && isIsolatedRow(idx)) {
          return true;
        }
        return false;
      };

      let lastY = null;
      let lastRight = null;
      let lastH = null;
      const flush = () => {
        if (!cur.length) return;
        const y0 = Math.min(...cur.map((idx) => words[idx].y));
        const y1 = Math.max(...cur.map((idx) => words[idx].y + words[idx].h));
        sents.push({ text: buf.trim(), idx: cur.slice(), y0, y1 });
        cur = [];
        buf = "";
        lastY = null;
        lastRight = null;
        lastH = null;
      };
      words.forEach((w, i) => {
        w.si = null;
        if (isIgnored(w, i)) {
          flush();
          return;
        }
        let sameLine = false;
        if (cur.length && lastY != null) {
          const dy = w.y - lastY;
          sameLine = Math.abs(dy) <= hMed * 0.6;
          // 回到上方 = 换栏或换块；往下跳超过 2.4 行 = 换段；同行超大水平跳变 = 跨栏/边注
          if (dy < -hMed * 0.6 || dy > hMed * 2.4 || (sameLine && lastRight != null && (w.x - lastRight) > Math.max(45, PW * 0.08))) {
            flush();
            sameLine = false;
          }
          // 换行且字号明显突变（正文→大号标题或标题→正文）
          if (cur.length && !sameLine && lastH != null && Math.abs(w.h - lastH) > Math.max(2.2, hMed * 0.25) && w.h >= hMed * 0.9 && lastH >= hMed * 0.9) {
            flush();
          }
        }
        // 只在新行行首遇到首字母大写的节标题/图注（且前段已有正文或仅为子图标号如 "(c)"）才切分
        if (cur.length && !sameLine && HEAD_LINE.test(w.t)) {
          const prevSubfig = /^(?:\([a-h]\)\s*)+$/i.test(buf.trim());
          if (prevSubfig || buf.length > 25) flush();
        }
        cur.push(i);
        // 跨行连字符断词合并后再送翻译（"in-" + 换行 + "spired" → "inspired"）
        if (buf.length >= 2 && /[a-z]-$/.test(buf) && /^[a-z]/.test(w.t) && lastY != null && (w.y - lastY) > hMed * 0.4) {
          buf = buf.slice(0, -1) + w.t;
        } else {
          buf += (buf ? " " : "") + w.t;
        }
        lastY = w.y;
        lastRight = w.x + (w.w || 0);
        lastH = w.h;

        const nextW = words[i + 1];
        const endsPunct = /[.?!。！？]["'”’)\]]*$/.test(w.t);
        const isAbbr = ABBR_END.test(buf) || /(?:^|\s)[A-Z]\.$/.test(buf);
        // 句号后同行紧跟小写词、引用编号 [7] 或表子编号 4b) 时不是句末
        const nextContinues = nextW && Math.abs(nextW.y - w.y) <= hMed * 0.6 && /^(?:[a-z]|\[\d|\d+[a-z]?\))/.test(nextW.t);
        const ends = endsPunct && !isAbbr && !nextContinues;
        // 学术长句常见 260–420 字：超过 320 字时优先在分号/冒号子句边界切分，
        // 绝不在 "while still | enjoying" 这种词组中间腰斩；560 字才硬封顶。
        const clauseBreak = buf.length > 320 && /[;；:：]$/.test(w.t);
        if (ends || clauseBreak || buf.length > 560) flush();
      });
      flush();
      sents.forEach((s, si) => s.idx.forEach((i) => { words[i].si = si; }));
      return sents;
    },

    onWordEnter(w, i, ev) {
      if (!this.hover.on || this.sel.visible || this.sel.dragging) return;
      // 角标是"点击跳转"的目标，鼠标扫过时弹译文会挡住点击
      if (w.cite) return;
      const sents = this.tl.sents || [];
      const sent = w.si != null ? sents[w.si] : null;
      const effText = sent ? (sent.fullText || sent.text || "") : "";
      if (!sent || !effText || effText.length < 8) return;
      // 目录行（点线 + 页码）、表格碎片（字母占比过低）译出来没有意义，
      // 直接不弹：这类行以前会占着整个浮层，看起来像"选错句"
      if (/\.{4,}|…{2,}/.test(effText)) return;
      const letters = (effText.match(/[A-Za-z\u4e00-\u9fff]/g) || []).length;
      if (letters / effText.length < 0.45) return;

      clearTimeout(this.hover.hideTimer);
      // 鼠标在同一句话的不同单词间移动时，保持高亮与浮层稳定，不反复重置 380ms 计时器（消除卡顿感）
      if (this.hover.si === w.si && (this.hover.visible || this.hover.loading || this.hover.timer)) {
        return;
      }

      // 高亮立刻给，不跟着 380ms 的翻译延迟：先告诉用户"要译的是这句"，
      // 再出译文，比等译文出来才标位置更符合"悬停即定位"的直觉
      if (this.hover.si !== w.si) {
        this.hover.si = w.si;
        this.hover.rects = this.sentenceRects(w.si);
        // 若已预拼接跨页整句，立刻同步点亮相邻页的另一半句子
        this.hover.crossPage = sent.crossPage || 0;
        this.hover.crossRects = sent.crossRects || [];
        // 切换到新句子时立刻收起上一句旧浮层，避免旧译文残留造成"卡住"错觉
        this.hover.visible = false;
        this.hover.loading = false;
        this.hover.note = "";
      }

      clearTimeout(this.hover.timer);
      const targetSi = w.si;
      const cx = ev.clientX;
      const cy = ev.clientY;
      // 380ms 是实测手感的上限：再短会在移动鼠标时连环触发，
      // 再长用户会以为没反应
      this.hover.timer = setTimeout(async () => {
        this.hover.timer = null;
        if (this.hover.si !== targetSi) return;
        let text = sent.fullText || sent.text;
        let note = sent.crossNote || "";
        if (!sent.crossChecked && (targetSi === 0 || targetSi === sents.length - 1)) {
          const resolved = await this.resolveCrossPageSentence(targetSi, sents);
          if (this.hover.si !== targetSi) return;
          text = resolved.text || text;
          note = resolved.note || note;
          if (resolved.crossPage && resolved.crossRects) {
            sent.crossChecked = true;
            sent.fullText = text;
            sent.crossNote = note;
            sent.crossPage = resolved.crossPage;
            sent.crossRects = resolved.crossRects;
            this.hover.crossPage = resolved.crossPage;
            this.hover.crossRects = resolved.crossRects;
          }
        }
        this.translateHover(text, cx, cy, note);
      }, 380);
    },

    async prestitchCrossPage(docId, pageNo, sents) {
      if (!docId || !sents || !sents.length) return;
      const lastIdx = sents.length - 1;
      // 仅当页尾未完结或页首像续接时才异步预取相邻页，平时 0 额外请求
      const last = sents[lastIdx];
      if (last && !last.crossChecked && pageNo < this.pageCount && this._isIncompleteEnd(last.text)) {
        const res = await this.resolveCrossPageSentence(lastIdx, sents, docId, pageNo);
        last.crossChecked = true;
        if (res && res.note) {
          last.fullText = res.text;
          last.crossNote = res.note;
          last.crossPage = res.crossPage || 0;
          last.crossRects = res.crossRects || [];
          if (this.page === pageNo && this.hover.si === lastIdx) {
            this.hover.crossPage = last.crossPage;
            this.hover.crossRects = last.crossRects;
          }
        }
      }
      const first = sents[0];
      if (first && !first.crossChecked && pageNo > 1 && this._isContinuationStart(first.text)) {
        const res = await this.resolveCrossPageSentence(0, sents, docId, pageNo);
        first.crossChecked = true;
        if (res && res.note) {
          first.fullText = res.text;
          first.crossNote = res.note;
          first.crossPage = res.crossPage || 0;
          first.crossRects = res.crossRects || [];
          if (this.page === pageNo && this.hover.si === 0) {
            this.hover.crossPage = first.crossPage;
            this.hover.crossRects = first.crossRects;
          }
        }
      }
    },

    /** 计算相邻页某一句的百分比行矩形，用于跨页整句在两页同步高亮。 */
    sentencePctRects(words, sentIdx, W, H) {
      const ws = (words || []).filter((w) => w.si === sentIdx);
      if (!ws.length || !W || !H) return [];
      const rows = [];
      ws.forEach((w) => {
        const row = rows.find((r) => Math.abs(r.y - w.y) < Math.max(3, w.h * 0.5));
        if (row) {
          row.words.push(w);
          row.y = Math.min(row.y, w.y);
        } else {
          rows.push({ y: w.y, words: [w] });
        }
      });
      return rows.map((r) => {
        const x0 = Math.max(0, Math.min(...r.words.map((w) => w.x)) - 1);
        const x1 = Math.min(W, Math.max(...r.words.map((w) => w.x + w.w)) + 1);
        const y0 = Math.max(0, Math.min(...r.words.map((w) => w.y)) - 1);
        const y1 = Math.min(H, Math.max(...r.words.map((w) => w.y + w.h)) + 1);
        return {
          left: ((x0 / W) * 100).toFixed(3) + "%",
          top: ((y0 / H) * 100).toFixed(3) + "%",
          width: (((x1 - x0) / W) * 100).toFixed(3) + "%",
          height: (((y1 - y0) / H) * 100).toFixed(3) + "%",
        };
      });
    },

    _isIncompleteEnd(t) {
      const s = String(t || "").trim();
      if (s.length < 2 || /[.?!。！？:：]$/.test(s)) return false;
      if (!/[A-Za-z\u4e00-\u9fff]/.test(s)) return false;
      // 排除独立章节号/标题/图注编号，避免把页底孤立标题拼进下一页正文
      if (/^(?:\d+(?:\.\d+)*|[A-Z]\.|Figure\s+\d|Table\s+\d|Abstract|Introduction|Conclusion|References)$/i.test(s)) {
        return false;
      }
      return true;
    },

    _isContinuationStart(t) {
      const s = String(t || "").trim();
      return s.length >= 2 && (/^[a-z]/.test(s) || /^[,;)\]]/.test(s) || /^[\u4e00-\u9fff]/.test(s));
    },

    async fetchPageSents(docId, pageNo) {
      if (!docId || pageNo < 1 || pageNo > this.pageCount) return null;
      if (!this._tlSentsCache) this._tlSentsCache = {};
      const ck = `${docId}:${pageNo}`;
      if (this._tlSentsCache[ck]) return this._tlSentsCache[ck];
      try {
        const r = await fetch(`/api/documents/${docId}/page/${pageNo}/text`).then((x) => x.json());
        const W = r.width || 612;
        const H = r.height || 792;
        const words = (r.words || []).map((w) => this.makeWord(w));
        const sents = this.buildSentences(words, W, H);
        const entry = { words, sents, W, H };
        if (Object.keys(this._tlSentsCache).length > 80) this._tlSentsCache = {};
        this._tlSentsCache[ck] = entry;
        return entry;
      } catch (e) {
        return null;
      }
    },

    /**
     * 跨页整句自动拼接（双向）：
     * - 悬停在当前页最后一句且未以句末标点结束时，自动拉取下一页首句拼成完整一句；
     * - 悬停在当前页第一句且以小写/续接开头时，自动拉取上一页末句拼成完整一句。
     */
    async resolveCrossPageSentence(si, sents, docIdArg, pageArg) {
      const sent = sents[si];
      if (!sent || !sent.text) return { text: "", note: "" };
      const docId = docIdArg || (this.activeDoc && this.activeDoc.id);
      const pg = pageArg || this.page;
      if (!docId) return { text: sent.text, note: "" };

      const joinCross = (a, b) => {
        const left = String(a || "").trim();
        const right = String(b || "").trim();
        if (!left) return right;
        if (!right) return left;
        if (/[a-z]-$/.test(left) && /^[a-z]/.test(right)) return left.slice(0, -1) + right;
        if (/[\u4e00-\u9fff]$/.test(left) && /^[\u4e00-\u9fff]/.test(right)) return left + right;
        return left + " " + right;
      };

      // 1) 页尾未完结句 → 向下一页首句拼接
      if (si === sents.length - 1 && pg < this.pageCount && this._isIncompleteEnd(sent.text)) {
        const next = await this.fetchPageSents(docId, pg + 1);
        if (next && next.sents && next.sents.length) {
          const firstIdx = next.sents.findIndex(
            (s) => s.text && s.text.length >= 2 && (s.y0 == null || s.y0 > next.H * 0.07 || this._isContinuationStart(s.text))
          );
          const firstNext = firstIdx >= 0 ? next.sents[firstIdx] : null;
          if (firstNext && (this._isContinuationStart(firstNext.text) || /[,\-]$/.test(sent.text))) {
            return {
              text: joinCross(sent.text, firstNext.text).slice(0, 680),
              note: `已自动合并跨页整句（p${pg}→p${pg + 1}）`,
              crossPage: pg + 1,
              crossRects: this.sentencePctRects(next.words, firstIdx, next.W, next.H),
            };
          }
        }
      }

      // 2) 页首续接句 → 向上一页末句拼接
      if (si === 0 && pg > 1 && this._isContinuationStart(sent.text)) {
        const prev = await this.fetchPageSents(docId, pg - 1);
        if (prev && prev.sents && prev.sents.length) {
          const lastPrevIdx = prev.sents.length - 1;
          const lastPrev = prev.sents[lastPrevIdx];
          if (lastPrev && this._isIncompleteEnd(lastPrev.text)) {
            return {
              text: joinCross(lastPrev.text, sent.text).slice(0, 680),
              note: `已自动合并跨页整句（p${pg - 1}→p${pg}）`,
              crossPage: pg - 1,
              crossRects: this.sentencePctRects(prev.words, lastPrevIdx, prev.W, prev.H),
            };
          }
        }
      }

      return { text: sent.text, note: "", crossPage: 0, crossRects: [] };
    },

    onWordLeave() {
      clearTimeout(this.hover.hideTimer);
      // 不立刻隐藏：移到同句相邻词上会先 leave 再 enter，立刻隐藏会闪一下
      this.hover.hideTimer = setTimeout(() => this.hideHover(), 280);
    },

    /// 某一句在页面上的矩形（按行拆成多条），坐标是 pt，与文本层同一套。
    /// 直接合并所有词会得到一个跨行的大方块，把行间空白也涂上；按 y 聚行才像
    /// 一条"荧光笔划线"。
    sentenceRects(si) {
      const words = (this.tl.words || []).filter((w) => w.si === si);
      if (!words.length) return [];
      const rows = [];
      words.forEach((w) => {
        const row = rows.find((r) => Math.abs(r.y - w.y) < Math.max(3, w.h * 0.5));
        if (row) {
          row.words.push(w);
          row.y = Math.min(row.y, w.y);
        } else {
          rows.push({ y: w.y, words: [w] });
        }
      });
      return rows.map((r) => {
        const x0 = Math.min(...r.words.map((w) => w.x));
        const x1 = Math.max(...r.words.map((w) => w.x + w.w));
        const y0 = Math.min(...r.words.map((w) => w.y));
        const y1 = Math.max(...r.words.map((w) => w.y + w.h));
        return { left: x0 - 1 + "px", top: y0 - 1 + "px",
                 width: x1 - x0 + 2 + "px", height: y1 - y0 + 2 + "px" };
      });
    },

    async translateHover(text, cx, cy, note) {
      const key = text.slice(0, 160);
      if (this.hover.cache[key]) {
        this.showHover(text, this.hover.cache[key], cx, cy, false, note);
        return;
      }
      this.showHover(text, "", cx, cy, true, note);
      try {
        const r = await fetch("/api/translate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text }),
        }).then((x) => x.json());
        const out = r.text || r.zh || "";
        if (!r.ok || !out) {
          this.hideHover(true);
          return;
        }
        const keys = Object.keys(this.hover.cache);
        if (keys.length > 240) this.hover.cache = {}; // 简单上限，长会话不涨内存
        this.hover.cache[key] = out;
        // 只有在还悬停着同一句时才更新，否则会把上一句的译文贴到新句子上
        if (this.hover.visible && this.hover.src === text) {
          this.hover.zh = out;
          this.hover.loading = false;
        }
      } catch (e) {
        this.hideHover(true);
      }
    },

    showHover(src, zh, cx, cy, loading, note) {
      const W = 340;
      let left = cx + 16;
      let top = cy + 20;
      // 贴边翻转：右侧放不下就放光标左边，下方放不下就放上方
      if (left + W > window.innerWidth - 12) left = Math.max(10, cx - W - 16);
      if (top + 170 > window.innerHeight - 12) top = Math.max(10, cy - 160);
      this.hover.visible = true;
      this.hover.src = src;
      this.hover.zh = zh;
      this.hover.note = note || "";
      this.hover.loading = !!loading;
      this.hover.style = { left: left + "px", top: top + "px" };
    },

    hideHover(force) {
      clearTimeout(this.hover.timer);
      clearTimeout(this.hover.hideTimer);
      this.hover.timer = null;
      this.hover.hideTimer = null;
      if (force || !this.hover.loading) {
        this.hover.visible = false;
        this.hover.loading = false;
        this.hover.note = "";
        // 高亮和气泡同进同退：气泡收了还留着黄框，用户会以为选中了某个区域
        this.hover.si = null;
        this.hover.rects = [];
        this.hover.crossPage = 0;
        this.hover.crossRects = [];
      }
    },

    /* ---------------- 中文译本导出（官方 1.3.3.2） ---------------- */

    async openZh() {
      if (!this.activeDoc) return;
      this.zh.visible = true;
      await this.loadZh();
    },

    async startZhFromDrawer() {
      if (!this.activeDoc) return;
      await this.translateAll();
      // 轮询期间定期刷新抽屉预览，完成后自动呈现中文译本
      const docId = this.activeDoc.id;
      if (this._zhSyncTimer) clearInterval(this._zhSyncTimer);
      this._zhSyncTimer = setInterval(async () => {
        if (!this.zh.visible || !this.activeDoc || this.activeDoc.id !== docId) {
          clearInterval(this._zhSyncTimer);
          this._zhSyncTimer = null;
          return;
        }
        await this.loadZh();
        if (!this.bi.job || !this.bi.job.running) {
          clearInterval(this._zhSyncTimer);
          this._zhSyncTimer = null;
        }
      }, 2500);
    },

    async loadZh() {
      const doc = this.activeDoc;
      if (!doc || this.zh.loading) return;
      this.zh.loading = true;
      try {
        const r = await fetch(`/api/documents/${doc.id}/translate-zh?preview=6000`).then((x) => x.json());
        if (!r.ok) throw new Error(r.detail || r.error || "导出失败");
        Object.assign(this.zh, {
          docId: doc.id,
          title: r.title || doc.title || doc.filename,
          markdown: r.preview || "",
          chars: r.chars || 0,
          total: r.total || 0,
          translated: r.translated || 0,
          missing: r.missing || 0,
          verbatim: r.verbatim || 0,
          ratio: r.ratio || 0,
          truncated: !!r.truncated,
        });
      } catch (e) {
        ElementPlus.ElMessage.error(e.message || "导出失败，稍后重试");
      } finally {
        this.zh.loading = false;
      }
    },

    downloadZh() {
      if (!this.zh.docId) return;
      // 走浏览器下载而不是前端拼 Blob：服务端每次重新拼，
      // 拿到的永远是最新覆盖率的版本（库里的译文随时在增加）
      window.open(`/api/documents/${this.zh.docId}/translate-zh.md`, "_blank", "noopener");
    },

    /* ---------------- 划词翻译 ---------------- */

    onTextSelect() {
      const s = window.getSelection();
      const txt = (s ? String(s) : "").trim();
      if (!txt || txt.length < 2) return;
      // 英文选区 → 译中；中文选区 → 译英（官方 1.6.4 的划词形态）。
      // 纯数字/符号仍然没意义，直接忽略。
      const hasEn = /[A-Za-z]{2,}/.test(txt);
      const hasZh = /[\u4e00-\u9fff]{2,}/.test(txt);
      if (!hasEn && !hasZh) return;
      let rect = null;
      let normRects = [];
      let selPage = this.page || 1;
      try {
        const range = s.getRangeAt(0);
        rect = range.getBoundingClientRect();
        // 阶段 4：捕获选区相对于所在 .page-frame 的归一化多行坐标，用于 PDF 原位句级持久高亮
        const anchorNode = range.commonAncestorContainer;
        const anchorEl = anchorNode && anchorNode.nodeType === 1 ? anchorNode : (anchorNode && anchorNode.parentElement);
        const pf = anchorEl && anchorEl.closest ? anchorEl.closest(".page-frame") : null;
        if (pf) {
          const dp = Number(pf.getAttribute("data-page") || this.page || 1);
          if (dp > 0) selPage = dp;
          const pr = pf.getBoundingClientRect();
          if (pr.width > 20 && pr.height > 20) {
            const raw = Array.from(range.getClientRects() || []).filter((r) => r.width >= 2 && r.height >= 2);
            const lines = [];
            for (const r of raw) {
              const x0 = Math.max(0, Math.min(1, (r.left - pr.left) / pr.width));
              const y0 = Math.max(0, Math.min(1, (r.top - pr.top) / pr.height));
              const x1 = Math.max(0, Math.min(1, (r.right - pr.left) / pr.width));
              const y1 = Math.max(0, Math.min(1, (r.bottom - pr.top) / pr.height));
              if (x1 - x0 < 0.003 || y1 - y0 < 0.003) continue;
              const prev = lines[lines.length - 1];
              if (prev && Math.abs(prev[1] - y0) < 0.009 && Math.abs(prev[3] - y1) < 0.012) {
                prev[0] = Math.min(prev[0], x0);
                prev[1] = Math.min(prev[1], y0);
                prev[2] = Math.max(prev[2], x1);
                prev[3] = Math.max(prev[3], y1);
              } else {
                lines.push([x0, y0, x1, y1]);
              }
            }
            normRects = lines.slice(0, 24).map((b) => b.map((n) => Number(n.toFixed(5))));
          }
        }
      } catch (err) {
        return;
      }
      if (!rect || !rect.width) return;
      const left = Math.min(Math.max(8, rect.left), window.innerWidth - 320);
      const top = rect.top > 150 ? rect.top - 46 : rect.bottom + 8;
      this.sel = {
        visible: true,
        loading: false,
        title: "划词翻译",
        src: txt,
        zh: "",
        truncated: false,
        page: selPage,
        rects: normRects,
        style: { left: left + "px", top: top + "px" },
      };
    },

    async translateSelection() {
      if (!this.sel.src || this.sel.loading) return;
      this.sel.loading = true;
      try {
        const r = await fetch("/api/translate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: this.sel.src }),
        }).then((x) => x.json());
        if (r.ok) {
          this.sel.zh = r.text || r.zh;
          this.sel.title = r.to === "en" ? "译成英文" : "划词翻译";
          this.sel.truncated = !!r.truncated;
          // 译文比按钮态高得多，靠近视口底部时会被截在屏幕外，译完先收进来
          this.keepSelInView();
        } else {
          ElementPlus.ElMessage.error(r.error || "翻译失败");
          this.sel.visible = false;
        }
      } catch (e) {
        ElementPlus.ElMessage.error("翻译请求失败，请检查服务");
        this.sel.visible = false;
      } finally {
        this.sel.loading = false;
      }
    },

    // 浮框拖动：以「按下点相对浮框左上角的偏移」为锚，移动时只换算新左上角，
    // 所以抓手按在标题栏任意位置都不会跳一下。边界用 offsetWidth/Height 现取，
    // 译文折行改变高度后也仍能整框留在视口内。
    startSelDrag(e) {
      if (e.button) return;              // 只认左键，右键/中键不参与
      const el = e.currentTarget.closest(".sel-pop");
      if (!el) return;
      e.preventDefault();                // 拖动时不许顺带选中页面文字
      const r = el.getBoundingClientRect();
      const offX = e.clientX - r.left;
      const offY = e.clientY - r.top;
      this.sel.dragging = true;
      document.body.classList.add("is-dragging");
      const move = (ev) => {
        const w = el.offsetWidth;
        const h = el.offsetHeight;
        const x = Math.min(Math.max(4, ev.clientX - offX), Math.max(4, window.innerWidth - w - 4));
        const y = Math.min(Math.max(4, ev.clientY - offY), Math.max(4, window.innerHeight - h - 4));
        this.sel.x = x;
        this.sel.y = y;
        this.sel.style = { left: x + "px", top: y + "px" };
      };
      const up = () => {
        this.sel.dragging = false;
        document.body.classList.remove("is-dragging");
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        window.removeEventListener("pointercancel", up);
      };
      // 监听挂在 window 上：鼠标甩出浮框（甚至甩出窗口）也不会丢事件
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
      window.addEventListener("pointercancel", up);
    },

    keepSelInView() {
      this.$nextTick(() => {
        const el = document.querySelector(".sel-pop");
        if (!el) return;
        const r = el.getBoundingClientRect();
        let left = r.left;
        let top = r.top;
        if (r.bottom > window.innerHeight - 8) top = Math.max(8, window.innerHeight - r.height - 8);
        if (r.right > window.innerWidth - 8) left = Math.max(8, window.innerWidth - r.width - 8);
        if (left !== r.left || top !== r.top) {
          this.sel.x = left;
          this.sel.y = top;
          this.sel.style = { left: left + "px", top: top + "px" };
        }
      });
    },

    // 扫描件整页翻译：页面没有词级文本层，划词走不通，改由服务端按段落顺序取该页
    // chunk 文本送翻译。译文复用划词浮层展示（可拖动、可滚动），不另造一个弹窗。
    async translatePage() {
      const doc = this.activeDoc;
      if (!doc || this.tl.zhLoading) return;
      const page = this.page;
      this.tl.zhLoading = true;
      try {
        const r = await fetch(`/api/documents/${doc.id}/page/${page}/translate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        }).then((x) => x.json());
        if (!r.ok) {
          ElementPlus.ElMessage.error(r.error || "整页翻译失败");
          return;
        }
        this.sel = {
          visible: true,
          loading: false,
          dragging: false,
          title: `整页翻译 · p${page}`,
          src: r.en || "",
          zh: r.zh,
          truncated: false,
          style: { left: Math.max(8, (window.innerWidth - 320) / 2) + "px", top: "104px" },
        };
        // 少数段落模型会漏译；如实报数，别让用户以为整页都译完了
        if (r.missing) ElementPlus.ElMessage.warning(`该页有 ${r.missing} 段未译出，可稍后重试`);
        this.keepSelInView();
      } catch (e) {
        ElementPlus.ElMessage.error("整页翻译请求失败，请检查服务");
      } finally {
        this.tl.zhLoading = false;
      }
    },

    onImgError(p) {
      this.failedPages = { ...this.failedPages, [p]: true };
      if (p !== this.page) return;   // 别的页失败不影响当前阅读，等滚过去再说
      this.imgFailed = true;
      // 顺手把文本层清掉：页图都没出来，叠加一层透明文字只会更混乱
      this.tl = { ...this.tl, words: [], sents: [], loaded: false };
    },

    retryImg() {
      this.imgFailed = false;
      this.failedPages = {};
      this.imgNonce += 1;
    },

    onImgLoad(p) {
      if (p !== this.page) return;
      this.imgFailed = false;
      // 已存在的高亮在换页/缩放后需要按新尺寸重算
      this.highlights = this.highlights.map((h) => ({
        ...h,
        style: h.pt ? this.rectStyle(h.pt) : this.boxStyle(h.bbox),
      }));
      // 文本层按 pt 布局，缩放比例只能等图片真正渲染出来才知道
      this.syncTextScale();
    },

    /** pt 矩形 → 相对页面的百分比（高亮层与页图同尺寸，用百分比就不怕缩放） */
    rectStyle(pt) {
      const meta = this.pageSizes[this.page];
      if (!meta || !pt) return { display: "none" };
      return {
        left: (pt.x / meta.width) * 100 + "%",
        top: (pt.y / meta.height) * 100 + "%",
        width: (pt.w / meta.width) * 100 + "%",
        height: (pt.h / meta.height) * 100 + "%",
      };
    },

    /**
     * 计算一次证据点击该画哪些框。
     *
     * 目标：句级精确。旧实现直接拿 chunk 的 bbox 画一个矩形——chunk 通常就是一整段
     * （实测 bbox 高 94pt ≈ 7 行），于是整块正文被涂黄，既挡字也看不出重点。
     * 现在用页面的词级文本层：把关键句的每个词找出来，按行聚成小框，
     * 句首从行中间开始、句尾到该行最后一个词为止。
     *
     * 退化顺序：关键句 → 整段文字 → chunk bbox（扫描件无文本层时才走最后这步）。
     */
    buildHighlights(ev) {
      const arr = Array.isArray(ev.bbox) ? ev.bbox : String(ev.bbox || "").split(",").map(Number);
      const bbox = arr.length === 4 && arr.every((v) => Number.isFinite(v)) ? arr : null;
      const text = ev.text || "";
      const words = this.tl.page === this.page && this.tl.words.length ? this.tl.words : [];

      let rects = [];
      if (bbox && words.length) {
        const spans = ev.focus && ev.focus.length ? ev.focus : (text ? [text] : []);
        // 没有文字（正文里的 p7 ▸ 锚点只带坐标）时，退一步按"bbox 内的所有词"
        // 逐行画：虽然还是整段，但至少是贴着行的多条，不会糊成一块。
        rects = spans.length
          ? this.textRects(words, bbox, spans)
          : this.areaRects(words, bbox);
        // 文字对不上（版本不同、连字符断词太多）时再退一步：仍按 bbox 内的词逐行画，
        // 只要页面有词级坐标，就绝不拿一个大矩形糊上去。
        if (!rects.length) rects = this.areaRects(words, bbox);
      }
      if (!rects.length) {
        // 无文本层（扫描件）或文字对不上：退回整块 bbox，但标 approx，
        // 用虚线边框如实表示"这是区块级范围，不是句子级"。
        return bbox
          ? [{ bbox, pt: null, approx: true, text, style: this.boxStyle(bbox) }]
          : [];
      }
      return rects.map((pt) => ({ pt, bbox: null, approx: false, text, style: this.rectStyle(pt) }));
    },

    /**
     * bbox 内所有词 → 逐行矩形。用于没有文字内容的定位（正文锚点 p7 ▸、
     * 或证据文本与页面版本对不上），保证"至少是逐行"而不是一整块。
     */
    areaRects(words, bbox) {
      const [x0, y0, x1, y1] = bbox;
      const pad = 2;
      const idx = [];
      for (let i = 0; i < words.length; i++) {
        const w = words[i];
        const cx = w.x + w.w / 2;
        const cy = w.y + w.h / 2;
        if (cx < x0 - pad || cx > x1 + pad || cy < y0 - pad || cy > y1 + pad) continue;
        idx.push(i);
      }
      if (idx.length < 3) return [];
      return lineRects(words, idx);
    },

    /**
     * 在一页的词级文本层里定位若干句子，返回每行一个的矩形（pt）。
     * 只在 chunk bbox 范围内找词：同一句话在摘要和正文里可能都出现，
     * 不限定范围会标到另一处去。
     */
    textRects(words, bbox, spans) {
      const [x0, y0, x1, y1] = bbox;
      const pad = 2;
      const inside = [];
      for (const w of words) {
        const cx = w.x + w.w / 2;
        const cy = w.y + w.h / 2;
        if (cx < x0 - pad || cx > x1 + pad || cy < y0 - pad || cy > y1 + pad) continue;
        const tok = normTok(w.t);
        if (!tok) continue;
        inside.push({ ...w, tok });
      }
      if (inside.length < 3) return [];

      const out = [];
      const seen = new Set();
      for (const span of spans) {
        const toks = String(span || "").toLowerCase().split(/\s+/).map(normTok).filter(Boolean);
        if (!toks.length) continue;

        // 贪心顺序对齐：同时支持跨行连字符断词（"in-" + "spired" ↔ "inspired"、
        // "imple-" + "mented" ↔ "implemented"）及双向词合并，避免高亮出现白洞。
        const hit = [];
        let pi = 0;
        for (let ti = 0; ti < toks.length; ti++) {
          const t = toks[ti];
          const lim = Math.min(inside.length, pi + 40);
          for (let k = pi; k < lim; k++) {
            if (inside[k].tok === t) {
              hit.push(k);
              pi = k + 1;
              break;
            }
            // 页面上因换行被 "-" 拆成两词（in- / spired），检索文本已合并为 inspired
            if (k + 1 < inside.length && (inside[k].tok + inside[k + 1].tok) === t) {
              hit.push(k, k + 1);
              pi = k + 2;
              break;
            }
            // 反向：检索文本拆成两词（如 "in-" "spired"），页面词层已合并成一词
            if (ti + 1 < toks.length && inside[k].tok === (t + toks[ti + 1])) {
              hit.push(k);
              pi = k + 1;
              ti += 1;
              break;
            }
          }
        }
        // 命中太少说明这段文字并不在这块区域（或版本不一致），宁可不画也不乱画
        if (hit.length < Math.min(4, Math.max(2, Math.floor(toks.length * 0.3)))) continue;

        // 补齐句内 ≤3 个词的零星未命中空洞（如跨行连字符残片、公式符号、"e.g."），
        // 只在首尾已命中词之间补全，绝不越过句子起止边界。
        const filled = [hit[0]];
        for (let m = 1; m < hit.length; m++) {
          const prevIdx = hit[m - 1];
          const curIdx = hit[m];
          if (curIdx - prevIdx > 1 && curIdx - prevIdx <= 4) {
            for (let g = prevIdx + 1; g < curIdx; g++) filled.push(g);
          }
          filled.push(curIdx);
        }

        for (const r of lineRects(inside, filled)) {
          const key = [Math.round(r.x), Math.round(r.y), Math.round(r.w), Math.round(r.h)].join(",");
          if (seen.has(key)) continue;
          seen.add(key);
          out.push(r);
        }
      }
      return out;
    },

    boxStyle(bbox) {
      const meta = this.pageSizes[this.page];
      if (!meta || !bbox) return { display: "none" };
      // bbox 有两个来源：检索证据给的是数组，数据库/老接口可能是 "x0,y0,x1,y1" 字符串。
      // 对字符串直接解构会拿到一个个字符（"1","0","8"...），算出 1% 宽的畸形框，
      // 所以这里统一先归一化成数字数组，非有限值直接不显示。
      const arr = Array.isArray(bbox) ? bbox : String(bbox).split(",").map(Number);
      const [x0, y0, x1, y1] = arr;
      if (![x0, y0, x1, y1].every((v) => Number.isFinite(v))) return { display: "none" };
      return {
        left: (x0 / meta.width) * 100 + "%",
        top: (y0 / meta.height) * 100 + "%",
        width: Math.max(((x1 - x0) / meta.width) * 100, 0.6) + "%",
        height: Math.max(((y1 - y0) / meta.height) * 100, 0.4) + "%",
      };
    },

    /** 用「页码 + 坐标」回查这次回答里的证据，拿到它属于哪篇文献、原文是哪几句。 */
    evidenceAt(page, bbox) {
      const near = (a, b) => Math.abs(a - b) <= 2;
      for (const m of this.messages) {
        for (const e of m.evidence || []) {
          if (e.page !== page || !Array.isArray(e.bbox) || e.bbox.length !== 4) continue;
          if (near(e.bbox[0], bbox[0]) && near(e.bbox[1], bbox[1])
              && near(e.bbox[2], bbox[2]) && near(e.bbox[3], bbox[3])) return e;
        }
      }
      return null;
    },

    async jump(ev) {
      if (ev.doc_id && (!this.activeDoc || this.activeDoc.id !== ev.doc_id)) {
        const d = this.docs.find((x) => x.id === ev.doc_id);
        if (d) await this.openDoc(d);
      }
      this.page = ev.page;
      // 跳页不走 goPage，这里要自己把文本层换成目标页，否则会残留上一页的文字。
      // 必须 await：句级高亮要用这一页的词级坐标，文本层没到位就只能退回大矩形。
      if (this.tl.page !== this.page || !this.tl.loaded) await this.loadTextLayer();
      await nextTick();
      // 连续滚动下目标页可能隔了几十屏：先无动画落到那一页，再按高亮位置微调。
      // 直接对高亮做 smooth 会看到滚动条横穿整篇文档，观感很差。
      this.scrollToPage(this.page, false);
      await nextTick();
      this.highlights = this.buildHighlights(ev);
      // 必须滚到"高亮框"而不是滚整个阅读区：参考文献条目常在页面底部，
      // 只让阅读区进入视口的话目标仍在视野外，用户会以为跳转失败了（实测如此）。
      // 这里用 rect 差值直接算滚动量，不依赖 offsetParent 与 scrollIntoView 的实现差异。
      await nextTick();
      const stage = document.querySelector(".page-stage");
      const boxes = stage ? Array.from(stage.querySelectorAll(".hl")) : [];
      if (stage && boxes.length) {
        const sr = stage.getBoundingClientRect();
        const rects = boxes.map((b) => b.getBoundingClientRect());
        const top = Math.min(...rects.map((r) => r.top));
        const bottom = Math.max(...rects.map((r) => r.bottom));
        // 一句话被拆成多行时，按整组的中心对齐；组高超过视口时留 24px 顶部余量
        const delta = top - sr.top - Math.max(24, (stage.clientHeight - (bottom - top)) / 2);
        stage.scrollTo({ top: Math.max(0, stage.scrollTop + delta), behavior: "smooth" });
      }
    },

    /**
     * 点击推荐问题：先把"范围"和"当前文献"摆到这条问题的前提上，再提问。
     * 就着手上的范围直接问，等于把一个必错的组合交给用户。
     *   · 带 doc 的（前三条）→ 切到那篇原文再问，库里没有就退回跨库；
     *   · 不带 doc 的（第 4 条）→ 强制跨库，否则一定在无关文献里检索。
     */
    saveChatState() {
      try {
        const keep = this.messages.slice(-16).map((m) => ({
          id: m.id,
          role: m.role,
          kind: m.kind || "",
          text: m.text || "",
          rawText: m.rawText || m._raw || "",
          html: m.html || "",
          meta: m.meta || "",
          evidence: (m.evidence || []).slice(0, 14),
          verify: m.verify || {},
          avlFixed: !!m.avlFixed,
          thinking: (m.thinking || []).slice(0, 8),
          showAllEv: false,
        }));
        const cur = this.chatSessions.find((s) => s.id === this.chatActiveId);
        if (cur) {
          cur.messages = keep;
          const firstUser = keep.find((m) => m.role === "user" && (m.rawText || "").trim());
          if (firstUser) cur.title = firstUser.rawText.trim().slice(0, 18);
          cur.updatedAt = Date.now();
        }
        localStorage.setItem("sciagent.chat.sessions.v2", JSON.stringify({
          activeId: this.chatActiveId,
          sessions: this.chatSessions.slice(0, 10),
        }));
      } catch (e) {
        /* 隐私模式或配额满时静默忽略 */
      }
    },

    _hydrateChatMsgs(arr) {
      const list = (Array.isArray(arr) ? arr : []).map((m) => reactive({
        ...m,
        id: m.id || ++this.msgSeq,
        reasonText: "",
        reasonChars: 0,
        reasonOpen: false,
        showAllEv: false,
      }));
      if (list.length) {
        this.msgSeq = Math.max(this.msgSeq, ...list.map((m) => Number(m.id) || 0));
      }
      return list;
    },

    restoreChatState() {
      try {
        const rawV2 = localStorage.getItem("sciagent.chat.sessions.v2");
        if (rawV2) {
          const parsed = JSON.parse(rawV2);
          if (parsed && Array.isArray(parsed.sessions) && parsed.sessions.length) {
            this.chatSessions = parsed.sessions;
            const target = this.chatSessions.find((s) => s.id === parsed.activeId) || this.chatSessions[0];
            this.chatActiveId = target.id;
            this.messages = this._hydrateChatMsgs(target.messages);
            return;
          }
        }
        let legacy = [];
        const rawV1 = localStorage.getItem("sciagent.chat.v1");
        if (rawV1) {
          const arr = JSON.parse(rawV1);
          if (Array.isArray(arr) && arr.length) legacy = arr;
        }
        const firstUser = legacy.find((m) => m.role === "user" && (m.rawText || "").trim());
        const s0 = {
          id: "c_" + Date.now().toString(36),
          title: firstUser ? firstUser.rawText.trim().slice(0, 18) : "对话 1",
          updatedAt: Date.now(),
          messages: legacy,
        };
        this.chatSessions = [s0];
        this.chatActiveId = s0.id;
        this.messages = this._hydrateChatMsgs(legacy);
      } catch (e) {
        const s0 = { id: "c_" + Date.now().toString(36), title: "对话 1", updatedAt: Date.now(), messages: [] };
        this.chatSessions = [s0];
        this.chatActiveId = s0.id;
        this.messages = [];
      }
    },

    newChatSession() {
      if (this.loading) {
        ElementPlus.ElMessage.warning("请等待当前回答完成后再新开对话");
        return;
      }
      this.saveChatState();
      const idx = this.chatSessions.length + 1;
      const s = {
        id: "c_" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5),
        title: `对话 ${idx}`,
        updatedAt: Date.now(),
        messages: [],
      };
      this.chatSessions.push(s);
      this.chatActiveId = s.id;
      this.messages = [];
      this.chatSessPop = false;
      this.saveChatState();
    },

    switchChatSession(id) {
      this.chatSessPop = false;
      if (id === this.chatActiveId) return;
      if (this.loading) {
        ElementPlus.ElMessage.warning("正在生成回答，请稍后再切换对话");
        return;
      }
      this.saveChatState();
      const target = this.chatSessions.find((s) => s.id === id);
      if (!target) return;
      this.chatActiveId = target.id;
      this.messages = this._hydrateChatMsgs(target.messages);
      this.scrollChat();
    },

    closeChatSession(id) {
      if (this.chatSessions.length <= 1) return;
      if (this.loading && id === this.chatActiveId) {
        ElementPlus.ElMessage.warning("正在生成回答，无法关闭当前对话");
        return;
      }
      const idx = this.chatSessions.findIndex((s) => s.id === id);
      if (idx < 0) return;
      this.chatSessions.splice(idx, 1);
      if (id === this.chatActiveId) {
        const next = this.chatSessions[Math.max(0, idx - 1)] || this.chatSessions[0];
        this.chatActiveId = next.id;
        this.messages = this._hydrateChatMsgs(next.messages);
      }
      this.saveChatState();
    },

    /* ---------------- 全界面缩放控制（写作 / 问答 / 图谱） ---------------- */
    restoreZooms() {
      try {
        const z = JSON.parse(localStorage.getItem("sciagent.zooms.v1") || "{}");
        if (z.write >= 80 && z.write <= 140) this.writeZoom = z.write;
        if (z.chat >= 85 && z.chat <= 135) this.chatZoom = z.chat;
        if (z.graph >= 60 && z.graph <= 180) this.graphZoom = z.graph;
      } catch (e) { /* ignore */ }
    },
    saveZooms() {
      try {
        localStorage.setItem("sciagent.zooms.v1", JSON.stringify({
          write: this.writeZoom, chat: this.chatZoom, graph: this.graphZoom,
        }));
      } catch (e) { /* ignore */ }
    },
    setWriteZoom(v) {
      this.writeZoom = Math.max(80, Math.min(140, Math.round(v)));
      this.saveZooms();
    },
    setChatZoom(v) {
      this.chatZoom = Math.max(85, Math.min(135, Math.round(v)));
      this.saveZooms();
    },
    setGraphZoom(v) {
      this.graphZoom = Math.max(60, Math.min(180, Math.round(v)));
      this.saveZooms();
      if (_chart && this.centerView === "graph") {
        _chart.setOption({ series: [{ zoom: Number(((this.graphZoom / 100) * 0.74).toFixed(2)) }] });
      }
    },

    openAutoFullTranslate() {
      const d = this.activeDoc;
      if (!d) return;
      const sample = `${d.title || ""} ${d.abstract || ""}`;
      const zhN = (sample.match(/[\u4e00-\u9fff]/g) || []).length;
      if (zhN >= 10) {
        ElementPlus.ElMessage.info("识别到当前为中文论文，已打开整篇译英");
        this.openEn();
      } else {
        ElementPlus.ElMessage.info("识别到当前为英文论文，已打开整篇译中文");
        this.openZh();
      }
    },

    async translateWriteEn() {
      const text = (this.wt.src || "").trim();
      if (!text) {
        ElementPlus.ElMessage.warning("请先粘贴需要翻译的中文或英文摘要/段落");
        return;
      }
      if (this.wt.loading) return;
      this.wt.loading = true;
      this.wt.error = "";
      try {
        const style = this.wt.style || "polish";
        const targetLang = this.wtDetectedTarget;
        const r = await fetch("/api/translate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, to: targetLang, style }),
        }).then((x) => x.json());
        const outText = r && (r.translation || r.text || r.zh);
        if (r && r.ok !== false && outText) {
          this.wt.dir = targetLang;
          this.wt.out = outText;
          const dirLabel = targetLang === "zh" ? "EN→ZH" : "ZH→EN";
          this.pushWriteHistory(
            "translate",
            text.slice(0, 36),
            `${dirLabel} · ${style === "polish" ? "学术润色" : "标准直译"} · 原文 ${text.length} / 译文 ${outText.length} 字符`,
            { src: text, out: outText, style, dir: targetLang }
          );
          this.saveWriteSessions();
        } else {
          this.wt.error = (r && (r.error || r.detail)) || "翻译失败，请重试";
          ElementPlus.ElMessage.error(this.wt.error);
        }
      } catch (e) {
        this.wt.error = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wt.error);
      } finally {
        this.wt.loading = false;
      }
    },

    recentChatHistory() {
      // 提取最近历史问答并附带 scope_tag（scope / doc_ids / doc_titles），供后端按当前文献作用域隔离记忆
      const out = [];
      for (const m of this.messages) {
        const text = (m.rawText || m._raw || "").trim();
        if (!text) continue;
        if (m.role === "user" || m.role === "assistant") {
          const item = { role: m.role, content: text.slice(0, 260) };
          if (m.scope) item.scope = m.scope;
          if (Array.isArray(m.doc_ids)) item.doc_ids = m.doc_ids;
          if (Array.isArray(m.doc_titles)) item.doc_titles = m.doc_titles;
          out.push(item);
        }
      }
      // 去掉刚刚 push 进去的当前用户提问本身
      if (out.length && out[out.length - 1].role === "user") out.pop();
      return out.slice(-16);
    },

    citedEvidence(m) {
      const evs = (m && m.evidence) || [];
      const cited = evs.filter((e) => e && e.cited);
      // 若回答未写 [n] 编号（例如纯拒答或旧缓存），默认展示前 3 条，其余折叠
      return cited.length ? cited : evs.slice(0, 3);
    },

    uncitedEvidence(m) {
      const evs = (m && m.evidence) || [];
      const cited = evs.filter((e) => e && e.cited);
      return cited.length ? evs.filter((e) => e && !e.cited) : evs.slice(3);
    },

    stopAsk() {
      if (this._chatAbort) {
        try { this._chatAbort.abort(); } catch (e) { /* ignore */ }
        this._chatAbort = null;
      }
    },

    askAboutSelection() {
      const quote = (this.sel && this.sel.src ? this.sel.src : "").trim();
      if (!quote) return;
      this.sel.visible = false;
      this.multiDocPop = false;
      if (this.rightCollapsed) this.toggleRightPane();
      if (this.activeDoc && this.scope !== "doc") {
        this.scope = "doc";
        this.onScopeChange("doc");
      } else if (this.activeDoc) {
        this.scope = "doc";
      }
      this.mobilePane = "qa";
      const snippet = quote.length > 360 ? quote.slice(0, 360) + "…" : quote;
      this.ask(`请结合当前论文上下文，通俗解释下面这段内容（含关键术语或公式含义）：\n\n> ${snippet}`);
    },

    resizeAskInput() {
      const el = this.$refs.askInput;
      if (!el) return;
      el.style.height = "auto";
      const maxH = 116;
      const nextH = Math.min(el.scrollHeight, maxH);
      el.style.height = nextH + "px";
      el.style.overflowY = el.scrollHeight > maxH ? "auto" : "hidden";
    },

    onAskKeydown(e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        this.ask();
      }
    },

    async ask(text) {
      const q = (text || this.question || "").trim();
      if (!q || this.loading) return;
      this.question = "";
      this.$nextTick(() => this.resizeAskInput());
      const curIds = this.docIdsFor();
      const curTitles = curIds.map((id) => {
        const found = (this.docs || []).find((d) => d.id === id);
        return found ? (found.title || found.filename || "").slice(0, 32) : "";
      }).filter(Boolean);
      this.messages.push({
        id: ++this.msgSeq, role: "user", rawText: q, html: mdToHtml(q),
        scope: this.scope, doc_ids: [...curIds], doc_titles: curTitles,
      });
      this.scrollChat();
      if (this.streamMode) return this.askStream(q);
      this.loading = true;

      // 检索范围：勾选了文献就用勾选的；否则按"当前文献"限定时只用正在读的那篇。
      // 没有这个约束，库内 37 篇时问"这篇论文的第六作者"会被别的文献抢答。
      let docIds = this.docIdsFor();
      const t0 = Date.now();
      // 在发请求这一刻把路由钉下来：等 30 秒本地出完答案时，用户可能已经把开关切回云端，
      // 那一刻的 this.askRoute 不能代表"这条回答是谁答的"
      const askedRoute = this.askRoute;
      const askedMode = this.thinkMode;
      const routeDec = this.resolveThinking(q, askedRoute);
      const history = this.recentChatHistory();
      try {
        const ctrl = new AbortController();
        this._chatAbort = ctrl;
        const r = await fetch("/api/chat", {
          method: "POST",
          signal: ctrl.signal,
          headers: { "Content-Type": "application/json", ...this.routeHeader(askedRoute) },
          // 本地 3B 没有思维链，后端也会把 deep 收敛成 false
          body: JSON.stringify({ question: q, doc_ids: docIds, mode: "qa", history,
                                 thinking: routeDec.deep }),
        }).then((x) => x.json());

        this.messages.push(reactive({
          id: ++this.msgSeq,
          role: "assistant",
          rawText: r.raw_answer || r.answer || "",
          html: mdToHtml(r.answer || "（无返回）"),
          evidence: r.evidence || [],
          scope: this.scope, doc_ids: [...curIds], doc_titles: curTitles,
          showAllEv: false,
          verify: r.verify || {},
          trace: r.trace || [],
          meta: this.modeLabel(((Date.now() - t0) / 1000).toFixed(1),
                               { route: askedRoute, thinking: routeDec.deep, autoMode: askedMode === "auto" }),
        }));
      } catch (e) {
        if (e && e.name === "AbortError") {
          this.messages.push({ id: ++this.msgSeq, role: "assistant", html: mdToHtml("（已手动停止生成）") });
        } else {
          this.messages.push({ id: ++this.msgSeq, role: "assistant", html: "请求失败：" + e });
        }
      } finally {
        this._chatAbort = null;
        this.loading = false;
        this.saveChatState();
        this.scrollChat();
      }
    },

    /// 删除单条消息（提问或回答）。
    /// 生成中禁删：流式回答还在往这条 msg 上写，删掉之后再写就是往已卸载的节点上写，
    /// 轻则报错重则整条流断掉。
    delMsg(i) {
      if (this.loading) {
        ElementPlus.ElMessage.warning("正在生成回答，等这一轮结束再删");
        return;
      }
      const m = this.messages[i];
      if (!m) return;
      this.messages.splice(i, 1);
      this.saveChatState();
      ElementPlus.ElMessage({
        message: m.role === "user" ? "已删除这条提问" : "已删除这条回答",
        type: "info", duration: 1200,
      });
    },

    /// 清空整个对话。聊天记录只存在内存里（刷新即空），所以这里不做二次存储，
    /// 只清数组；确认框是为了防手滑——一次删掉几十条回答没法找回。
    async clearChat() {
      if (!this.messages.length) return;
      if (this.loading) {
        ElementPlus.ElMessage.warning("正在生成回答，等这一轮结束再清空");
        return;
      }
      const n = this.messages.length;
      try {
        await ElementPlus.ElMessageBox.confirm(
          `将删除当前对话的全部 ${n} 条记录（提问与回答）。\n清空后将同时移除本地浏览器缓存记录。`,
          "清空对话",
          { type: "warning", confirmButtonText: "全部删除", cancelButtonText: "取消" }
        );
      } catch (e) {
        return;
      }
      this.messages.splice(0, this.messages.length);
      this.saveChatState();
      this.scrollChat();
      ElementPlus.ElMessage({ message: `已清空 ${n} 条记录`, type: "success", duration: 1500 });
    },

    /// 一键切换云 / 纯本地。
    /// 切换是全局的（影响所有人、下一次提问立即生效），所以失败时必须把开关拨回去，
    /// 否则界面显示"离线"而实际还在云端，比不提供开关更糟。
    async toggleOffline(want) {
      if (this.offlineSwitching) return;
      this.offlineSwitching = true;
      try {
        const r = await fetch("/api/system/mode", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: want ? "offline" : "cloud" }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || ("HTTP " + r.status));
        this.offlineMode = data.mode === "offline";
        this.offlineInfo = data.offline || {};
        this.info.mode = data.mode;
        if (this.offlineMode) this.askRoute = "local";
        ElementPlus.ElMessage({
          message: this.offlineMode
            ? "已切到纯本地：检索与生成本机完成，断网仍可用"
            : "已切回云端：检索与生成恢复正常",
          type: "success", duration: 2200,
        });
      } catch (e) {
        this.offlineMode = !want;      // 拨回原状态
        ElementPlus.ElMessage.error("切换失败：" + e.message);
      } finally {
        this.offlineSwitching = false;
      }
    },

    /**
     * Cost-Aware 自适应推理路由（基于 SciBench-30 & LongDoc-20 实测边界）：
     * - 本地 3B：强制快速（无思维链）
     * - 跨篇对比 / 多选：自动快速（实测省时 6× 且不降准）
     * - 单篇 ≥100 页超长文献，或 ≥25 页中长篇 + 公式/复杂度/推导题：自动深思（通过率 +20%）
     * - 其余短文/查值/作者：自动快速（100% 数值零幻觉，3–5s 直出）
     */
    resolveThinking(q, routeOverride) {
      const route = routeOverride || this.askRoute;
      if (route === "local") {
        return { deep: false, reason: "本地 3B 无思维链，已收敛为快速模式" };
      }
      if (this.thinkMode === "fast") return { deep: false, reason: "手动快速模式" };
      if (this.thinkMode === "deep") return { deep: true, reason: "手动深思模式" };

      const text = (q || "").trim();
      const isCompare = (this.scope === "multi" && this.selection.length >= 2) || this.scope === "all"
        || /对比|比较|区别|差异|演进|\bvs\.?\b|\bcompare\b/i.test(text);
      if (isCompare) {
        return { deep: false, reason: "检测到跨篇/全库对比场景，自动启用「快速」以提速" };
      }
      const pages = (this.activeDoc && Number(this.activeDoc.page_count)) || 0;
      if (pages >= 100) {
        return { deep: true, reason: `检测到 ${pages} 页超长文献，自动启用「深思」` };
      }
      const isReasoningQ = /公式|推导|复杂度|证明|机制|原理|消融|为什么|归纳|总结|局限|\bO\(|how\s+does|why\b/i.test(text);
      if (pages >= 25 && isReasoningQ) {
        return { deep: true, reason: `检测到中长篇（${pages} 页）推理/公式题，自动启用「深思」` };
      }
      return {
        deep: false,
        reason: pages ? `单篇 ${pages} 页常规查值/阅读，自动启用「快速」直出` : "常规问答，自动启用「快速」直出",
      };
    },

    toggleThink() {
      if (this.askRoute === "local" || this.localOfflineUi) {
        this.alertLocalUnavailable("深思推理模式");
        return;
      }
      const order = ["auto", "fast", "deep"];
      const next = order[(order.indexOf(this.thinkMode) + 1) % order.length];
      this.thinkMode = next;
      const tipMap = {
        auto: "已切换为「自动路由」· 短文/对比走快速，百页长文或公式推理自动深思",
        fast: "已切换为「快速模式」· 精简推理直出（3–5s）",
        deep: "已开启「深思模式」· 展示思维链推理与数值核验",
      };
      const tip = tipMap[next];
      if (this.messages.length) {
        this.pushSystemNotice("mode", tip);
      } else {
        ElementPlus.ElMessage({ message: tip, type: "info", duration: 2400 });
      }
    },

    // 标签显示在回答上方。把耗时写出来是有意的：让"深思换到了什么"变成看得见的东西
    // 带上"本地"二字同样是有意的：切到本地后的回答要能自证是本地跑的，否则截图里
    // 云端和本地长得一模一样，加分项等于没做。
    modeLabel(seconds, meta) {
      const local = meta && meta.route === "local" ? " · 本地" : "";
      // 本地没有深思：即使开关还停在"深思"，标签也只写"快速"，否则截图会自相矛盾
      const deep = local
        ? false
        : (meta && typeof meta.thinking === "boolean" ? meta.thinking : this.thinkMode === "deep");
      const prefix = !local && meta && meta.autoMode ? "自动·" : "";
      return `${prefix}${deep ? "深思" : "快速"}${local} · ${seconds}s`;
    },

    // 切换"这一问"的后端。刻意不写后端全局配置：全局路由是全站共享的，
    // 页面上点一下就把所有人（包括公网访客）的模型换掉，既不对也没法回滚。
    async setAskRoute(route) {
      if (route === this.askRoute) return;
      if (route === "local") {
        // 再探一次：用户可能刚关掉 Ollama 或改了模型名，10 秒缓存里的旧结论会让
        // "按钮还在，一问就报错"重新出现。
        const fresh = await fetch("/api/system/info").then((x) => x.json()).catch(() => null);
        if (fresh && fresh.local) this.info.local = fresh.local;
        if (!this.localReady) {
          this.askRoute = "cloud";
          ElementPlus.ElMessage.warning(
            (this.info.local && this.info.local.reason) || "本地模型不可用，已保持云端");
          return;
        }
        // 顶栏合并成一个控件后，「本地 3B」不只是换个生成模型：检索用的向量表、
        // 重排也要一起切到本机，否则断网时检索那一层还在发网络请求，"能用"就落空。
        if (!this.offlineMode) await this.toggleOffline(true);
        ElementPlus.ElMessage.info(
          `已切到本地 ${this.info.local.model}：检索与生成都在本机，断网可用；`
          + `3B 出字约 6 字/秒，长答案要等 30 秒左右`
          + (this.thinkMode === "deep" ? "；本地没有思维链，深思已临时关闭" : ""));
      } else if (this.offlineMode) {
        await this.toggleOffline(false);
      }
      this.askRoute = route;
      if (this.messages.length) {
        const label = route === "local"
          ? `本地模型（${(this.info.local && this.info.local.model) || "3B"} · 离线）`
          : `云端模型（${(this.info.llm && this.info.llm.model) || "云端"}）`;
        this.pushSystemNotice("route", `已切换推理引擎：${label}`);
      }
    },

    // 明确告诉后端"这一问走哪"。只在两边不一致时才发头：一致时保持空请求，
    // 线上抓包看到的默认流量与改动前完全一样，排查时不会多一个变量。
    routeHeader(route) {
      const global = (this.info.llm && this.info.llm.route) || "";
      return route && route !== global ? { "X-LLM-Route": route } : {};
    },

    docIdsFor() {
      // 对比不再由开关控制：严格遵循 scope（doc=单篇 / multi=已选 / all=全库）
      if (this.scope === "doc") {
        return this.activeDoc ? [this.activeDoc.id] : [];
      }
      if (this.scope === "multi") {
        return [...this.selection];
      }
      return [];
    },

    /* SSE 流式问答：thinking 事件渲染为思考时间线，token 事件逐字追加。
     * 不套 JSON 包裹，所以拿到的是模型真实 delta；done 事件再补证据与校验。 */
    async askStream(q) {
      // 必须是 reactive：push 进 this.messages 之后，模板渲染读的是数组里的代理，
      // 而我们手里这个变量是原始对象——直接改原始对象的属性不会触发重新渲染，
      // 所有中间态（逐字正文、推理增量、阶段状态）都会被吞掉，直到 done 时才
      // 因为 loading 变化一次性画出来。这正是"流式看不出来"的真正原因。
      const msg = reactive({
        id: ++this.msgSeq,
        role: "assistant", rawText: "", html: "", evidence: [], showAllEv: false, verify: {}, trace: [], thinking: [],
        // 推理原文（深思模式下模型真的在想什么），逐段追加；完成前默认展开
        reasonText: "", reasonChars: 0, reasonOpen: true,
        _raw: "", _timer: null,
        scope: this.scope,
        doc_ids: this.docIdsFor(),
        doc_titles: this.docIdsFor().map((id) => {
          const found = (this.docs || []).find((d) => d.id === id);
          return found ? (found.title || found.filename || "").slice(0, 32) : "";
        }).filter(Boolean),
      });
      const history = this.recentChatHistory();
      this.messages.push(msg);
      this.loading = true;
      const t0 = Date.now();
      // 同 ask()：发请求那一刻钉住路由，标签才不会在等待期间被后来的切换改错
      const askedRoute = this.askRoute;
      const askedMode = this.thinkMode;
      const routeDec = this.resolveThinking(q, askedRoute);
      if (askedMode === "auto") {
        this.upsertThinking(msg, { stage: "route", text: routeDec.reason, state: "done" });
      }
      let raw = "";
      try {
        const ctrl = new AbortController();
        this._chatAbort = ctrl;
        const resp = await fetch("/api/chat/stream", {
          method: "POST",
          signal: ctrl.signal,
          headers: { "Content-Type": "application/json", ...this.routeHeader(askedRoute) },
          body: JSON.stringify({ question: q, doc_ids: this.docIdsFor(), mode: "qa", history,
                                 thinking: routeDec.deep,
                                 // 回归测试会设 window.__SCIAGENT_NO_CACHE=1：
                                 // 缓存命中的 token 事件是"回放"，测不出真实的流式链路
                                 no_cache: !!window.__SCIAGENT_NO_CACHE }),
        });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const reader = resp.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let cut;
          while ((cut = buf.indexOf("\n\n")) >= 0) {
            const line = buf.slice(0, cut).trim();
            buf = buf.slice(cut + 2);
            if (!line.startsWith("data: ")) continue;
            const payload = line.slice(6);
            if (payload === "[DONE]") continue;
            let ev;
            try { ev = JSON.parse(payload); } catch (e) { continue; }
            if (ev.event === "token") {
              raw += ev.text || "";
              msg._raw = raw;
              this.scheduleStream(msg);
            } else if (ev.event === "reason") {
              // 推理原文：直接追加，不走 Markdown（推理里没有结构化内容，
              // 逐段跑 md 解析只会拖慢刷新）
              msg.reasonText += ev.text || "";
              msg.reasonChars = ev.chars || msg.reasonText.length;
              this.scrollChat();
            } else if (ev.event === "thinking") {
              this.upsertThinking(msg, ev);
              this.scrollChat();
            } else if (ev.event === "done") {
              if (msg._timer) { clearTimeout(msg._timer); msg._timer = null; }
              msg.rawText = ev.raw_answer || ev.answer || raw;
              msg.html = mdToHtml(ev.answer || raw);
              msg.evidence = ev.evidence || [];
              msg.verify = ev.verify || {};
              msg.meta = this.modeLabel(((Date.now() - t0) / 1000).toFixed(1),
                                        { ...(ev.meta || {}), route: askedRoute, thinking: routeDec.deep, autoMode: askedMode === "auto" });
              // 答完就把推理收起来：它是过程，不是结论；要看还能再展开
              msg.reasonOpen = false;
            } else if (ev.event === "error") {
              if (msg._timer) { clearTimeout(msg._timer); msg._timer = null; }
              this.upsertThinking(msg, { stage: "error", text: ev.text, state: "done" });
              if (!msg.html) msg.html = mdToHtml("生成中断，已安全降级：" + ev.text);
            }
          }
        }
        if (!msg.html) msg.html = mdToHtml("（未收到有效内容）");
      } catch (e) {
        if (msg._timer) { clearTimeout(msg._timer); msg._timer = null; }
        if (e && e.name === "AbortError") {
          msg.rawText = raw;
          msg.html = mdToHtml((raw ? raw + "\n\n" : "") + "（已手动停止生成）");
          msg.reasonOpen = false;
        } else {
          this.upsertThinking(msg, { stage: "error", text: String(e), state: "done" });
          msg.html = mdToHtml("请求失败：" + e);
        }
      } finally {
        if (msg._timer) { clearTimeout(msg._timer); msg._timer = null; }
        this._chatAbort = null;
        this.loading = false;
        this.saveChatState();
        this.scrollChat();
      }
    },

    /// 阶段事件按 stage 归并：同一个阶段先"进行中"后"完成"，只占时间线上的一行，
    /// 否则检索那一行会变成两行重复的话。
    upsertThinking(msg, ev) {
      const LABEL = { route: "路由", plan: "规划", retrieve: "检索", read: "通读", depth: "深思",
                      depth_done: "推理", verify: "校验", avl_fix: "自纠", author_check: "核对",
                      expand: "图谱", gap_fill: "补检", toc: "目录",
                      generate: "生成", error: "错误" };
      const next = { stage: ev.stage, label: LABEL[ev.stage] || ev.stage,
                     text: ev.text || "", state: ev.state || "done" };
      const item = (msg.thinking || []).find((x) => x && x.stage === ev.stage);
      if (item) Object.assign(item, next);
      else msg.thinking.push(next);
    },

    /// 流式期间的渲染节流。
    ///
    /// 原来是"每个 token 重建整篇 Markdown"：38 个 token 在 0.9 秒里到齐，
    /// 浏览器把这些重排合并成一次绘制，肉眼看到的就变成"一下子全出来"。
    /// 现在改成 40ms 合并一次、且只做转义 + 换行（不跑 md 解析），
    /// 字才会真的一个个往外冒；收尾时再用 mdToHtml 定型（引用徽章、公式）。
    scheduleStream(msg) {
      if (msg._timer) return;
      msg._timer = setTimeout(() => {
        msg._timer = null;
        msg.html = '<p class="streaming">' + escHtml(msg._raw).replace(/\n/g, "<br>") + "</p>";
        this.scrollChat();
      }, 40);
    },

    async openTrash() {
      const r = await fetch("/api/documents/trash").then((x) => x.json());
      this.trash.items = r.items || [];
      this.trash.visible = true;
    },

    async restoreTrash(t) {
      const r = await fetch(`/api/documents/${t.doc_id}/restore?actor=ui`, { method: "POST" })
        .then((x) => x.json());
      if (r.ok) ElementPlus.ElMessage.success(r.message || "已恢复");
      else ElementPlus.ElMessage.error(r.error || "恢复失败");
      await this.openTrash();
      await this.loadDocs();
      await this.loadInfo();
    },

    // 彻底删除单条：二次确认 → DELETE。恢复靠的是磁盘上的 PDF，
    // 这一步把 PDF 也删了，所以确认文案必须写清"无法撤销"，不能只写"确定吗"。
    async purgeTrash(t) {
      const name = t.title || t.filename;
      try {
        await ElementPlus.ElMessageBox.confirm(
          `彻底删除《${name}》？磁盘上的 PDF 会一并删掉，之后连恢复的入口都没有了。`,
          "确认彻底删除",
          {
            type: "warning",
            confirmButtonText: "彻底删除",
            cancelButtonText: "取消",
            confirmButtonClass: "el-button--danger",
          }
        );
      } catch (e) {
        return;   // 用户取消
      }
      const r = await fetch(`/api/documents/trash/${t.doc_id}?actor=ui`, { method: "DELETE" })
        .then((x) => x.json())
        .catch((e) => ({ ok: false, error: String(e) }));
      if (r.ok) {
        ElementPlus.ElMessage.success(r.note ? `${r.message}（${r.note}）` : (r.message || "已彻底删除"));
      } else {
        ElementPlus.ElMessage.error(r.error || "彻底删除失败");
      }
      await this.openTrash();
      await this.loadDocs();
      await this.loadInfo();
      if (this.activeDoc && this.activeDoc.id === t.doc_id) this.activeDoc = null;
    },

    async purgeAllTrash() {
      const n = this.trash.items.length;
      if (!n) return;
      try {
        await ElementPlus.ElMessageBox.confirm(
          `清空回收站？这 ${n} 条记录和磁盘上的 PDF 都会被删掉，无法撤销。`,
          "确认清空回收站",
          {
            type: "warning",
            confirmButtonText: `删除全部 ${n} 条`,
            cancelButtonText: "取消",
            confirmButtonClass: "el-button--danger",
          }
        );
      } catch (e) {
        return;
      }
      this.trash.purging = true;
      try {
        const r = await fetch("/api/documents/trash/purge-all?actor=ui", { method: "POST" })
          .then((x) => x.json());
        if (r.ok) ElementPlus.ElMessage.success(r.message || "已清空回收站");
        else ElementPlus.ElMessage.warning(r.message || "部分记录未能删除");
        // 失败项逐条列出：静默吞掉会让人以为都删干净了
        (r.failed || []).slice(0, 3).forEach((f) => {
          ElementPlus.ElMessage.error(`${f.filename || f.doc_id}：${f.error}`);
        });
      } catch (e) {
        ElementPlus.ElMessage.error("清空失败：" + e);
      } finally {
        this.trash.purging = false;
      }
      await this.openTrash();
      await this.loadDocs();
      await this.loadInfo();
    },

    scrollChat() {
      nextTick(() => {
        const el = this.$refs.chatList;
        if (el) el.scrollTop = el.scrollHeight;
      });
    },

    toggleTree() {
      this.showTree = !this.showTree;
      this._resizeCanvases();
    },

    /* ---------------- 工作台视图切换与侧栏折叠（方案 A） ---------------- */
    _dismissFloatingPops() {
      this.hideHover(true);
      this.sel.visible = false;
      this.citePop.visible = false;
      this.anchorPop.visible = false;
    },

    _resizeCanvases() {
      const doResize = () => {
        if (this.centerView === "reader") {
          this.measureStage();
          this.syncTextScale();
        }
        if (this.centerView === "graph" && _chart) _chart.resize();
        if (_topoChart && this.$refs.topoChart && this.$refs.topoChart.clientWidth > 0) {
          _topoChart.resize({ width: this.$refs.topoChart.clientWidth });
        }
        if (_chartChart && this.$refs.chartChart && this.$refs.chartChart.clientWidth > 0) {
          _chartChart.resize({ width: this.$refs.chartChart.clientWidth });
        }
      };
      this.$nextTick(doResize);
      setTimeout(doResize, 180);
    },

    _refreshGlass() {
      this.$nextTick(() => {
        setTimeout(() => {
          if (window.LiquidGlassRefraction) window.LiquidGlassRefraction.refresh();
        }, 80);
      });
    },

    switchMainView(v) {
      if (this.localOfflineUi && v === "graph") {
        this.alertLocalUnavailable("引用图谱");
        return;
      }
      if (this.centerView === v) return;
      this._dismissFloatingPops();
      this.centerView = v;
      if (this.localOfflineUi && v === "write") {
        this.wr.tab = "translate";
      }
      this.onViewChange(v);
      this._refreshGlass();
    },

    toggleLeftPane() {
      this._dismissFloatingPops();
      this.leftCollapsed = !this.leftCollapsed;
      this._resizeCanvases();
    },

    toggleRightPane() {
      this._dismissFloatingPops();
      this.rightCollapsed = !this.rightCollapsed;
      if (this.centerView === "reader" || this.centerView === "bilingual") {
        this.rightReadPref = this.rightCollapsed;
      }
      this._resizeCanvases();
    },

    /* ---------------- 课题组共享句级锚点批注 v3（阶段 4）& 可验证问答分享 ---------------- */
    saveAnnAuthor() {
      try { localStorage.setItem("sciagent.author", (this.ann.author || "").trim() || "研究员"); } catch (e) {}
    },

    annTagLabel(tag) {
      return { note: "笔记", question: "疑问", method: "方法", todo: "待复现", agree: "亮点" }[tag] || "笔记";
    },

    annVisLabel(a) {
      if (!a) return "公开";
      if (a.visibility === "private") return "仅自己";
      if (a.visibility === "group") return `分组 · ${a.room_name || "研究群"}`;
      return "课题组公开";
    },

    setAnnVisibility(v) {
      if (v === "group" && this.localOfflineUi) {
        ElementPlus.ElMessage.info("本地 Ollama 离线模式下暂不支持分组同步，可使用公开或仅自己可见");
        return;
      }
      this.ann.visibility = v;
      if (v === "group" && !this.ann.roomId && this.annGroupRooms.length) {
        this.ann.roomId = this.annGroupRooms[0].id;
      }
    },

    async loadAnnotations(docId) {
      const id = docId || this.activeDocId;
      if (!id) { this.ann.items = []; this.ann.pageCounts = {}; return; }
      this.ann.loading = true;
      try {
        const r = await fetch(`/api/documents/${encodeURIComponent(id)}/annotations`).then((x) => x.json());
        if (id === this.activeDocId) {
          this.ann.items = r.items || [];
          this.ann.pageCounts = r.page_counts || {};
        }
      } catch (e) {
        this.ann.items = [];
        this.ann.pageCounts = {};
      } finally {
        this.ann.loading = false;
      }
    },

    openAnnotations() {
      this.ann.page = this.page || 1;
      this.ann.open = true;
      if (!this.ann.roomId && this.annGroupRooms.length) {
        this.ann.roomId = this.annGroupRooms[0].id;
      }
      this.loadAnnotations();
      if (this.auth.user && !this.localOfflineUi && !(this.chat.rooms && this.chat.rooms.length)) {
        this.loadChatRooms();
      }
    },

    annotateSelection(colorOpt) {
      const txt = (this.sel.src || "").trim();
      const selPage = this.sel.page || this.page || 1;
      const selRects = Array.isArray(this.sel.rects) ? this.sel.rects.slice() : [];
      this.sel.visible = false;
      this.ann.page = selPage;
      this.ann.quote = txt.slice(0, 600);
      this.ann.rects = selRects;
      if (colorOpt && ["yellow", "blue", "green", "rose"].includes(colorOpt)) {
        this.ann.color = colorOpt;
      }
      if (!this.ann.roomId && this.annGroupRooms.length) {
        this.ann.roomId = this.annGroupRooms[0].id;
      }
      this.ann.open = true;
      this.loadAnnotations();
      if (this.auth.user && !this.localOfflineUi && !(this.chat.rooms && this.chat.rooms.length)) {
        this.loadChatRooms();
      }
    },

    openAnnFromPdf(a) {
      if (!a) return;
      this.ann.focusId = a.id;
      // 确保目标批注不会被当前筛选隐藏
      const visible = (this.annFilteredItems || []).some((x) => x.id === a.id);
      if (!visible) {
        this.ann.scope = "all";
        this.ann.filterTag = "";
        this.ann.filterRoomId = "";
        this.ann.query = "";
      }
      this.ann.open = true;
      this.$nextTick(() => {
        setTimeout(() => {
          const el = document.getElementById("ann-card-" + a.id);
          if (el && el.scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "center" });
        }, 280);
      });
    },

    async submitAnnotation(parentId = "") {
      if (!this.activeDocId) return;
      let note = (parentId ? this.ann.replyText : this.ann.note).trim();
      if (!note && !parentId && (this.ann.quote || "").trim()) {
        note = "【高亮摘录】";
      }
      if (!note) return;
      if (!parentId && this.ann.visibility === "group" && !this.ann.roomId) {
        ElementPlus.ElMessage.warning("请先选择一个研究分组（或切换为公开 / 仅自己可见）");
        return;
      }
      this.saveAnnAuthor();
      this.ann.saving = true;
      try {
        const body = {
          page: parentId ? (this.page || 1) : (this.ann.page || this.page || 1),
          quote: parentId ? "" : this.ann.quote,
          note,
          author: (this.ann.author || "").trim() || "研究员",
          color: this.ann.color || "yellow",
          tag: this.ann.tag || "note",
          visibility: parentId ? "public" : (this.ann.visibility || "public"),
          room_id: (!parentId && this.ann.visibility === "group") ? (this.ann.roomId || "") : "",
          rects: parentId ? [] : (this.ann.rects || []),
          parent_id: parentId || "",
          share_to_room: !parentId && this.ann.visibility === "group" && !!this.ann.shareToRoom && !this.localOfflineUi,
        };
        const resp = await fetch(`/api/documents/${encodeURIComponent(this.activeDocId)}/annotations`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || r.detail) throw new Error(r.detail || "保存失败");
        if (parentId) {
          this.ann.replyText = "";
          this.ann.replyTo = "";
        } else {
          this.ann.note = "";
          this.ann.quote = "";
          this.ann.rects = [];
          this.ann.focusId = r.id || "";
        }
        await this.loadAnnotations(this.activeDocId);
        if (r.shared_message_id) {
          this.loadChatRooms();
          ElementPlus.ElMessage.success("已发布分组批注，并同步发送卡片到群聊");
        } else {
          ElementPlus.ElMessage.success(parentId ? "已发布回复" : "已发布批注并锚定到 PDF");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("发布批注失败：" + (e.message || e));
      } finally {
        this.ann.saving = false;
      }
    },

    async toggleAnnStatus(a) {
      if (!a || !a.id) return;
      const next = (a.status === "resolved") ? "open" : "resolved";
      try {
        const resp = await fetch(`/api/annotations/${encodeURIComponent(a.id)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: next }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || r.detail) throw new Error(r.detail || "更新失败");
        await this.loadAnnotations(this.activeDocId);
        ElementPlus.ElMessage.success(next === "resolved" ? "已标记为已解决 ✓" : "已重新打开讨论");
      } catch (e) {
        ElementPlus.ElMessage.error("状态更新失败：" + (e.message || e));
      }
    },

    startEditAnn(a) {
      if (!a) return;
      this.ann.editId = a.id;
      this.ann.editNote = a.note || "";
      this.ann.editColor = a.color || "yellow";
      this.ann.editTag = a.tag || "note";
    },

    async saveEditAnn(a) {
      if (!a || !this.ann.editNote.trim()) return;
      this.ann.saving = true;
      try {
        const resp = await fetch(`/api/annotations/${encodeURIComponent(a.id)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            note: this.ann.editNote.trim(),
            color: this.ann.editColor || a.color,
            tag: this.ann.editTag || a.tag,
          }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || r.detail) throw new Error(r.detail || "保存失败");
        this.ann.editId = "";
        await this.loadAnnotations(this.activeDocId);
        ElementPlus.ElMessage.success("批注已更新");
      } catch (e) {
        ElementPlus.ElMessage.error("更新失败：" + (e.message || e));
      } finally {
        this.ann.saving = false;
      }
    },

    async deleteAnnotation(annId) {
      try {
        const resp = await fetch(`/api/annotations/${encodeURIComponent(annId)}`, { method: "DELETE" });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || r.detail) throw new Error(r.detail || "无权删除");
        if (this.ann.focusId === annId) this.ann.focusId = "";
        await this.loadAnnotations(this.activeDocId);
        ElementPlus.ElMessage.success("已删除批注");
      } catch (e) {
        ElementPlus.ElMessage.error("删除失败：" + (e.message || e));
      }
    },

    async exportAnnotationsMd() {
      if (!this.activeDocId || this.ann.exporting) return;
      this.ann.exporting = true;
      try {
        const qs = new URLSearchParams();
        if (this.ann.scope === "mine" || this.ann.scope === "group") qs.set("scope", this.ann.scope);
        if (this.ann.filterRoomId) qs.set("room_id", this.ann.filterRoomId);
        const r = await fetch(`/api/documents/${encodeURIComponent(this.activeDocId)}/annotations/export?${qs.toString()}`).then((x) => x.json());
        if (!r.ok || !r.markdown) throw new Error(r.detail || "暂无可导出的批注");
        const blob = new Blob([r.markdown], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = r.filename || "annotations.md";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        try { await navigator.clipboard.writeText(r.markdown); } catch (_) {}
        ElementPlus.ElMessage.success(`已导出 ${r.count} 条批注纪要（Markdown 已下载并复制）`);
      } catch (e) {
        ElementPlus.ElMessage.error("导出失败：" + (e.message || e));
      } finally {
        this.ann.exporting = false;
      }
    },

    async jumpToAnnotation(a) {
      this.ann.open = false;
      this.ann.showOnPdf = true;
      this.ann.focusId = a.id || "";
      this.centerView = "reader";
      this.rightCollapsed = this.rightReadPref;
      await this.jump({
        page: a.page || 1,
        bbox: [0, 0, 0, 0],
        doc_id: this.activeDocId,
        text: a.quote || "",
        focus: a.quote ? [a.quote] : null,
      });
      // 若该批注有原位坐标，直接滚到原位高亮带居中并触发呼吸闪烁
      this.$nextTick(() => {
        const hit = document.querySelector(`.pdf-ann-rect[data-ann-id="${a.id}"], .pdf-ann-pin[data-ann-id="${a.id}"]`);
        if (hit && hit.scrollIntoView) {
          hit.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    },

    askFromAnnotation(a) {
      this.ann.open = false;
      this.rightCollapsed = false;
      this.rightReadPref = false;
      const q = a.quote
        ? `针对第 ${a.page} 页原文「${a.quote.slice(0, 140)}」，有批注讨论：“${a.note}”。请结合论文上下文核实并深入分析。`
        : `针对第 ${a.page} 页批注：“${a.note}”，请结合论文原文核实并解答。`;
      this.ask(q);
    },

    async shareMessage(m, idx) {
      let q = "";
      for (let k = idx - 1; k >= 0; k--) {
        if (this.messages[k] && this.messages[k].role === "user") {
          q = this.messages[k].rawText || this.messages[k].text || "";
          break;
        }
      }
      q = q || "SciAgent 科研问答分享";
      const ans = m.rawText || m._raw || "";
      if (!ans) return;
      try {
        const r = await fetch("/api/share", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            question: q,
            answer: ans,
            author: (this.ann.author || "").trim() || "研究员",
            meta: m.meta || "",
            doc_title: this.activeDoc ? (this.activeDoc.title || this.activeDoc.filename || "") : "",
            verify: m.verify || {},
            evidence: m.evidence || [],
          }),
        }).then((x) => x.json());
        if (!r.url) throw new Error(r.detail || "生成失败");
        const fullUrl = location.origin + r.url;
        this.copyText(fullUrl, "只读分享链接");
        ElementPlus.ElNotification({
          title: "已生成可验证问答分享链接",
          message: `链接已复制到剪贴板：${fullUrl}`,
          type: "success",
          duration: 5000,
          onClick: () => window.open(fullUrl, "_blank", "noopener"),
        });
      } catch (e) {
        ElementPlus.ElMessage.error("生成分享链接失败：" + e);
      }
    },

    /* ---------------- 引用图谱 ---------------- */
    onViewChange(v) {
      // 写作与图谱默认自动收起右侧问答，腾出 1000px+ 宽屏画布；
      // 阅读/对照尊重用户手动收起偏好，切换时不强制弹回
      if (v === "write" || v === "graph") {
        this.rightCollapsed = true;
      } else {
        this.rightCollapsed = this.rightReadPref;
      }
      if (v === "graph") this.loadGraph(false);
      if (v === "bilingual") this.loadBi(true);
      // 从对照/图谱切回阅读器时，文本层可能还停在旧页
      if (v === "reader" && this.activeDoc && this.tl.page !== this.page) this.loadTextLayer();
      this._resizeCanvases();
    },

    /* ---------------- 写作多会话工作区 & 生成历史记录 ---------------- */
    _blankWriteSession(num = 1) {
      return {
        id: "w_" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5),
        title: `写作 ${num}`,
        updatedAt: Date.now(),
        tab: "outline",
        idea: "",
        lang: "en",
        topK: 6,
        outlineResult: null,
        topoIdea: "",
        tLang: "zh",
        tFmt: "mermaid",
        topoResult: null,
        csv: "",
        cKind: "bar",
        cFmt: "mermaid",
        cTitle: "实验结果",
        chartResult: null,
        wtSrc: "",
        wtOut: "",
        wtStyle: "polish",
      };
    },

    _deriveWriteTitle(s) {
      const t = (s.outlineResult && s.outlineResult.title)
        || (s.topoResult && s.topoResult.title)
        || (s.chartResult && s.chartResult.title)
        || (s.idea || "").trim()
        || (s.topoIdea || "").trim()
        || (s.wtSrc || "").trim();
      return t ? t.slice(0, 18) : (s.title || "新建写作");
    },

    _syncActiveWriteSession() {
      const cur = this.wrSessions.find((s) => s.id === this.wrActiveId);
      if (!cur) return;
      cur.tab = this.wr.tab;
      cur.idea = this.wr.idea;
      cur.lang = this.wr.lang;
      cur.topK = this.wr.topK || 6;
      cur.outlineResult = this.wr.result;
      cur.topoIdea = this.wv.idea;
      cur.tLang = this.wv.tLang;
      cur.tFmt = this.wv.tFmt;
      cur.topoResult = this.wv.topology;
      cur.csv = this.wv.csv;
      cur.cKind = this.wv.cKind;
      cur.cFmt = this.wv.cFmt;
      cur.cTitle = this.wv.cTitle;
      cur.chartResult = this.wv.chart;
      cur.wtSrc = this.wt.src;
      cur.wtOut = this.wt.out;
      cur.wtStyle = this.wt.style || "polish";
      cur.title = this._deriveWriteTitle(cur);
      cur.updatedAt = Date.now();
    },

    _applyWriteSession(s) {
      if (!s) return;
      this.wr.tab = s.tab || "outline";
      this.wr.idea = s.idea || "";
      this.wr.lang = s.lang || "en";
      this.wr.topK = s.topK || 6;
      this.wr.refineSec = "all";
      this.wr.refineInst = "";
      this.wr.result = s.outlineResult || null;
      this.wr.error = "";
      this.wv.idea = s.topoIdea || "";
      this.wv.tLang = s.tLang || "zh";
      this.wv.tFmt = s.tFmt || "mermaid";
      this.wv.topology = s.topoResult || null;
      this.wv.tError = "";
      this.wv.refine = "";
      this.wv.csv = s.csv || "";
      this.wv.cKind = s.cKind || "bar";
      this.wv.cFmt = s.cFmt || "mermaid";
      this.wv.cTitle = s.cTitle || "实验结果";
      this.wv.chart = s.chartResult || null;
      this.wv.cError = "";
      this.wv.chartStale = false;
      this.wt.src = s.wtSrc || "";
      this.wt.out = s.wtOut || "";
      this.wt.style = s.wtStyle || "polish";
      this.wt.error = "";
      this.$nextTick(() => {
        if (this.wr.tab === "topology" && this.wv.topology) this.renderTopoChart();
        if (this.wr.tab === "chart" && this.wv.chart && this.wv.chart.kind !== "table") this.renderChartChart();
      });
    },

    saveWriteSessions() {
      try {
        this._syncActiveWriteSession();
        localStorage.setItem("sciagent.write.sessions.v1", JSON.stringify({
          activeId: this.wrActiveId,
          sessions: this.wrSessions.slice(0, 8),
        }));
      } catch (e) { /* 配额满时静默忽略 */ }
    },

    restoreWriteWorkspace() {
      try {
        const rawH = localStorage.getItem("sciagent.write.history.v1");
        if (rawH) {
          const arr = JSON.parse(rawH);
          if (Array.isArray(arr)) this.wrHistory = arr.slice(0, 25);
        }
      } catch (e) { this.wrHistory = []; }
      try {
        const rawS = localStorage.getItem("sciagent.write.sessions.v1");
        if (rawS) {
          const parsed = JSON.parse(rawS);
          if (parsed && Array.isArray(parsed.sessions) && parsed.sessions.length) {
            this.wrSessions = parsed.sessions;
            const cur = this.wrSessions.find((s) => s.id === parsed.activeId) || this.wrSessions[0];
            this.wrActiveId = cur.id;
            this._applyWriteSession(cur);
            return;
          }
        }
      } catch (e) { /* ignore */ }
      const s0 = this._blankWriteSession(1);
      this.wrSessions = [s0];
      this.wrActiveId = s0.id;
    },

    newWriteSession(patch = null) {
      this.saveWriteSessions();
      const s = Object.assign(this._blankWriteSession(this.wrSessions.length + 1), patch || {});
      s.title = this._deriveWriteTitle(s);
      this.wrSessions.push(s);
      this.wrActiveId = s.id;
      this.wrSessPop = false;
      this._applyWriteSession(s);
      this.saveWriteSessions();
    },

    switchWriteSession(id) {
      this.wrSessPop = false;
      if (id === this.wrActiveId) return;
      this.saveWriteSessions();
      const target = this.wrSessions.find((s) => s.id === id);
      if (!target) return;
      this.wrActiveId = target.id;
      this._applyWriteSession(target);
      this.saveWriteSessions();
    },

    wrTabLabel(tab) {
      return { outline: "论文框架", topology: "架构图", chart: "数据图表", translate: "论文翻译" }[tab] || "写作";
    },

    fmtSessionTime(ts) {
      if (!ts) return "";
      const diff = Date.now() - ts;
      if (diff < 60 * 1000) return "刚刚";
      if (diff < 60 * 60 * 1000) return `${Math.floor(diff / 60000)} 分钟前`;
      const d = new Date(ts);
      const now = new Date();
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      if (d.toDateString() === now.toDateString()) return `今天 ${hh}:${mm}`;
      return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
    },

    closeWriteSession(id) {
      if (this.wrSessions.length <= 1) return;
      const idx = this.wrSessions.findIndex((s) => s.id === id);
      if (idx < 0) return;
      this.wrSessions.splice(idx, 1);
      if (id === this.wrActiveId) {
        const next = this.wrSessions[Math.max(0, idx - 1)] || this.wrSessions[0];
        this.wrActiveId = next.id;
        this._applyWriteSession(next);
      }
      this.saveWriteSessions();
    },

    pushWriteHistory(kind, title, meta, payload) {
      const item = {
        id: "h_" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5),
        kind,
        title: (title || "未命名生成").slice(0, 60),
        meta: meta || "",
        ts: Date.now(),
        payload,
      };
      this.wrHistory.unshift(item);
      if (this.wrHistory.length > 25) this.wrHistory.length = 25;
      this.saveWriteHistory();
    },

    saveWriteHistory() {
      try {
        localStorage.setItem("sciagent.write.history.v1", JSON.stringify(this.wrHistory.slice(0, 25)));
      } catch (e) {
        try {
          localStorage.setItem("sciagent.write.history.v1", JSON.stringify(this.wrHistory.slice(0, 10)));
        } catch (_) { /* ignore */ }
      }
    },

    deleteWriteHistory(id) {
      this.wrHistory = this.wrHistory.filter((x) => x.id !== id);
      this.saveWriteHistory();
    },

    clearWriteHistory() {
      this.wrHistory = [];
      this.saveWriteHistory();
      ElementPlus.ElMessage.success("已清空写作生成记录");
    },

    restoreWriteHistory(item, openNew = false) {
      if (!item || !item.payload) return;
      const p = item.payload;
      if (openNew) {
        const patch = { tab: item.kind };
        if (item.kind === "outline") {
          patch.idea = p.idea || "";
          patch.lang = p.lang || "en";
          patch.outlineResult = p.result;
        } else if (item.kind === "topology") {
          patch.topoIdea = p.idea || "";
          patch.tLang = p.lang || "zh";
          patch.topoResult = p.result;
        } else if (item.kind === "translate") {
          patch.wtSrc = p.src || "";
          patch.wtOut = p.out || "";
        } else {
          patch.csv = p.csv || "";
          patch.cKind = p.cKind || "bar";
          patch.cFmt = p.cFmt || "mermaid";
          patch.cTitle = p.cTitle || "实验结果";
          patch.chartResult = p.result;
        }
        this.newWriteSession(patch);
      } else {
        this.wr.tab = item.kind;
        if (item.kind === "outline") {
          this.wr.idea = p.idea || this.wr.idea;
          this.wr.lang = p.lang || "en";
          this.wr.result = p.result;
        } else if (item.kind === "topology") {
          this.wv.idea = p.idea || this.wv.idea;
          this.wv.tLang = p.lang || "zh";
          this.wv.topology = p.result;
          this.$nextTick(() => this.renderTopoChart());
        } else if (item.kind === "translate") {
          this.wt.src = p.src || this.wt.src;
          this.wt.out = p.out || "";
        } else {
          this.wv.csv = p.csv || this.wv.csv;
          this.wv.cKind = p.cKind || "bar";
          this.wv.cFmt = p.cFmt || "mermaid";
          this.wv.cTitle = p.cTitle || "实验结果";
          this.wv.chart = p.result;
          this.wv.chartStale = false;
          this.$nextTick(() => {
            if (this.wv.chart && this.wv.chart.kind !== "table") this.renderChartChart();
          });
        }
        this.saveWriteSessions();
      }
      this.wrHistOpen = false;
      ElementPlus.ElMessage.success(openNew ? "已在新会话中打开该记录" : "已恢复到当前写作会话");
    },

    fmtHistTime(ts) {
      if (!ts) return "";
      const d = new Date(ts);
      const pad = (n) => String(n).padStart(2, "0");
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    },

    /* ---------------- 写作 Copilot（官方 1.6.1） ---------------- */

    switchWriteTab(tab) {
      if (this.localOfflineUi && tab !== "translate") {
        const names = { outline: "论文框架生成", topology: "系统架构图", chart: "数据图表" };
        this.alertLocalUnavailable(names[tab] || "写作协同");
        return;
      }
      this.wr.tab = tab;
      this.saveWriteSessions();
      if (tab === "outline" || tab === "topology" || tab === "chart") {
        this.loadWriteVersions(tab);
      }
      this.$nextTick(() => {
        if (tab === "outline" && this.wr.result && this.wViz.outlineView === "mindmap") this.renderOutlineMindmap();
        if (tab === "topology" && this.wv.topology) this.renderTopoActive();
        if (tab === "chart" && this.wv.chart && this.wv.chart.kind !== "table") this.renderChartChart();
      });
    },

    /// 正文学术排版渲染：分段 + 要点列表 + 行内 [n] 可点徽章（悬停显示 GB/T 7714 条目）。
    citeHtml(text) {
      const refMap = {};
      ((this.wr.result && this.wr.result.references) || []).forEach((r) => {
        refMap[String(r.index)] = r.gbt || r.title || "";
      });
      const inline = (raw) => {
        let s = escHtml(raw || "");
        s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
        s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
        // 支持 [1] 与 [1, 2] 组合引用，逐个拆成可点小徽章
        s = s.replace(/\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g, (m, grp) => {
          return grp.split(/\s*,\s*/).map((n) => {
            const tip = refMap[n] ? ` title="${escHtml(refMap[n])}"` : "";
            return `<span class="wcite" data-i="${n}"${tip}>[${n}]</span>`;
          }).join("");
        });
        return s;
      };
      const lines = String(text || "").split(/\r?\n/);
      const out = [];
      let para = [];
      let listBuf = [];
      const flushPara = () => {
        if (!para.length) return;
        out.push(`<p class="wp">${inline(para.join(" "))}</p>`);
        para = [];
      };
      const flushList = () => {
        if (!listBuf.length) return;
        out.push(`<ul class="wp-list">${listBuf.join("")}</ul>`);
        listBuf = [];
      };
      for (const rawLine of lines) {
        const ln = rawLine.trim();
        if (!ln) {
          flushPara();
          flushList();
          continue;
        }
        const mBul = /^(?:[-•*]|\d+[.)、])\s+(.+)$/.exec(ln);
        if (mBul) {
          flushPara();
          const mNum = /^(\d+[.)、])\s+/.exec(ln);
          const lead = mNum ? `<span class="wp-li-num">${escHtml(mNum[1])}</span>` : `<span class="wp-li-dot"></span>`;
          listBuf.push(`<li class="wp-li">${lead}<span class="wp-li-body">${inline(mBul[1])}</span></li>`);
        } else {
          flushList();
          para.push(ln);
        }
      }
      flushPara();
      flushList();
      return out.join("") || `<p class="wp">${inline(text || "")}</p>`;
    },

    jumpToRef(idx) {
      const list = document.querySelectorAll(".write-ref");
      const target = [...list].find((el) => {
        const t = el.querySelector(".write-ref-idx");
        return t && t.textContent.trim() === `[${idx}]`;
      });
      if (!target) return;
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.add("flash");
      setTimeout(() => target.classList.remove("flash"), 1400);
    },

    async genOutline() {
      const idea = (this.wr.idea || "").trim();
      if (!idea) {
        ElementPlus.ElMessage.warning("先写一句你的研究想法");
        return;
      }
      if (this.wr.loading) return;
      this.wr.loading = true;
      this.wr.error = "";
      try {
        const scope = this.selection.length ? this.selection : null;
        const r = await fetch("/api/write/outline", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            idea,
            doc_ids: scope || [],
            top_k: Number(this.wr.topK) || 6,
            lang: this.wr.lang || "en",
          }),
        }).then((x) => x.json());
        if (!r.ok) {
          this.wr.error = r.error || "生成失败";
          ElementPlus.ElMessage.error(this.wr.error);
          this.wr.result = null;
        } else {
          this.wr.result = r;
          const ck = r.checks || {};
          this.pushWriteHistory(
            "outline",
            r.title || idea,
            `${this.wr.lang === "zh" ? "中文期刊" : "英文顶会"} · 命中 ${ck.cited_refs || 0}/${ck.refs_from_library || 0} 篇库内文献`,
            { idea, lang: this.wr.lang || "en", result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("outline", "初稿生成", r.title || idea, {
            idea, lang: this.wr.lang || "en", result: r,
          });
          if (this.wViz.outlineView === "mindmap") {
            this.$nextTick(() => this.renderOutlineMindmap());
          }
        }
      } catch (e) {
        this.wr.error = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wr.error);
      } finally {
        this.wr.loading = false;
      }
    },

    async refineOutline() {
      const inst = (this.wr.refineInst || "").trim();
      if (inst.length < 2) {
        ElementPlus.ElMessage.warning("请输入具体局部修改意见，例如：在 Research Plan 补充消融实验");
        return;
      }
      if (!this.wr.result || this.wr.rLoading || this.wr.loading) return;
      this.wr.rLoading = true;
      this.wr.error = "";
      try {
        const cur = this.wr.result;
        const r = await fetch("/api/write/outline/refine", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title: cur.title || "",
            idea: cur.idea || this.wr.idea || "",
            lang: cur.lang || this.wr.lang || "en",
            section_key: this.wr.refineSec || "all",
            instruction: inst,
            sections: cur.sections || [],
            references: cur.references || [],
          }),
        }).then((x) => x.json());
        if (!r.ok) {
          ElementPlus.ElMessage.error(r.error || r.detail || "局部精修失败");
        } else {
          this.wr.result = r;
          this.wr.refineInst = "";
          if (r.refined && r.refined !== "all") this.wr.refineSec = r.refined;
          const ck = r.checks || {};
          const cons = r.constraints || null;
          const ld = r.len_diff || {};
          const changedKeys = Object.keys(ld).filter((k) => ld[k] && ld[k].changed);
          this.pushWriteHistory(
            "outline",
            r.title || cur.title,
            `局部精修(${r.refined || this.wr.refineSec}) · 命中 ${ck.cited_refs || 0}/${ck.refs_from_library || 0} 篇文献`,
            { idea: r.idea || this.wr.idea, lang: r.lang || this.wr.lang, result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("outline", inst, r.title || cur.title, {
            idea: r.idea || this.wr.idea, lang: r.lang || this.wr.lang, result: r,
          });
          if (this.wViz.outlineView === "mindmap") {
            this.$nextTick(() => this.renderOutlineMindmap());
          }
          if (cons && cons.target) {
            const tag = cons.kind === "steps" ? `目标 ${cons.target}` : (cons.kind === "max" ? `≤${cons.target}` : `≥${cons.target}`);
            const msg = `精修完成：${cons.before_len} → ${cons.after_len} ${cons.unit}（${tag}${cons.unit}，${cons.satisfied ? "已达标" : "未完全达标，可分批或精简描述重试"}）`;
            if (cons.satisfied) ElementPlus.ElMessage.success(msg);
            else ElementPlus.ElMessage.warning(msg);
          } else if (!changedKeys.length) {
            ElementPlus.ElMessage.warning("内容未发生明显变化，可尝试更具体的修改指令");
          } else if (changedKeys.length === 1 && ld[changedKeys[0]]) {
            const d0 = ld[changedKeys[0]];
            ElementPlus.ElMessage.success(`精修完成（${changedKeys[0]}：${d0.before} → ${d0.after} ${d0.unit}），已存新版本`);
          } else {
            ElementPlus.ElMessage.success(`局部精修完成（修订 ${changedKeys.length} 个章节），已自动留存新版本`);
          }
        }
      } catch (e) {
        ElementPlus.ElMessage.error("精修请求失败：" + e);
      } finally {
        this.wr.rLoading = false;
      }
    },

    /// Tab 1 → Tab 2 一键联动：带着当前框架的大纲与语言偏好直接生成架构图
    sendOutlineToTopology() {
      if ((this.wr.idea || "").trim()) this.wv.idea = this.wr.idea.trim();
      this.wv.tLang = this.wr.lang === "en" ? "en" : "zh";
      this.wr.tab = "topology";
      this.$nextTick(() => this.genTopology());
    },

    /// Tab 1 → Tab 4 一键联动：把当前论文框架标题与章节带入论文译英做学术润色
    sendOutlineToTranslate() {
      if (!this.wr.result || !(this.wr.result.sections || []).length) return;
      const lines = [this.wr.result.title || ""];
      for (const s of this.wr.result.sections) {
        lines.push(`${s.name}\n${s.text}`);
      }
      this.wt.src = lines.filter(Boolean).join("\n\n").slice(0, 3800);
      this.wt.out = "";
      this.wt.style = "polish";
      this.wr.tab = "translate";
      this.saveWriteSessions();
      this.$nextTick(() => this.translateWriteEn());
    },

    // 点 References 里的一条 → 打开那篇文献读原文（条目本身就是真实库内文献，所以一定打得开）
    async openFromWrite(r) {
      const d = this.docs.find((x) => x.id === r.doc_id);
      if (!d) return;
      this.centerView = "reader";
      this.rightCollapsed = this.rightReadPref;
      await this.openDoc(d);
      this._resizeCanvases();
    },

    async openDocById(id) {
      const d = this.docs.find((x) => x.id === id);
      if (d && d.id !== this.activeDocId) await this.openDoc(d);
    },

    /* ---------------- 架构拓扑图（官方 1.6.2） ----------------
     * 后端只回四个格式的代码字符串，这里负责"选格式 → 复制/下载 → ECharts 预览 + 增量微调"。
     */
    _topoOutlinePayload() {
      if (this.wr.result && this.wr.result.sections) {
        return [this.wr.result.title || ""].concat(
          this.wr.result.sections.map((s) => `${s.name}：${(s.text || "").slice(0, 180)}`)
        ).join("\n");
      }
      return "";
    },

    async genTopology() {
      // 框架页写过 idea 就直接沿用，省得在两个 tab 之间重敲一遍
      const idea = (this.wv.idea || "").trim() || (this.wr.idea || "").trim();
      if (idea.length < 2) {
        ElementPlus.ElMessage.warning("先写一句你的研究思路");
        return;
      }
      if (this.wv.tLoading) return;
      this.wv.tLoading = true;
      this.wv.tError = "";
      const body = { idea, lang: this.wv.tLang || "zh" };
      const ol = this._topoOutlinePayload();
      if (ol) body.outline = ol;
      try {
        const r = await fetch("/api/write/topology", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }).then((x) => x.json());
        if (!r.ok) {
          this.wv.tError = r.error || r.detail || "生成失败";
          this.wv.topology = null;
          ElementPlus.ElMessage.error(this.wv.tError);
        } else {
          this.wv.topology = r;
          this.wv.tFmt = "mermaid";
          const ck = r.checks || {};
          this.pushWriteHistory(
            "topology",
            r.title || idea,
            `${this.wv.tLang === "en" ? "英文顶会" : "中文节点"} · ${ck.node_count || 0} 节点 / ${ck.edge_count || 0} 边`,
            { idea, lang: this.wv.tLang || "zh", result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("topology", "初稿生成", r.title || idea, {
            idea, lang: this.wv.tLang || "zh", result: r,
          });
          await this.$nextTick();
          this.renderTopoActive();
        }
      } catch (e) {
        this.wv.tError = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wv.tError);
      } finally {
        this.wv.tLoading = false;
      }
    },

    /// 从左侧当前阅读的论文直接提取方法/架构章并生成拓扑图
    async genTopologyFromDoc() {
      if (!this.activeDoc || this.wv.tLoading) return;
      this.wv.tLoading = true;
      this.wv.tError = "";
      try {
        const r = await fetch("/api/write/topology/from_doc", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ doc_id: this.activeDoc.id, lang: this.wv.tLang || "zh" }),
        }).then((x) => x.json());
        if (!r.ok) {
          this.wv.tError = r.error || r.detail || "提取失败";
          ElementPlus.ElMessage.error(this.wv.tError);
        } else {
          this.wv.topology = r;
          this.wv.tFmt = "mermaid";
          this.wv.idea = `从《${(this.activeDoc.title || this.activeDoc.filename || "").slice(0, 48)}》提取架构图`;
          const ck = r.checks || {};
          this.pushWriteHistory(
            "topology",
            r.title || this.activeDoc.title,
            `论文提取 · ${ck.node_count || 0} 节点 / ${ck.edge_count || 0} 边`,
            { idea: this.wv.idea, lang: this.wv.tLang || "zh", result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("topology", "从论文提取初稿", r.title || this.activeDoc.title, {
            idea: this.wv.idea, lang: this.wv.tLang || "zh", result: r,
          });
          await this.$nextTick();
          this.renderTopoActive();
        }
      } catch (e) {
        this.wv.tError = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wv.tError);
      } finally {
        this.wv.tLoading = false;
      }
    },

    async refineTopology() {
      const instruction = (this.wv.refine || "").trim();
      if (!instruction) {
        ElementPlus.ElMessage.warning("请输入一条微调指令，例如：增加残差连接");
        return;
      }
      if (!this.wv.topology || this.wv.rLoading || this.wv.tLoading) return;
      this.wv.rLoading = true;
      this.wv.tError = "";
      const cur = this.wv.topology;
      const body = {
        idea: (this.wv.idea || "").trim() || (this.wr.idea || "").trim() || cur.title || "研究架构",
        lang: this.wv.tLang || "zh",
        refine: instruction,
        current_graph: {
          title: cur.title,
          groups: cur.groups,
          nodes: cur.nodes,
          edges: cur.edges,
        },
      };
      try {
        const r = await fetch("/api/write/topology", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }).then((x) => x.json());
        if (!r.ok) {
          this.wv.tError = r.error || r.detail || "微调失败";
          ElementPlus.ElMessage.error(this.wv.tError);
        } else {
          this.wv.topology = r;
          this.wv.refine = "";
          const ck = r.checks || {};
          this.pushWriteHistory(
            "topology",
            `${r.title || "架构图"}（微调）`,
            `指令：${instruction.slice(0, 28)} · ${ck.node_count || 0} 节点`,
            { idea: body.idea, lang: this.wv.tLang || "zh", result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("topology", instruction, r.title || cur.title, {
            idea: body.idea, lang: this.wv.tLang || "zh", result: r,
          });
          await this.$nextTick();
          this.renderTopoActive();
          ElementPlus.ElMessage.success("已按指令微调架构图并留存新版本");
        }
      } catch (e) {
        this.wv.tError = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wv.tError);
      } finally {
        this.wv.rLoading = false;
      }
    },

    downloadCanvasPng(chartInstance, filename) {
      if (!chartInstance) {
        ElementPlus.ElMessage.warning("预览尚未渲染完成");
        return;
      }
      try {
        const url = chartInstance.getDataURL({
          type: "png",
          pixelRatio: 2,
          backgroundColor: "#ffffff",
        });
        const a = document.createElement("a");
        a.href = url;
        a.download = `${filename}.png`;
        document.body.appendChild(a);
        a.click();
        a.remove();
      } catch (e) {
        ElementPlus.ElMessage.error("导出 PNG 失败");
      }
    },

    downloadTopoPng() {
      this.downloadCanvasPng(_topoChart, "architecture");
    },

    downloadChartPng() {
      const kind = (this.wv.chart && this.wv.chart.kind) || "chart";
      this.downloadCanvasPng(_chartChart, `figure_${kind}`);
    },

    async pickTopoFmt(k) {
      // 预览画的是"这张图的结构"，与当前选中的代码格式无关——四种格式本来就是同一张图
      this.wv.tFmt = k;
    },

    /// 用 ECharts 自己画分层架构图：按 group 分行、行内均分。
    /// 不用 Mermaid 渲染预览的原因：它的 dagre 布局把流水线拉成一根竖柱，
    /// 在写作视图这 700px 宽的栏里缩到看不清；而 TikZ / DOT 的排版又需要外部工具。
    renderTopoChart(retry = 0) {
      const t = this.wv.topology;
      const el = this.$refs.topoChart;
      if (!t || !el) return;
      if (!window.echarts) {
        ensureEcharts().then((ok) => { if (ok) this.renderTopoChart(retry); });
        return;
      }

      // 先给容器一个高度，再确认它有真实宽度。面板刚切过来/刚生成时
      // clientWidth 可能还是 0，此时 echarts.init 出来的 canvas 只有几十像素，
      // 整张图会被压成左下角一小团（实测截图）。等布局稳定再画，最多重试 6 次。
      el.style.height = `${Math.max(260, t.groups.length * 122 + 30)}px`;
      const availW = el.clientWidth;
      if (availW < 40) {
        if (retry < 6) setTimeout(() => this.renderTopoChart(retry + 1), 80);
        return;
      }
      // 面板被 v-if 销毁重建后，旧实例绑在已移除的 DOM 上，必须重建
      if (_topoChart && _topoChart.getDom() !== el) {
        _topoChart.dispose();
        _topoChart = null;
      }

      const byGroup = new Map(t.groups.map((g) => [g, []]));
      t.nodes.forEach((n) => {
        if (!byGroup.has(n.group)) byGroup.set(n.group, []);
        byGroup.get(n.group).push(n);
      });

      const ROW_H = 122;
      const COL_W = 252;   // 同层两个框之间要留出 ~84px，否则边标签会压在框上
      const pos = {};
      [...byGroup.values()].forEach((row, r) => {
        row.forEach((n, i) => {
          pos[n.id] = [i * COL_W - ((row.length - 1) * COL_W) / 2, r * ROW_H];
        });
      });

      el.style.height = `${Math.max(260, t.groups.length * ROW_H + 30)}px`;
      if (!_topoChart) {
        _topoChart = window.echarts.init(el, null, { renderer: "canvas", width: availW });
      } else {
        _topoChart.resize({ width: availW });
      }

      // 按当前所选配色主题（IEEE / Nature / 顶会极简灰 / 紫罗兰科研）动态着色
      const theme = TOPO_THEMES[this.wViz.topoTheme] || TOPO_THEMES.ieee;
      const PALETTE = {
        input: [theme.primaryColor, theme.primaryBorderColor],
        module: [theme.secondaryColor, theme.lineColor],
        data: [theme.tertiaryColor, theme.primaryBorderColor],
        output: [theme.primaryColor, theme.lineColor],
        loss: [theme.tertiaryColor, theme.lineColor],
        tool: [theme.secondaryColor, theme.primaryBorderColor],
      };
      const nameOf = {};
      t.nodes.forEach((n) => { nameOf[n.id] = n.label; });

      _topoChart.setOption({
        animationDuration: 320,
        tooltip: { show: false },
        series: [{
          type: "graph",
          layout: "none",
          roam: false,
          symbol: "rect",   // roundRect 的圆角在 graph 系列里固定为半高，会变成胶囊形
          edgeSymbol: ["none", "arrow"],
          edgeSymbolSize: 9,
          label: {
            show: true, fontSize: 12, color: theme.primaryTextColor || "#1f2430",
            width: 162, overflow: "truncate", align: "center",
          },
          // 预览里不画边标签：写作视图只有 700px 宽，同层两框之间才 84px，
          // 标签必然压到框上。动作语义在导出的四种代码里都保留着。
          edgeLabel: { show: false },
          itemStyle: { borderRadius: 6 },
          lineStyle: { color: theme.lineColor || "#98a1b0", width: 1.35, curveness: 0 },
          data: t.nodes.map((n) => {
            const [fill, stroke] = PALETTE[n.kind] || PALETTE.module;
            return {
              name: n.label,
              x: pos[n.id][0],
              y: pos[n.id][1],
              symbolSize: [168, 46],
              itemStyle: { color: fill, borderColor: stroke, borderWidth: 1 },
            };
          }),
          links: t.edges.map((e) => ({
            source: nameOf[e.from],
            target: nameOf[e.to],
            edgeName: e.label || "",
          })),
        }],
      }, true);
    },

    /* ---------------- 数据图表 + 图注（官方 1.6.3） ---------------- */
    syncChartFmt() {
      // 切到雷达/表格时，原来的 Mermaid 不可用，自动落到该类型的第一种格式
      const list = CHART_FMTS[this.wv.cKind] || [];
      if (!list.some((f) => f.k === this.wv.cFmt)) this.wv.cFmt = list[0] ? list[0].k : "latex";
    },
    onChartKindChange() {
      this.syncChartFmt();
      this.markChartStale();
    },
    markChartStale() {
      // 换类型/格式不会自动重算（一次生成要调模型写图注，不该偷偷花钱），
      // 但旧结果留在页面上、标题却跟着下拉变，用户会以为三个选项出图一样。
      if (this.wv.chart) this.wv.chartStale = true;
    },

    onCsvFile(e) {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => {
        this.wv.csv = String(reader.result || "").slice(0, 200000);
        ElementPlus.ElMessage.success(`已读入 ${f.name}（${this.wv.csv.split("\n").length} 行）`);
      };
      reader.readAsText(f, "utf-8");
      e.target.value = "";   // 清空才能再次选中同一个文件
    },

    async loadDocTables() {
      const doc = this.activeDoc;
      if (!doc) {
        ElementPlus.ElMessage.warning("请先在左侧文献库打开一篇论文");
        return;
      }
      if (this.wv.docTablesLoading) return;
      this.wv.docTablesLoading = true;
      try {
        const r = await fetch(`/api/documents/${doc.id}/tables`).then((x) => x.json());
        const list = (r && r.tables) || [];
        this.wv.docTables = list;
        this.wv.docTablesDocId = doc.id;
        this.wv.pickedTable = "";
        if (!list.length) {
          ElementPlus.ElMessage.info("当前论文未识别到结构化实验表格，可直接粘贴 CSV / Markdown");
        } else {
          // 默认自动填入第一张表，同时保留下拉框方便切换其它表
          this.wv.pickedTable = "0";
          this.pickDocTable("0");
          ElementPlus.ElMessage.success(`已从《${doc.title || doc.filename}》提取 ${list.length} 张实验表`);
        }
      } catch (e) {
        ElementPlus.ElMessage.error("提取论文表格失败");
      } finally {
        this.wv.docTablesLoading = false;
      }
    },

    pickDocTable(idxStr) {
      const t = this.wv.docTables[Number(idxStr)];
      if (!t) return;
      this.wv.csv = t.csv || "";
      if (t.title) this.wv.cTitle = t.title.slice(0, 48);
      this.markChartStale();
    },

    /// 三线表 HTML 预览：同时支持 Markdown / LaTeX 格式，按列自动加粗最优值（与后端 to_latex_table 一致）
    chartTableHtml(c) {
      if (!c) return "";
      if (c.format === "markdown") return this.mdTableHtml(c.code);
      const cols = c.columns || [];
      const labels = c.labels || [];
      const raw = c.raw_values || {};
      if (!cols.length || !labels.length) return "";
      const valCols = cols.slice(1);
      const lowerRe = /(loss|ppl|perplexity|error|err|wer|cer|mse|mae|rmse|latency|time|params|flops|macs|memory|mem|cost|size|ms\b)/i;
      const bestIdx = {};
      valCols.forEach((col) => {
        const vals = (raw[col] || []).map((v, i) => {
          const m = String(v == null ? "" : v).replace(/,/g, "").match(/-?\d+(?:\.\d+)?/);
          return m ? { i, n: parseFloat(m[0]) } : null;
        }).filter(Boolean);
        if (vals.length >= 2) {
          const isLower = lowerRe.test(col);
          const target = isLower ? Math.min(...vals.map((x) => x.n)) : Math.max(...vals.map((x) => x.n));
          bestIdx[col] = new Set(vals.filter((x) => x.n === target).map((x) => x.i));
        } else {
          bestIdx[col] = new Set();
        }
      });
      const th = cols.map((h) => `<th>${escHtml(h)}</th>`).join("");
      const tr = labels.map((lbl, i) => {
        const cells = [`<td>${escHtml(lbl)}</td>`].concat(valCols.map((col) => {
          const v = (raw[col] || [])[i];
          const text = escHtml(v == null ? "" : v);
          return bestIdx[col].has(i) ? `<td><b>${text}</b></td>` : `<td>${text}</td>`;
        }));
        return `<tr>${cells.join("")}</tr>`;
      }).join("");
      return `<table class="viz-table booktabs"><thead><tr>${th}</tr></thead><tbody>${tr}</tbody></table>`;
    },

    async genChart() {
      const csv = (this.wv.csv || "").trim();
      if (!csv) {
        ElementPlus.ElMessage.warning("先粘贴或选择一份 CSV");
        return;
      }
      if (this.wv.cLoading) return;
      this.wv.cLoading = true;
      this.wv.cError = "";
      try {
        const r = await fetch("/api/tools/csv2chart", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            csv,
            format: this.wv.cFmt,
            kind: this.wv.cKind,
            title: (this.wv.cTitle || "").trim() || "实验结果",
            caption: true,
          }),
        }).then((x) => x.json());
        if (!r.ok) {
          this.wv.cError = r.error || r.detail || "生成失败";
          this.wv.chart = null;
          ElementPlus.ElMessage.error(this.wv.cError);
        } else {
          this.wv.chart = r;
          this.wv.chartSvg = "";
          this.wv.chartStale = false;
          this.pushWriteHistory(
            "chart",
            r.title || (this.wv.cTitle || "实验结果"),
            `${r.rows || 0} 行 × ${(r.columns || []).length} 列 · ${this.chartResultLabel}`,
            { csv, cKind: this.wv.cKind, cFmt: this.wv.cFmt, cTitle: this.wv.cTitle, result: r }
          );
          this.saveWriteSessions();
          this.saveWriteVersion("chart", "初稿生成", r.title || (this.wv.cTitle || "实验结果"), {
            csv, cKind: this.wv.cKind, cFmt: this.wv.cFmt, cTitle: this.wv.cTitle, result: r,
          });
          await this.$nextTick();
          this.renderChartChart();
        }
      } catch (e) {
        this.wv.cError = "请求失败，请检查服务是否在运行";
        ElementPlus.ElMessage.error(this.wv.cError);
      } finally {
        this.wv.cLoading = false;
      }
    },

    /* ---------------- 数据图表预览 ----------------
     * 为什么不用 mermaid 的 xychart 渲染预览：10.9 的 xychart 忽略我们给出的
     * `y-axis 0 --> 200`，纵轴自动从数据最小值起（实测 28.4/34.5/41.0 画出来
     * 是 28 起的柱子，第一根直接贴底），而导出的 Mermaid / Matplotlib 代码是
     * 从 0 起的——预览和代码不一致，还会把"差 13 分"看成"差 3 倍"。
     * 预览改用 ECharts 自己画：纵轴强制 0 起，柱顶标数值，与导出代码同一份数据。
     */
    renderChartChart(retry = 0) {
      const c = this.wv.chart;
      const el = this.$refs.chartChart;
      if (!c || !el) return;
      if (!window.echarts) {
        ensureEcharts().then((ok) => { if (ok) this.renderChartChart(retry); });
        return;
      }
      if (c.kind === "table") return;   // 表格由模板渲染，不进 ECharts
      el.style.height = c.kind === "radar" ? "360px" : "320px";
      // 与架构图同因：面板刚切过来 clientWidth 还是 0，零尺寸画布会把图压成一小团
      const availW = el.clientWidth;
      if (availW < 40) {
        if (retry < 6) setTimeout(() => this.renderChartChart(retry + 1), 80);
        return;
      }
      if (_chartChart && _chartChart.getDom() !== el) {
        _chartChart.dispose();
        _chartChart = null;
      }
      if (!_chartChart) _chartChart = window.echarts.init(el, null, { renderer: "canvas", width: availW });
      else _chartChart.resize({ width: availW });

      const rows = c.raw_values || {};
      const labels = c.labels || [];
      const num = (v) => {
        const n = parseFloat(String(v).replace(/[^0-9.\-]/g, ""));
        return Number.isFinite(n) ? n : 0;
      };

      const palette = CHART_PALETTES[this.wViz.chartPalette] || CHART_PALETTES.nature;
      if (c.kind === "radar") {
        const cols = Object.keys(rows);
        if (!cols.length || !labels.length) return;
        const all = cols.flatMap((k) => (rows[k] || []).map(num));
        const top = Math.max(...all, 1) * 1.12;
        const maxOf = cols.map((k) => Math.max(...(rows[k] || []).map(num), 1));
        const spread = Math.max(...maxOf) / Math.max(Math.min(...maxOf), 1);
        _chartChart.setOption({
          color: palette,
          animationDuration: 320,
          title: {
            text: c.title || "", left: "center", top: 4,
            subtext: spread > 8 ? "各指标量纲差异较大，形状仅供示意" : "",
            textStyle: { fontSize: 13.5, fontWeight: 600, color: "#1e293b" },
            subtextStyle: { fontSize: 11, color: "#b26a2f" },
          },
          tooltip: {},
          legend: { bottom: 0, textStyle: { fontSize: 11.5, color: "#475569" } },
          radar: {
            center: ["50%", "54%"], radius: "60%",
            indicator: labels.map((l) => ({ name: l, max: Math.ceil(top) })),
            axisName: { fontSize: 11.5, color: "#334155", fontWeight: 500 },
            splitLine: { lineStyle: { color: "#e2e8f0" } },
            splitArea: { areaStyle: { color: ["#ffffff", "#f8fafc"] } },
          },
          series: [{
            type: "radar",
            symbolSize: 5,
            data: cols.map((k) => ({
              name: k,
              value: labels.map((_, i) => num((rows[k] || [])[i])),
              areaStyle: { opacity: 0.14 },
              lineStyle: { width: 2 },
            })),
          }],
        }, true);
        return;
      }

      const kind = c.kind === "line" ? "line" : "bar";
      const valKeys = Object.keys(rows).filter((k) =>
        (rows[k] || []).some((v) => /[-+]?\d+(?:\.\d+)?/.test(String(v == null ? "" : v)))
      );
      const plotKeys = valKeys.length ? valKeys : Object.keys(rows);
      const series = plotKeys.map((name) => ({
        name,
        type: kind,
        smooth: kind === "line" ? !!this.wViz.chartSmooth : false,
        stack: kind === "bar" && this.wViz.chartStack ? "total" : undefined,
        symbolSize: 7,
        barMaxWidth: 44,
        itemStyle: kind === "bar" ? { borderRadius: this.wViz.chartStack ? 0 : [6, 6, 0, 0] } : undefined,
        areaStyle: kind === "line" ? { opacity: 0.08 } : undefined,
        lineStyle: kind === "line" ? { width: 2.4 } : undefined,
        data: (rows[name] || []).map(num),
        label: { show: !!this.wViz.chartLabels, position: this.wViz.chartStack ? "inside" : "top", fontSize: 10.5, color: "#334155" },
      }));
      const hasNeg = series.some((s) => s.data.some((v) => v < 0));
      _chartChart.setOption({
        color: palette,
        animationDuration: 320,
        grid: { left: 52, right: 20, top: 50, bottom: 38 },
        title: { text: c.title || "", left: "center", top: 4,
                 textStyle: { fontSize: 13.5, fontWeight: 600, color: "#1e293b" } },
        tooltip: { trigger: "axis" },
        legend: { top: 26, textStyle: { fontSize: 11.5, color: "#475569" } },
        xAxis: { type: "category", data: labels,
                 axisLabel: { fontSize: 11.5, color: "#475569" },
                 axisLine: { lineStyle: { color: "#cbd5e1" } } },
        yAxis: { type: "value", min: hasNeg ? null : 0, axisLabel: { fontSize: 11.5, color: "#475569" },
                 splitLine: { lineStyle: { color: "#e2e8f0", type: "dashed" } } },
        series,
      }, true);
    },

    /* ---------------- 两个面板共用的工具 ---------------- */
    async renderMermaid(code, target) {
      const put = (svg) => {
        if (target === "topo") this.wv.svg = svg;
        else this.wv.chartSvg = svg;
      };
      if (!code) return put("");
      if (!(await ensureMermaid()) || !window.mermaid) return put("");
      try {
        // render 的 id 必须唯一：复用同一个 id 时 mermaid 会拿到上一次的残留节点
        const id = "mmd" + Math.random().toString(36).slice(2, 9);
        const out = await window.mermaid.render(id, code);
        put(out && out.svg ? out.svg : "");
      } catch (err) {
        // 语法错时 mermaid 会往 body 里塞一个错误图，这里顺手清掉，别让它出现在页面上
        console.warn("Mermaid 渲染失败：", err);
        document.querySelectorAll('[id^="dmmd"], .mermaid-error').forEach((n) => n.remove());
        put("");
      }
    },

    async copyText(text, label) {
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        ElementPlus.ElMessage.success(`${label || "内容"}已复制`);
      } catch (e) {
        // 非 https 或旧内核下 clipboard API 不可用，退回选中复制
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.cssText = "position:fixed;opacity:0;left:-9999px";
        document.body.appendChild(ta);
        ta.select();
        try {
          document.execCommand("copy");
          ElementPlus.ElMessage.success(`${label || "内容"}已复制`);
        } catch (_) {
          ElementPlus.ElMessage.error("复制失败，请手动选中代码");
        }
        document.body.removeChild(ta);
      }
    },

    downloadText(text, name, fmt) {
      if (!text) return;
      const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `${name}.${EXT[fmt] || "txt"}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    },

    fmtHint(fmt) {
      return {
        dot: "Graphviz：保存为 .gv，执行 dot -Tpdf architecture.gv -o architecture.pdf",
        tikz: "TikZ：粘进 .tex 导言区加 tikz 宏包；中文标签用 ctex / XeLaTeX 编译",
        matplotlib: "Matplotlib：保存为 .py，执行 python architecture.py 生成 PDF / PNG",
        latex: "LaTeX 三线表：需要 booktabs 宏包，编号与数值均可再改",
        markdown: "Markdown 表格：可直接贴进笔记、README 或综述初稿",
        mermaid: "Mermaid：浏览器渲染失败时，代码仍可粘到 mermaid.live 查看",
      }[fmt] || "复制代码到对应工具中使用";
    },

    /// Markdown 表格 → HTML 表格，用来在右侧给"表格"类型一个真实预览。
    mdTableHtml(code) {
      const lines = String(code || "").split("\n").filter((l) => l.trim().startsWith("|"));
      if (lines.length < 2) return "";
      const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const head = cells(lines[0]);
      const body = lines.slice(2).map(cells);
      const th = head.map((h) => `<th>${esc(h)}</th>`).join("");
      const tr = body
        .map((r) => `<tr>${r.map((c) => `<td>${esc(c)}</td>`).join("")}</tr>`)
        .join("");
      return `<table class="viz-table"><thead><tr>${th}</tr></thead><tbody>${tr}</tbody></table>`;
    },

    /* ---------------- 中英对照阅读 ----------------
     * 联动策略：不做"滚动比例同步"（比例同步在两栏长度不同时会持续漂移），
     * 而是以"视口顶部所在段落"为锚：找到源栏顶部那一段，把目标栏滚到同一段，
     * 并保留段内相对位置。段落高度不同也不影响对应关系，因为对应关系是按段落算的。
     */
    _biLock() {
      // 程序性滚动会再次触发 scroll 事件，用时间戳护栏防回环
      this._biLockUntil = performance.now() + 120;
    },

    /// 鼠标指向某段：左右两侧同时高亮同一段（不滚动，滚动交给用户自己）。
    biHover(i) {
      this.bi.hover = i;
    },

    biZoomSteps() {
      return [70, 80, 90, 100, 110, 125, 140, 160, 180, 200];
    },

    biZoomBy(dir) {
      const steps = this.biZoomSteps();
      const i = steps.indexOf(this.bi.zoom);
      const cur = i < 0 ? steps.indexOf(100) : i;
      const next = steps[Math.min(steps.length - 1, Math.max(0, cur + dir))];
      this.biSetZoom(next);
    },

    biSetZoom(v) {
      const z = Math.max(70, Math.min(200, Math.round(v)));
      if (z === this.bi.zoom) return;
      // 记下两栏各自的"顶部段落 + 段内比例"，缩放后原样还原：
      // 字号一变段落高度全变，不锚定的话视口会莫名跳到别的段落。
      const anchorOf = (pane) => {
        if (!pane) return null;
        const segs = pane.querySelectorAll(".bi-seg");
        if (!segs.length) return null;
        const dr = pane.getBoundingClientRect();
        for (const el of segs) {
          const r = el.getBoundingClientRect();
          if (r.bottom > dr.top + 4) {
            return { i: Number(el.dataset.i), ratio: Math.max(0, (dr.top + 4 - r.top) / Math.max(r.height, 1)) };
          }
        }
        return null;
      };
      const aEn = anchorOf(this.$refs.biEn);
      const aZh = anchorOf(this.$refs.biZh);
      this.bi.zoom = z;
      this.$nextTick(() => {
        const restore = (pane, a) => {
          if (!pane || !a) return;
          const el = pane.querySelector(`.bi-seg[data-i="${a.i}"]`);
          if (!el) return;
          const dr = pane.getBoundingClientRect();
          const r = el.getBoundingClientRect();
          this._biLockUntil = performance.now() + 200;
          pane.scrollTop += (r.top - dr.top) + a.ratio * r.height - 4;
        };
        restore(this.$refs.biEn, aEn);
        restore(this.$refs.biZh, aZh);
      });
    },

    onBiWheel(e) {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      this._biWheelAcc = (this._biWheelAcc || 0) + e.deltaY;
      if (Math.abs(this._biWheelAcc) < 40) return;
      const dir = this._biWheelAcc > 0 ? -1 : 1;
      this._biWheelAcc = 0;
      this.biZoomBy(dir);
    },

    onBiScroll(side) {
      const src = side === "en" ? this.$refs.biEn : this.$refs.biZh;
      const dst = side === "en" ? this.$refs.biZh : this.$refs.biEn;
      if (!src) return;

      // 触底预取：先判断，避免快速滑动时漏掉
      if (src.scrollTop + src.clientHeight > src.scrollHeight - 500) this.loadBi(false);

      if (!this.bi.sync || !dst || performance.now() < (this._biLockUntil || 0)) return;
      // 不要用 requestAnimationFrame 做节流：无头浏览器 + 虚拟时间下 rAF 可能
      // 长时间不回调，滚动事件全部被吞掉，表现就是"两侧完全不联动"（实测 5 次里挂 2 次）。
      // 改成 16ms 时间闸 + setTimeout 尾随：跟手、可预测，也不打满主线程。
      const now = performance.now();
      const gap = now - (this._biLastAt || 0);
      if (gap >= 16) {
        this._biLastAt = now;
        this._syncBiScroll(side);
        return;
      }
      this._biPending = side;
      if (this._biTimer) return;
      this._biTimer = setTimeout(() => {
        this._biTimer = 0;
        this._biLastAt = performance.now();
        this._syncBiScroll(this._biPending || side);
      }, 16);
    },

    _syncBiScroll(side) {
      const src = side === "en" ? this.$refs.biEn : this.$refs.biZh;
      const dst = side === "en" ? this.$refs.biZh : this.$refs.biEn;
      if (!src || !dst || performance.now() < (this._biLockUntil || 0)) return;
      const segs = src.querySelectorAll(".bi-seg");
      if (!segs.length) return;

      // 一律用 rect 差值算，不用 offsetTop。
      // offsetTop 是相对 offsetParent 的，而 offsetParent 取决于哪一级祖先有定位；
      // 一换布局（或某次渲染前后节点被替换）基准就变，算出来的落点会离谱到
      // "英文滚到 60%，中文跳回 25px"。rect 差值只和两栏视口有关，跟层级无关。
      const sr = src.getBoundingClientRect();
      const topEdge = sr.top + 4;
      let s = segs[segs.length - 1];
      for (const el of segs) {
        if (el.getBoundingClientRect().bottom > topEdge) { s = el; break; }
      }
      const sRect = s.getBoundingClientRect();
      const ratio = Math.min(1, Math.max(0, (topEdge - sRect.top) / Math.max(sRect.height, 1)));

      const t = dst.querySelector(`.bi-seg[data-i="${s.dataset.i}"]`);
      if (t) {
        const dr = dst.getBoundingClientRect();
        const tr = t.getBoundingClientRect();
        // 目标段落里"同一比例位置"当前离 dst 顶部有多远，就把 dst 滚多少
        const delta = (tr.top - dr.top) + ratio * tr.height;
        if (Math.abs(delta) > 2) {
          this._biLock();
          dst.scrollTop = Math.max(0, dst.scrollTop + delta);
        }
      }
      this.bi.cur = Number(s.dataset.i);
    },

    async loadBi(reset, _autoFill = 0) {
      const doc = this.activeDoc;
      if (!doc) return;
      const docId = doc.id;
      if (reset) {
        if (this._biJobTimer) {
          clearInterval(this._biJobTimer);
          this._biJobTimer = null;
        }
        this.bi.segs = [];
        this.bi.loaded = 0;
        this.bi.cur = 0;
        this.bi.docId = docId;
        this.bi.job = { running: false, done: 0, total: 0, error: "" };
        this.checkBiJobStatus(docId);
      }
      if (this.bi.loadingMore) return;
      if (this.bi.loaded >= this.pageCount) return;

      const from = this.bi.loaded + 1;
      this.bi.loadingMore = true;
      let shouldFillMore = false;
      try {
        // 第一段请求先不翻译（快），英文立刻可见；译文随后补齐
        const r = await fetch(
          `/api/documents/${docId}/bilingual?page=${from}&pages=1&translate=0`
        ).then((x) => x.json());
        if (this.bi.docId !== docId) return; // 期间切换了文献
        if (r.detail) { ElementPlus.ElMessage.error(r.detail); return; }

        const base = this.bi.segs.length;
        const add = (r.segments || []).map((s, k) => ({ ...s, i: base + k }));
        this.bi.segs = this.bi.segs.concat(add);
        this.bi.loaded = r.page_to || from;
        this.bi.cached = r.cached || this.bi.cached;

        // 译文补齐（异步，不挡渲染）
        if (add.some((s) => !s.zh)) this.fillZh(docId, from, this.bi.loaded);
        shouldFillMore = this.bi.loaded < this.pageCount && _autoFill < 5;
      } catch (e) {
        ElementPlus.ElMessage.error("对照加载失败：" + e);
      } finally {
        this.bi.loadingMore = false;
      }

      // 若封面/版权页内容很短、连一屏都没撑满（根本出不来滚动条），自动续载下一页直到可滚动；
      // 严格限制最多自动补 5 页，绝不会把 541 页长书全量刷完。
      if (shouldFillMore && this.bi.docId === docId && this.centerView === "bilingual") {
        this.$nextTick(() => {
          const el = this.$refs.biEn;
          if (el && el.clientHeight > 0 && el.scrollHeight <= el.clientHeight + 80) {
            this.loadBi(false, _autoFill + 1);
          }
        });
      }
    },

    async fillZh(docId, pageFrom, pageTo) {
      try {
        await fetch(`/api/documents/${docId}/bilingual/translate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ page_from: pageFrom, page_to: pageTo, all: false }),
        });
        if (this.bi.docId !== docId) return;
        const r = await fetch(
          `/api/documents/${docId}/bilingual?page=${pageFrom}&pages=${Math.max(1, pageTo - pageFrom + 1)}&translate=0`
        ).then((x) => x.json());
        const zh = {};
        (r.segments || []).forEach((s) => (zh[s.chunk_id] = s.zh));
        this.bi.segs = this.bi.segs.map((s) => (zh[s.chunk_id] ? { ...s, zh: zh[s.chunk_id] } : s));
        this.bi.cached = r.cached || this.bi.cached;
        // 注意：这里**不能**顺手预取下一页。预取一旦写在"翻译完成"回调里，
        // 就会形成 loadBi→fillZh→loadBi 的无限链，用户只是打开一页，
        // 后台却把整篇（乃至 541 页的书）全译完，模型账单直接失控。
        // 下一页只在用户真的滚动到底部时才加载（见 onBiScroll）。
      } catch (e) {
        console.warn("译文补齐失败", e);
      }
    },

    async checkBiJobStatus(docId) {
      try {
        const st = await fetch(`/api/documents/${docId}/bilingual/status`).then((x) => x.json());
        if (this.bi.docId !== docId) return;
        if (st.cached) this.bi.cached = st.cached;
        if (st.job && st.job.running) {
          this.bi.job = st.job;
          this.pollBiJob(docId);
        }
      } catch (e) {
        /* 状态探测失败不影响正常对照阅读 */
      }
    },

    pollBiJob(docId) {
      if (this._biJobTimer) clearInterval(this._biJobTimer);
      let lastDone = (this.bi.job && this.bi.job.done) || 0;
      this._biJobTimer = setInterval(async () => {
        if (!this.activeDoc || this.activeDoc.id !== docId || this.bi.docId !== docId) {
          clearInterval(this._biJobTimer);
          this._biJobTimer = null;
          return;
        }
        try {
          const st = await fetch(`/api/documents/${docId}/bilingual/status`).then((x) => x.json());
          if (this.bi.docId !== docId) return;
          this.bi.job = st.job || this.bi.job;
          this.bi.cached = st.cached || this.bi.cached;
          // 每完成新的一页，增量刷新已展开页的译文，无需苦等整篇跑完
          if (this.bi.job.done > lastDone && this.bi.loaded) {
            lastDone = this.bi.job.done;
            this.refreshLoaded();
          }
          if (!this.bi.job.running) {
            clearInterval(this._biJobTimer);
            this._biJobTimer = null;
            if (this.bi.loaded) this.refreshLoaded();
            if (this.bi.job.error) ElementPlus.ElMessage.error(this.bi.job.error);
            else ElementPlus.ElMessage.success("整篇翻译完成");
          }
        } catch (e) {
          /* 单次轮询网络波动不终止任务 */
        }
      }, 1500);
    },

    async translateAll() {
      const doc = this.activeDoc;
      if (!doc) return;
      const docId = doc.id;
      const r = await fetch(`/api/documents/${docId}/bilingual/translate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: true }),
      }).then((x) => x.json());

      if (r.job && r.job.error) {
        ElementPlus.ElMessage.warning(r.job.error);
        return;
      }
      this.bi.job = r.job || { running: true, done: 0, total: this.pageCount };
      ElementPlus.ElMessage.info(r.message || "已开始整篇翻译");
      this.pollBiJob(docId);
    },

    async refreshLoaded() {
      const docId = this.bi.docId;
      const zh = {};
      for (let p = 1; p <= this.bi.loaded; p += 4) {
        const r = await fetch(
          `/api/documents/${docId}/bilingual?page=${p}&pages=${Math.min(4, this.bi.loaded - p + 1)}&translate=0`
        ).then((x) => x.json());
        (r.segments || []).forEach((s) => (zh[s.chunk_id] = s.zh));
      }
      this.bi.segs = this.bi.segs.map((s) => (zh[s.chunk_id] ? { ...s, zh: zh[s.chunk_id] } : s));
    },

    // 点段落 → 回到原文同一页同一 bbox：对照阅读与锚点溯源共用一套坐标
    async biJump(seg) {
      const [x0, y0, x1, y1] = (seg.bbox || "0,0,0,0").split(",").map(Number);
      this.centerView = "reader";
      this.mobilePane = "reader";
      this.rightCollapsed = this.rightReadPref;
      this._resizeCanvases();
      await this.jump({ page: seg.page, bbox: [x0, y0, x1, y1], doc_id: this.activeDocId, text: seg.en });
    },

    // 图/表段落的裁剪预览：图注文字由段落渲染，这里只出图形本体
    figureUrl(docId, chunkId) {
      return `/api/documents/${docId}/figures/${chunkId}.png`;
    },

    // 公式块直接出原版 PDF 裁剪高清图（合并后的完整公式 bbox），避免抽字把上下标拆碎
    formulaImgUrl(docId, seg) {
      const bb = seg && seg.bbox ? `bbox=${encodeURIComponent(seg.bbox)}&` : "";
      return `/api/documents/${docId}/formulas/${seg.chunk_id}.png?${bb}v=3`;
    },

    // 公式块按需 VLM 转 LaTeX 并交由 KaTeX 渲染
    async convertFormula(seg) {
      if (!this.activeDoc || !seg || !seg.chunk_id) return;
      const cid = seg.chunk_id;
      const prev = this.formulaLatex[cid] || {};
      const refresh = !!prev.latex;
      this.formulaLatex = { ...this.formulaLatex, [cid]: { ...prev, loading: true } };
      try {
        const params = [];
        if (refresh) params.push("refresh=true");
        if (seg.bbox) params.push(`bbox=${encodeURIComponent(seg.bbox)}`);
        const q = params.length ? `?${params.join("&")}` : "";
        const r = await fetch(`/api/documents/${this.activeDoc.id}/formulas/${cid}/latex${q}`).then((x) => x.json());
        if (r && r.latex) {
          this.formulaLatex = {
            ...this.formulaLatex,
            [cid]: { loading: false, latex: r.latex, source: r.source || "text_fallback", cached: !!r.cached },
          };
          ElementPlus.ElMessage.success(r.source === "vlm" ? "公式已转为 LaTeX" : "当前未启用 VLM，已展示原文公式");
        } else {
          this.formulaLatex = { ...this.formulaLatex, [cid]: { ...prev, loading: false } };
          ElementPlus.ElMessage.warning((r && r.detail) || "公式识别未返回内容");
        }
      } catch (e) {
        this.formulaLatex = { ...this.formulaLatex, [cid]: { ...prev, loading: false } };
        ElementPlus.ElMessage.error("公式转 LaTeX 失败");
      }
    },

    renderLatexHtml(tex) {
      if (!tex) return "";
      if (window.katex && typeof window.katex.renderToString === "function") {
        try {
          return window.katex.renderToString(tex, { displayMode: true, throwOnError: false });
        } catch (e) {
          /* KaTeX 失败时退回安全转义文本 */
        }
      }
      return String(tex).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    },

    async copyFormula(tex) {
      try {
        await navigator.clipboard.writeText(tex || "");
        ElementPlus.ElMessage.success("LaTeX 已复制");
      } catch (e) {
        ElementPlus.ElMessage.warning("复制失败，请手动选中复制");
      }
    },

    // 图谱的文献筛选（只把勾选的文献送进建图，不是把别的节点藏起来：
    // 后端在子图上重算 PageRank 与角色，否则被选中的边缘节点会继承库外的影响力）
    openGraphPick() {
      if (!this.docs.length) {
        ElementPlus.ElMessage.warning("文献库为空，先导入文献");
        return;
      }
      this.graphPick.ids = this.graphPick.applied.length
        ? [...this.graphPick.applied]
        : this.docs.map((d) => d.id);
      this.graphPick.visible = true;
    },

    graphPickAll() {
      this.graphPick.ids = this.docs.map((d) => d.id);
    },

    graphPickNone() {
      this.graphPick.ids = [];
    },

    async applyGraphPick() {
      if (!this.graphPick.ids.length) {
        ElementPlus.ElMessage.warning("至少选一篇文献；如果想回到全库，点「全选」再构建");
        return;
      }
      // 全选等价于全库：回落到不带 doc_ids 的路径，免得同一张图在缓存里存两份
      this.graphPick.applied = this.graphPick.ids.length === this.docs.length
        ? []
        : [...this.graphPick.ids];
      this.graphPick.visible = false;
      await this.loadGraph(true);
      const n = (this.graph.nodes || []).length;
      ElementPlus.ElMessage.success(
        this.graphPick.applied.length ? `已按 ${n} 篇文献重新建图` : "已恢复全库图谱"
      );
    },

    async loadGraph(force) {
      this.graphLoading = true;
      try {
        // 只在"确实筛过"的时候带 doc_ids：全选等于全库，走不带参的旧路径，
        // 这样默认打开图谱仍然是 39 篇 213 边，和之前完全一致。
        const qs = new URLSearchParams();
        if (force) qs.set("refresh", "true");
        if (this.graphPick.applied.length) qs.set("doc_ids", this.graphPick.applied.join(","));
        const r = await fetch(`/api/graph${qs.toString() ? "?" + qs.toString() : ""}`).then((x) => x.json());
        this.graph = r;
        this.selectedNode = null;   // 换了文献集合，旧选中节点可能已不在图上
        await nextTick();
        this.renderGraph();
        if (force) ElementPlus.ElMessage.success("已重算图谱");
      } catch (e) {
        ElementPlus.ElMessage.error("图谱加载失败：" + e);
      } finally {
        this.graphLoading = false;
      }
    },

    renderGraph() {
      const el = this.$refs.graphEl;
      if (!el) return;
      if (!window.echarts) {
        ensureEcharts().then((ok) => { if (ok) this.renderGraph(); });
        return;
      }
      if (!_chart) _chart = window.echarts.init(el, null, { renderer: "canvas" });
      _chart.resize();

      const roleColor = {
        cornerstone: "#d94f4f",
        bridge: "#8a63d2",
        normal: "#4a7fd4",
        peripheral: "#9aa4b2",
      };
      const focus = this.graphFocus();
      _chart.setOption(
        {
          tooltip: {
            formatter: (p) => {
              if (p.dataType !== "node") return "";
              const v = p.data.value;
              return `<b>${v.label}</b><br/>被引 ${v.in_degree} · 引文 ${v.out_degree}<br/>PageRank ${v.pagerank}`;
            },
          },
          series: [{ type: "graph", ...this.graphSeries() }],
          animationDuration: 700,
        },
        true
      );

      _chart.off("click");
      _chart.on("click", (p) => {
        if (p.dataType === "node") {
          // 再点同一个节点 = 取消聚焦，回到全局视图
          this.selectedNode = this.selectedNode && this.selectedNode.id === p.data.value.id
            ? null : p.data.value;
        } else {
          this.selectedNode = null;
        }
        this.applyGraphFocus();
      });
    },

    // 选中某篇后，它的直接邻居（谁引它 / 它引谁）要把标题显示出来：
    // 默认只有基石/桥接常显标签，39 篇全显会糊成一片；但聚焦之后"这些分支叫什么"
    // 恰恰是点这一下想知道的答案，藏起来就没意义了。
    graphFocus() {
      const sel = this.selectedNode && this.selectedNode.id;
      const nb = new Set();
      if (sel) {
        for (const e of this.graph.edges || []) {
          if (e.source === sel) nb.add(e.target);
          else if (e.target === sel) nb.add(e.source);
        }
      }
      return { sel, nb };
    },

    graphSeries() {
      const roleColor = {
        cornerstone: "#d94f4f", bridge: "#8a63d2", normal: "#4a7fd4", peripheral: "#9aa4b2",
      };
      const { sel, nb } = this.graphFocus();
      const data = (this.graph.nodes || []).map((n) => {
        const inFocus = !sel || n.id === sel || nb.has(n.id);
        return {
          id: n.id,
          name: n.label,
          symbolSize: n.size,
          value: n,
          itemStyle: { color: roleColor[n.role] || "#4a7fd4", opacity: inFocus ? 1 : 0.16 },
          label: {
            // 每个节点都显示标题——这是明确要求：图上不许有"没有名字的圈"。
            // 挤的问题是靠上面的文献选择器解决（少选几篇），不是靠藏标签。
            show: true,
            fontSize: n.id === sel ? 13 : 10.5,
            fontWeight: n.id === sel ? "bold" : "normal",
          },
          category: n.cluster,
        };
      });
      const links = (this.graph.edges || []).map((e) => {
        const hot = sel && (e.source === sel || e.target === sel);
        return {
          source: e.source,
          target: e.target,
          lineStyle: { width: hot ? 2.2 : 1, opacity: sel ? (hot ? 0.95 : 0.1) : 0.75 },
        };
      });
      return {
        layout: "force",
        roam: true,
        draggable: true,
        zoom: Number(((this.graphZoom / 100) * 0.74).toFixed(2)),
        // 39 篇 213 条边，适当收敛初始缩放让整张图完整落在画布内不被边缘裁切
        force: { repulsion: [520, 1050], edgeLength: [105, 230], gravity: 0.055 },
        scaleLimit: { min: 0.35, max: 3 },
        emphasis: { focus: "adjacency", lineStyle: { width: 2.5 } },
        // 保留所有节点标题，同时用 shiftY 垂直避让重叠，既不隐藏也不互相压字
        labelLayout: { hideOverlap: false, moveOverlap: "shiftY" },
        label: {
          position: "right", fontSize: 10.5, color: "#1e293b",
          textBorderColor: "#ffffff", textBorderWidth: 2.5,
          formatter: (p) => (p.name || "").slice(0, 24),
        },
        lineStyle: { color: "#cbd5e1", width: 1, curveness: 0.12, opacity: 0.72 },
        edgeSymbol: ["none", "arrow"],
        edgeSymbolSize: [0, 6],
        data,
        links,
      };
    },

    // 从侧卡点邻居：把焦点移过去，图上随之重聚焦
    focusNode(n) {
      if (!n) return;
      this.selectedNode = n;
      this.applyGraphFocus();
    },

    // 只更新样式，不重建图表：notMerge 会让力导向重新布局，整片节点跳走。
    applyGraphFocus() {
      if (!_chart) return;
      _chart.setOption({ series: [this.graphSeries()] });
    },

    roleName(role) {
      return { cornerstone: "基石论文", bridge: "桥接论文", peripheral: "边缘论文", normal: "普通" }[role] || role;
    },

    async genSurvey() {
      if (!this.graph.nodes || !this.graph.nodes.length) {
        ElementPlus.ElMessage.warning("文献库为空，先导入文献");
        return;
      }
      this.survey.loading = true;
      try {
        const payload = { max_papers: 8 };
        if (this.graphPick.applied && this.graphPick.applied.length) {
          payload.doc_ids = this.graphPick.applied;
        }
        const r = await fetch("/api/graph/survey", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }).then((x) => x.json());
        if (r.detail) {
          ElementPlus.ElMessage.error(r.detail);
          return;
        }
        this.survey.html = mdToHtml(r.survey || "");
        this.survey.papers = (r.papers || []).map((p) => ({
          ...p,
          title: p.title || "（无标题）",
        }));
        this.survey.visible = true;
      } catch (e) {
        ElementPlus.ElMessage.error("综述生成失败：" + e);
      } finally {
        this.survey.loading = false;
      }
    },

    // 未来工作探索（赛题 1.5.4）。内容由后端从各篇 Future Work / Limitations 原句抽取，
    // 这里只取一次、原样列出：不写第二次加工，免得"Agent 提出"变成"前端编的"。
    async openFutureWork() {
      if (!this.docs.length) {
        ElementPlus.ElMessage.warning("文献库为空，先导入文献");
        return;
      }
      this.fw.loading = true;
      try {
        const sub = (this.graphPick.applied && this.graphPick.applied.length)
          ? `&doc_ids=${encodeURIComponent(this.graphPick.applied.join(","))}`
          : "";
        const r = await fetch(`/api/research/future-work?limit=40${sub}`).then((x) => x.json());
        if (r.detail) {
          ElementPlus.ElMessage.error(r.detail);
          return;
        }
        this.fw.items = r.items || [];
        this.fw.method = r.method || "";
        this.fw.stats = r.stats || null;
        this.fw.visible = true;
      } catch (e) {
        ElementPlus.ElMessage.error("获取未来工作方向失败：" + e);
      } finally {
        this.fw.loading = false;
      }
    },

    async openFromGraph(node) {
      const d = this.docs.find((x) => x.id === node.id);
      this.centerView = "reader";
      this.rightCollapsed = this.rightReadPref;
      if (d) {
        await this.openDoc(d);
      } else {
        this.activeDoc = {
          id: node.id,
          filename: node.filename || node.label,
          title: node.label,
          page_count: node.pages || 1,
        };
        this.pageCount = node.pages || 1;
        this.page = 1;
      }
      this._resizeCanvases();
    },

    /* ---------------- 阶段 2：写作助手高可视化 + 版本历史无损回退 + 对话迭代 ---------------- */
    writeSessionKey() {
      return this.activeWriteSessionId || "default";
    },

    async loadWriteVersions(tool) {
      try {
        const sk = encodeURIComponent(this.writeSessionKey());
        const r = await fetch(`/api/write/versions?tool_type=${tool}&session_key=${sk}`).then((x) => x.json());
        if (r && r.ok && Array.isArray(r.versions)) {
          this.wVer[tool].list = r.versions;
          if (r.versions.length && !this.wVer[tool].activeId) {
            this.wVer[tool].activeId = r.versions[r.versions.length - 1].id;
          }
        }
      } catch (_) {}
    },

    async saveWriteVersion(tool, instruction, title, payload) {
      try {
        const resp = await fetch("/api/write/versions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            tool_type: tool,
            session_key: this.writeSessionKey(),
            instruction: instruction || "初稿生成",
            title: title || "",
            payload: payload || {},
          }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok && r.version) {
          this.wVer[tool].list.push(r.version);
          this.wVer[tool].activeId = r.version.id;
        }
      } catch (_) {}
    },

    isViewingOldVersion(tool) {
      const box = this.wVer[tool];
      if (!box || box.list.length < 2 || !box.activeId) return false;
      return box.activeId !== box.list[box.list.length - 1].id;
    },

    async previewWriteVersion(tool, v) {
      if (!v || !v.payload) return;
      this.wVer[tool].activeId = v.id;
      const p = v.payload;
      if (tool === "outline" && p.result) {
        this.wr.result = p.result;
        if (p.idea) this.wr.idea = p.idea;
        if (this.wViz.outlineView === "mindmap") {
          await this.$nextTick();
          this.renderOutlineMindmap();
        }
      } else if (tool === "topology" && p.result) {
        this.wv.topology = p.result;
        await this.$nextTick();
        this.renderTopoActive();
      } else if (tool === "chart" && p.result) {
        this.wv.chart = p.result;
        if (p.csv) this.wv.csv = p.csv;
        if (p.cKind) this.wv.cKind = p.cKind;
        if (p.cFmt) this.wv.cFmt = p.cFmt;
        if (p.cTitle) this.wv.cTitle = p.cTitle;
        await this.$nextTick();
        this.renderChartChart();
      }
    },

    async rollbackWriteVersion(tool) {
      const box = this.wVer[tool];
      const v = (box && box.list || []).find((x) => x.id === box.activeId);
      if (!v) return;
      await this.saveWriteVersion(tool, `回退恢复自 v${v.version_num}`, v.title, v.payload);
      this.saveWriteSessions();
      ElementPlus.ElMessage.success(`已无损回退至 v${v.version_num}（历史版本全部保留）`);
    },

    outlineBullets(text) {
      const raw = String(text || "").trim();
      if (!raw) return [];
      const parts = raw
        .split(/(?:\n+|(?<=[。！？.!?])\s+)/)
        .map((s) => s.trim())
        .filter((s) => s.length > 2);
      return parts.length ? parts.slice(0, 6) : [raw];
    },

    toggleOutlineNode(key) {
      this.wViz.collapsedSecs = {
        ...this.wViz.collapsedSecs,
        [key]: !this.wViz.collapsedSecs[key],
      };
    },

    focusOutlineRefine(secKey) {
      this.wr.refineSec = secKey || "all";
      this.$nextTick(() => {
        const inp = this.$refs.outlineRefineInp;
        if (inp && inp.focus) inp.focus();
      });
    },

    quickRefineOutline(inst, sec) {
      this.wr.refineSec = sec || "all";
      this.wr.refineInst = inst;
      this.refineOutline();
    },

    onOutlineViewChange() {
      if (this.wViz.outlineView === "mindmap") {
        this.$nextTick(() => this.renderOutlineMindmap());
      }
    },

    renderOutlineMindmap(retry = 0) {
      const res = this.wr.result;
      const el = this.$refs.outlineMindmap;
      if (!res || !el) return;
      if (!window.echarts) {
        ensureEcharts().then((ok) => { if (ok) this.renderOutlineMindmap(retry); });
        return;
      }
      const availW = el.clientWidth;
      if (availW < 40) {
        if (retry < 6) setTimeout(() => this.renderOutlineMindmap(retry + 1), 80);
        return;
      }
      if (_outlineMindmap && _outlineMindmap.getDom() !== el) {
        _outlineMindmap.dispose();
        _outlineMindmap = null;
      }
      if (!_outlineMindmap) _outlineMindmap = window.echarts.init(el, null, { renderer: "canvas", width: availW });
      else _outlineMindmap.resize({ width: availW });

      const treeData = {
        name: (res.title || "论文框架").slice(0, 32),
        itemStyle: { color: "#1d4ed8", borderColor: "#1d4ed8" },
        label: { backgroundColor: "#eff6ff", borderColor: "#93c5fd", borderWidth: 1, borderRadius: 8, padding: [6, 10], color: "#1e3a8a", fontWeight: 600 },
        children: (res.sections || []).map((s, idx) => ({
          name: `${String(idx + 1).padStart(2, "0")} ${s.name}`,
          itemStyle: { color: "#0a84ff", borderColor: "#0a84ff" },
          label: { backgroundColor: "#ffffff", borderColor: "#cbd5e1", borderWidth: 1, borderRadius: 8, padding: [5, 9], color: "#0f172a", fontWeight: 600 },
          children: this.outlineBullets(s.text).slice(0, 3).map((b) => ({
            name: b.replace(/\s+/g, " ").slice(0, 34) + (b.length > 34 ? "…" : ""),
            itemStyle: { color: "#64748b", borderColor: "#94a3b8" },
            label: { color: "#475569", fontSize: 11.5 },
          })),
        })),
      };
      _outlineMindmap.setOption({
        tooltip: { trigger: "item", triggerOn: "mousemove" },
        series: [{
          type: "tree",
          data: [treeData],
          top: "4%", left: "16%", bottom: "4%", right: "24%",
          symbolSize: 8,
          roam: true,
          expandAndCollapse: true,
          initialTreeDepth: 2,
          lineStyle: { color: "#94a3b8", width: 1.5, curveness: 0.45 },
          label: { position: "left", verticalAlign: "middle", align: "right", fontSize: 12 },
          leaves: { label: { position: "right", verticalAlign: "middle", align: "left" } },
          animationDuration: 360,
        }],
      }, true);
    },

    downloadMindmapPng() {
      this.downloadCanvasPng(_outlineMindmap, "paper_mindmap");
    },

    async renderTopoActive() {
      if (!this.wv.topology) return;
      if (this.wViz.topoView === "mermaid") {
        await this.renderTopoMermaid();
      } else {
        await this.$nextTick();
        this.renderTopoChart();
      }
    },

    async renderTopoMermaid() {
      const topo = this.wv.topology;
      const buildSafeMermaid = () => {
        const nodes = (topo && Array.isArray(topo.nodes) ? topo.nodes : []);
        const edges = (topo && Array.isArray(topo.edges) ? topo.edges : []);
        if (!nodes.length) return "";
        const safeId = (s, idx) => "n_" + String(s || idx).replace(/[^a-zA-Z0-9_]/g, "_");
        const idMap = new Map();
        const lines = ["flowchart LR"];
        nodes.forEach((n, idx) => {
          const nid = safeId(n.id || n.name || idx, idx);
          idMap.set(n.id || n.name, nid);
          const lbl = String(n.label || n.name || n.id || ("Node " + idx)).replace(/"/g, "'").replace(/[\r\n]+/g, " ");
          lines.push(`  ${nid}["${lbl}"]`);
        });
        edges.forEach((e) => {
          const s = idMap.get(e.source || e.from);
          const t = idMap.get(e.target || e.to);
          if (!s || !t) return;
          const elbl = e.label ? `|"${String(e.label).replace(/"/g, "'")}"|` : "";
          lines.push(`  ${s} -->${elbl} ${t}`);
        });
        return lines.join("\n");
      };
      const code = (topo && topo.codes && topo.codes.mermaid) || buildSafeMermaid();
      if (!code) {
        this.wViz.topoView = "echarts";
        this.renderTopoChart();
        return;
      }
      const ok = await ensureMermaid();
      if (!ok || !window.mermaid) {
        this.wViz.topoView = "echarts";
        this.renderTopoChart();
        return;
      }
      try {
        const themeVars = TOPO_THEMES[this.wViz.topoTheme] || TOPO_THEMES.ieee;
        window.mermaid.initialize({
          startOnLoad: false,
          theme: "base",
          themeVariables: { fontFamily: "-apple-system, Microsoft YaHei, sans-serif", fontSize: "13px", ...themeVars },
          securityLevel: "loose",
          flowchart: { htmlLabels: true, useMaxWidth: true, curve: "basis", padding: 14 },
        });
        const id = "mmd_topo_" + Date.now();
        let rendered = null;
        try {
          rendered = await window.mermaid.render(id, code);
        } catch (_firstErr) {
          const fallbackCode = buildSafeMermaid();
          if (!fallbackCode) throw _firstErr;
          rendered = await window.mermaid.render(id + "_fb", fallbackCode);
        }
        this.wv.svg = rendered && rendered.svg ? rendered.svg : "";
      } catch (e) {
        console.warn("Mermaid 渲染回退 ECharts:", e);
        ElementPlus.ElMessage.warning("当前架构图语法含 Mermaid 暂不支持的字符，已自动切回分层拓扑画布");
        this.wViz.topoView = "echarts";
        this.$nextTick(() => this.renderTopoChart());
      }
    },

    downloadTopoSvg() {
      if (!this.wv.svg) {
        ElementPlus.ElMessage.warning("SVG 尚未渲染完成");
        return;
      }
      const blob = new Blob([this.wv.svg], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "architecture.svg";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },

    quickRefineTopo(inst) {
      this.wv.refine = inst;
      this.refineTopology();
    },

    quickRefineChart(inst) {
      this.wv.cRefine = inst;
      this.refineChart();
    },

    async refineChart() {
      const inst = (this.wv.cRefine || "").trim();
      if (inst.length < 2) {
        ElementPlus.ElMessage.warning("请输入图表修改意见，例如：改成折线图按降序排列");
        return;
      }
      const csv = (this.wv.csv || "").trim();
      if (!csv || this.wv.cRLoading || this.wv.cLoading) return;
      this.wv.cRLoading = true;
      this.wv.cError = "";
      try {
        const r = await fetch("/api/write/chart/refine", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            csv,
            kind: this.wv.cKind,
            format: this.wv.cFmt,
            title: (this.wv.cTitle || "").trim() || "实验结果",
            instruction: inst,
          }),
        }).then((x) => x.json());
        if (!r.ok) {
          ElementPlus.ElMessage.error(r.error || r.detail || "图表修改失败");
        } else {
          if (r.refined_csv) this.wv.csv = r.refined_csv;
          if (r.kind) this.wv.cKind = r.kind;
          if (r.format) this.wv.cFmt = r.format;
          if (r.title) this.wv.cTitle = r.title;
          const hints = r.visual_hints || {};
          if (hints.palette) this.wViz.chartPalette = hints.palette;
          if (typeof hints.showLabels === "boolean") this.wViz.chartLabels = hints.showLabels;
          if (typeof hints.smooth === "boolean") this.wViz.chartSmooth = hints.smooth;
          if (typeof hints.stack === "boolean") this.wViz.chartStack = hints.stack;
          this.wv.chart = r;
          this.wv.cRefine = "";
          this.wv.chartStale = false;
          this.saveWriteSessions();
          this.saveWriteVersion("chart", inst, r.title || this.wv.cTitle, {
            csv: this.wv.csv, cKind: this.wv.cKind, cFmt: this.wv.cFmt, cTitle: this.wv.cTitle, result: r,
          });
          await this.$nextTick();
          this.renderChartChart();
          ElementPlus.ElMessage.success("图表已按指令重新生成并留存新版本");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("图表修改请求失败");
      } finally {
        this.wv.cRLoading = false;
      }
    },

    /* ---------------- v3.0 账号认证与云端/本地 Ollama 平滑切换 ---------------- */
    async initAuth() {
      try {
        const savedUser = localStorage.getItem("sciagent_remember_user");
        if (savedUser) this.auth.username = savedUser;
      } catch (_) {}
      try {
        const r = await fetch("/api/auth/me").then((x) => x.json());
        if (r && r.authenticated && r.user) {
          this.auth.user = r.user;
          if (this.ann) this.ann.author = r.user.nickname || r.user.username;
          this.loadChatRooms();
          this.connectChatWs();
          if (this.activeDocId) this.loadAnnotations(this.activeDocId);
        }
      } catch (_) {
        // ignore network hiccup on startup
      } finally {
        this.auth.checked = true;
      }
    },

    async submitAuth() {
      this.auth.error = "";
      const isReg = this.auth.mode === "register";
      const uname = (this.auth.username || "").trim();
      const pwd = this.auth.password || "";
      if (!uname || !pwd) {
        this.auth.error = "请填写账号和密码";
        return;
      }
      if (uname.length < 2) {
        this.auth.error = "账号至少需要 2 位字符";
        return;
      }
      if (isReg && pwd.length < 4) {
        this.auth.error = "密码至少需要 4 位字符";
        return;
      }
      this.auth.loading = true;
      try {
        const url = isReg ? "/api/auth/register" : "/api/auth/login";
        const payload = isReg
          ? {
              username: uname,
              password: pwd,
              nickname: this.auth.nickname,
              remember_me: this.auth.remember,
            }
          : {
              username: uname,
              password: pwd,
              remember_me: this.auth.remember,
            };
        const resp = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          let errMsg = isReg ? "注册失败" : "登录失败";
          if (typeof r.detail === "string" && r.detail.trim()) {
            errMsg = r.detail;
          } else if (Array.isArray(r.detail) && r.detail.length) {
            const first = r.detail[0] || {};
            const loc = Array.isArray(first.loc) ? first.loc.join(".") : "";
            if (loc.includes("password") && first.type === "string_too_short") {
              errMsg = `密码至少需要 ${(first.ctx && first.ctx.min_length) || 4} 位字符`;
            } else if (loc.includes("username") && first.type === "string_too_short") {
              errMsg = `账号至少需要 ${(first.ctx && first.ctx.min_length) || 2} 位字符`;
            } else if (first.type === "string_too_long") {
              errMsg = "输入内容超出长度限制";
            } else {
              errMsg = "输入格式有误，请检查后重试";
            }
          }
          this.auth.error = errMsg;
          return;
        }
        try {
          if (this.auth.remember) {
            localStorage.setItem("sciagent_auth_token", r.token);
            localStorage.setItem("sciagent_remember_user", this.auth.username);
            sessionStorage.removeItem("sciagent_auth_token");
          } else {
            sessionStorage.setItem("sciagent_auth_token", r.token);
            localStorage.removeItem("sciagent_auth_token");
            localStorage.removeItem("sciagent_remember_user");
          }
        } catch (_) {}
        this.auth.user = r.user;
        this.auth.password = "";
        if (this.ann) this.ann.author = r.user.nickname || r.user.username;
        // 多用户隔离：登录或注册新账号后必须清空上一状态的文献并重新拉取当前账号的专属文献库
        this.activeDoc = null;
        this.docs = [];
        this.selection = [];
        this.sections = [];
        this.highlights = [];
        this.refIndex = {};
        await Promise.all([this.loadInfo(), this.loadDocs()]);
        this.loadChatRooms();
        this.connectChatWs();
        if (this.activeDocId) this.loadAnnotations(this.activeDocId);
        if (isReg) {
          ElementPlus.ElMessage.success(`注册成功！已分配专属科研 ID：${r.user.research_id}`);
        } else {
          ElementPlus.ElMessage.success(`欢迎回来，${r.user.nickname || r.user.username}`);
        }
      } catch (e) {
        this.auth.error = "请求失败，请检查服务是否运行";
      } finally {
        this.auth.loading = false;
      }
    },

    async logoutAuth() {
      try { await fetch("/api/auth/logout", { method: "POST" }); } catch (_) {}
      try {
        localStorage.removeItem("sciagent_auth_token");
        sessionStorage.removeItem("sciagent_auth_token");
      } catch (_) {}
      this.disconnectChatWs();
      this.chat.rooms = [];
      this.chat.messages = [];
      this.chat.activeRoomId = "";
      this.chat.totalUnread = 0;
      this.chat.open = false;
      this.auth.user = null;
      this.auth.profilePop = false;
      this.auth.editingNick = false;
      this.docs = [];
      this.activeDoc = null;
      this.selection = [];
      this.sections = [];
      this.highlights = [];
      this.refIndex = {};
      this.graph = { nodes: [], edges: [], stats: null, clusters: [] };
      ElementPlus.ElMessage.info("已退出登录");
    },

    async copyResearchId() {
      const rid = this.auth.user && this.auth.user.research_id;
      if (!rid) return;
      try {
        await navigator.clipboard.writeText(rid);
        ElementPlus.ElMessage.success(`已复制科研 ID：${rid}`);
      } catch (_) {
        ElementPlus.ElMessage.info(`你的科研 ID：${rid}`);
      }
    },

    async saveNickname() {
      const nick = (this.auth.nickDraft || "").trim();
      if (!nick) return;
      const resp = await fetch("/api/auth/me", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nickname: nick }),
      });
      const r = await resp.json().catch(() => ({}));
      if (resp.ok && r.ok && r.user) {
        this.auth.user = r.user;
        if (this.ann) this.ann.author = r.user.nickname;
        this.auth.editingNick = false;
        ElementPlus.ElMessage.success("昵称已更新");
      } else {
        ElementPlus.ElMessage.error(r.detail || "更新失败");
      }
    },

    alertLocalUnavailable(featureName) {
      const label = featureName ? `「${featureName}」` : "";
      ElementPlus.ElMessageBox.confirm(
        `${label}本地模型此功能不可用，请切回云端模型后再试。`,
        "本地模型功能提示",
        {
          confirmButtonText: "切回云端模型",
          cancelButtonText: "保持本地",
          type: "warning",
        }
      )
        .then(() => this.switchWorkMode("cloud"))
        .catch(() => {});
    },

    async switchWorkMode(target) {
      const toLocal = target === "local";
      if (toLocal === this.localOfflineUi) return;
      this.sysPop = false;
      try {
        const resp = await fetch("/api/system/llm-route", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ route: toLocal ? "local" : "cloud" }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          ElementPlus.ElMessage.error(r.detail || (toLocal ? "切换本地模型失败：请先确认本机 Ollama 已启动" : "切回云端模型失败"));
          return;
        }
        if (r.llm && this.info) this.info.llm = r.llm;
      } catch (_) {
        ElementPlus.ElMessage.error("网络异常，切换模型路由失败");
        return;
      }
      if (toLocal) {
        this.localOfflineUi = true;
        this.askRoute = "local";
        if (this.chat) this.chat.open = false;
        if (this.disc) this.disc.visible = false;
        if (this.forward) this.forward.open = false;
        if (this.centerView === "graph") {
          this.centerView = "reader";
          this.onViewChange("reader");
        }
        if (this.centerView === "write") {
          this.wr.tab = "translate";
        }
        if (this.localReady && this.offlineExpose && this.offlineInfo && this.offlineInfo.ready && !this.offlineMode) {
          try { await this.toggleOffline(true); } catch (_) {}
        }
        ElementPlus.ElMessage.success(
          `已切换至本地 Ollama（${this.localCfg.model}）：问答与所有翻译均严格走本地模型`
        );
      } else {
        this.localOfflineUi = false;
        this.askRoute = "cloud";
        if (this.offlineMode) {
          try { await this.toggleOffline(false); } catch (_) {}
        }
        ElementPlus.ElMessage.success("已切回云端协同模式，全部功能已恢复");
      }
    },

    async saveOllamaConfig(probe = true) {
      this.localCfg.testing = true;
      try {
        const resp = await fetch("/api/system/ollama/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            base_url: this.localCfg.baseUrl,
            model: this.localCfg.model,
            probe,
          }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok && r.local) {
          this.info.local = r.local;
          if (r.local.available) {
            ElementPlus.ElMessage.success(`本地 Ollama 已连通（${r.local.model}，${r.local.latency_ms || 0}ms）`);
          } else {
            ElementPlus.ElMessage.warning(r.local.reason || "已保存配置，但暂未检测到本机 Ollama 服务");
          }
        }
      } catch (_) {
        ElementPlus.ElMessage.error("保存配置失败");
      } finally {
        this.localCfg.testing = false;
      }
    },

    /* ---------------- 阶段 3：类抖音私信 & 研究分组群聊 + WebSocket + 富卡片转发 ---------------- */
    _authToken() {
      try {
        return localStorage.getItem("sciagent_auth_token")
          || sessionStorage.getItem("sciagent_auth_token") || "";
      } catch (_) {
        return "";
      }
    },

    connectChatWs() {
      this.disconnectChatWs();
      const tok = this._authToken();
      if (!tok || !this.auth.user) return;
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      try {
        const ws = new WebSocket(`${proto}//${location.host}/ws/chat?token=${encodeURIComponent(tok)}`);
        _chatWs = ws;
        ws.onmessage = (ev) => {
          if (ev.data === "pong") return;
          let msg = null;
          try { msg = JSON.parse(ev.data); } catch (_) { return; }
          if (!msg) return;
          if (msg.event === "new_message" && msg.message) {
            if (this.chat.open && this.chat.activeRoomId === msg.room_id) {
              const dup = this.chat.messages.some((x) => x.id === msg.message.id);
              if (!dup) {
                this.chat.messages.push(msg.message);
                this.$nextTick(() => this._scrollChatBottom());
              }
              fetch(`/api/chat/rooms/${msg.room_id}/read`, { method: "POST" }).catch(() => {});
            }
            this.loadChatRooms();
          } else if (msg.event === "message_recalled" && msg.message_id) {
            if (this.chat.activeRoomId === msg.room_id) {
              const idx = (this.chat.messages || []).findIndex((x) => x.id === msg.message_id);
              if (idx >= 0) {
                if (msg.message) {
                  this.chat.messages.splice(idx, 1, msg.message);
                } else {
                  this.chat.messages.splice(idx, 1, {
                    ...this.chat.messages[idx],
                    msg_type: "recalled",
                    content: "",
                    payload: { recalled: true },
                  });
                }
              }
            }
            this.loadChatRooms();
          } else if (msg.event === "member_removed") {
            if (this.chat.membersOpen && this.chat.activeRoomId === msg.room_id) {
              this.openGroupMembers();
            }
            this.loadChatRooms();
          } else if (msg.event === "message_edited" && msg.message) {
            if (this.chat.activeRoomId === msg.room_id) {
              const idx = (this.chat.messages || []).findIndex((x) => x.id === msg.message.id);
              if (idx >= 0) this.chat.messages.splice(idx, 1, msg.message);
            }
            this.loadChatRooms();
          } else if (msg.event === "room_read") {
            if (this.chat.open && this.chat.activeRoomId === msg.room_id) {
              this.refreshActiveMessagesSilent();
            }
          } else if (msg.event === "friend_request") {
            this.loadChatRooms();
            const who = (msg.from_user && (msg.from_user.nickname || msg.from_user.username)) || "新研究员";
            ElementPlus.ElMessage.info(`收到来自「${who}」的好友申请`);
          } else if (msg.event === "room_deleted") {
            if (this.chat.activeRoomId && msg.room_id === this.chat.activeRoomId) {
              this.chat.activeRoomId = "";
              this.chat.messages = [];
              this.chat.membersOpen = false;
              this.chat.docsOpen = false;
            }
            this.loadChatRooms();
          } else if (msg.event === "room_updated") {
            this.loadChatRooms();
          } else if (msg.event === "annotation_updated" && msg.doc_id) {
            if (msg.doc_id === this.activeDocId) {
              this.loadAnnotations(this.activeDocId);
            }
          }
        };
        ws.onclose = () => {
          if (_chatWs === ws) _chatWs = null;
          if (this.auth.user && !this.localOfflineUi) {
            _chatWsTimer = setTimeout(() => this.connectChatWs(), 4000);
          }
        };
      } catch (_) {}
    },

    disconnectChatWs() {
      if (_chatWsTimer) { clearTimeout(_chatWsTimer); _chatWsTimer = null; }
      if (_chatWs) {
        try { _chatWs.close(); } catch (_) {}
        _chatWs = null;
      }
    },

    async openChatDrawer() {
      if (this.localOfflineUi) {
        this.alertLocalUnavailable("私信与研究分组群聊");
        return;
      }
      this.chat.open = true;
      this._refreshGlass();
      await this.loadChatRooms();
      if (!this.chat.activeRoomId && this.chat.rooms.length) {
        this.selectChatRoom(this.chat.rooms[0]);
      }
    },

    async loadChatRooms() {
      if (!this.auth.user) return;
      try {
        const r = await fetch("/api/chat/rooms").then((x) => x.json());
        if (r && r.ok) {
          this.chat.rooms = r.rooms || [];
          this.chat.totalUnread = Number(r.total_unread) || 0;
          this.chat.pendingRequests = Number(r.pending_requests) || 0;
        }
      } catch (_) {}
    },

    async selectChatRoom(rm) {
      if (!rm) return;
      this.chat.activeRoomId = rm.id;
      this.chat.mentionOpen = false;
      this.chat.mentionQuery = "";
      this.chat.members = Array.isArray(rm.members) ? rm.members : [];
      this.chat.loadingMsgs = true;
      this._refreshGlass();
      if (rm.kind === "group") {
        fetch(`/api/chat/groups/${rm.id}/members`).then((x) => x.json()).then((mr) => {
          if (mr && mr.ok && Array.isArray(mr.members) && this.chat.activeRoomId === rm.id) {
            this.chat.members = mr.members;
            const cur = this.chat.rooms.find((r) => r.id === rm.id);
            if (cur) cur.members = mr.members;
          }
        }).catch(() => {});
      }
      try {
        const r = await fetch(`/api/chat/rooms/${rm.id}/messages`).then((x) => x.json());
        if (r && r.ok) {
          this.chat.messages = r.messages || [];
          rm.unread = 0;
          this.chat.totalUnread = (this.chat.rooms || []).reduce((s, x) => s + (x.unread || 0), 0);
          this.$nextTick(() => this._scrollChatBottom());
        }
      } finally {
        this.chat.loadingMsgs = false;
      }
    },

    canRecallMessage(cm) {
      if (!cm || cm.msg_type === "recalled") return false;
      let tsMs = 0;
      if (cm.created_ts) {
        tsMs = Number(cm.created_ts) * 1000;
      } else if (cm.created_at) {
        const parsed = Date.parse(String(cm.created_at).replace(" ", "T"));
        if (!Number.isNaN(parsed)) tsMs = parsed;
      }
      if (!tsMs) return false;
      return (Date.now() - tsMs) <= 120000;
    },

    async recallChatMessage(cm) {
      if (!cm || !cm.id) return;
      if (!this.canRecallMessage(cm)) {
        ElementPlus.ElMessage.warning("发送超过 2 分钟的消息无法撤回");
        return;
      }
      try {
        const resp = await fetch(`/api/chat/messages/${cm.id}`, { method: "DELETE" });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          const idx = (this.chat.messages || []).findIndex((x) => x.id === cm.id);
          if (idx >= 0) {
            const next = r.message || { ...cm, msg_type: "recalled", content: "", payload: { recalled: true } };
            this.chat.messages.splice(idx, 1, next);
          }
          ElementPlus.ElMessage.success("你撤回了一条消息");
          this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "撤回失败");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("撤回失败：" + e);
      }
    },

    async openGroupMembers() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "group") return;
      this.chat.membersOpen = true;
      this.chat.loadingMembers = true;
      try {
        const r = await fetch(`/api/chat/groups/${this.activeChatRoom.id}/members`).then((x) => x.json());
        if (r && r.members) {
          this.chat.members = r.members;
          this.chat.myRole = r.my_role || "";
        }
      } catch (_) {
      } finally {
        this.chat.loadingMembers = false;
      }
    },

    mentionMember(m) {
      const name = (m && (m.display_name || m.username)) || "";
      if (!name) return;
      this.chat.draft = (this.chat.draft ? this.chat.draft + " " : "") + `@${name} `;
      this.chat.membersOpen = false;
    },

    async removeGroupMember(m) {
      if (!this.activeChatRoom || !m) return;
      const isSelf = this.auth.user && m.user_id === this.auth.user.id;
      try {
        const resp = await fetch(`/api/chat/groups/${this.activeChatRoom.id}/members/${m.user_id}`, {
          method: "DELETE",
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success(isSelf ? "已退出群聊" : "已移除该成员");
          if (isSelf) {
            this.chat.membersOpen = false;
            this.chat.activeRoomId = "";
            this.chat.messages = [];
          } else {
            this.openGroupMembers();
          }
          this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "操作失败");
        }
      } catch (e) {
        ElementPlus.ElMessage.error("操作失败：" + e);
      }
    },

    renderChatTextHtml(txt) {
      const esc = String(txt || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
      return esc
        .replace(/@([^\s@<>&"']{1,24})/g, '<span class="cm-mention">@$1</span>')
        .replace(/\n/g, "<br>");
    },

    async renameActiveGroup() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "group") return;
      try {
        const res = await ElementPlus.ElMessageBox.prompt("输入新的研究分组名称", "修改群名", {
          inputValue: this.activeChatRoom.name || "",
          confirmButtonText: "保存",
          cancelButtonText: "取消",
        });
        const newName = (res.value || "").trim();
        if (!newName) return;
        const resp = await fetch(`/api/chat/groups/${this.activeChatRoom.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: newName }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success("群名称已更新");
          await this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "修改失败");
        }
      } catch (_) {}
    },

    async dissolveActiveGroup() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "group") return;
      try {
        await ElementPlus.ElMessageBox.confirm(
          `确定解散「${this.activeChatRoom.name}」吗？群内所有消息将被清空且无法恢复。`,
          "解散研究分组",
          { type: "warning", confirmButtonText: "确认解散", cancelButtonText: "取消" }
        );
        const resp = await fetch(`/api/chat/groups/${this.activeChatRoom.id}`, { method: "DELETE" });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success("研究分组已解散");
          this.chat.membersOpen = false;
          this.chat.activeRoomId = "";
          this.chat.messages = [];
          await this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "解散失败");
        }
      } catch (_) {}
    },

    async removeActiveFriend() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "dm" || !this.activeChatRoom.peer) return;
      const peer = this.activeChatRoom.peer;
      try {
        await ElementPlus.ElMessageBox.confirm(
          `确定删除好友「${peer.nickname || peer.username}」并清理私信记录吗？`,
          "删除好友",
          { type: "warning", confirmButtonText: "确认删除", cancelButtonText: "取消" }
        );
        const resp = await fetch(`/api/chat/friends/${peer.id}`, { method: "DELETE" });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success("已删除好友");
          this.chat.activeRoomId = "";
          this.chat.messages = [];
          await this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "删除失败");
        }
      } catch (_) {}
    },

    _scrollChatBottom() {
      const el = this.$refs.chatStreamEl;
      if (el) el.scrollTop = el.scrollHeight;
    },

    async sendChatText() {
      const txt = (this.chat.draft || "").trim();
      if (!txt || !this.chat.activeRoomId || this.chat.sending) return;
      this.chat.sending = true;
      try {
        const payload = this.chat.replyTo ? { reply_to: this.chat.replyTo } : {};
        const resp = await fetch(`/api/chat/rooms/${this.chat.activeRoomId}/messages`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ msg_type: "text", content: txt, payload }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok && r.message) {
          this.chat.draft = "";
          this.chat.replyTo = null;
          this.chat.mentionOpen = false;
          if (!this.chat.messages.some((x) => x.id === r.message.id)) {
            this.chat.messages.push(r.message);
          }
          this.$nextTick(() => this._scrollChatBottom());
          this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "发送失败");
        }
      } finally {
        this.chat.sending = false;
      }
    },

    async submitAddFriend() {
      const rid = (this.chat.friendRid || "").trim();
      if (!rid) { ElementPlus.ElMessage.warning("请输入对方的科研 ID"); return; }
      this.chat.submitting = true;
      try {
        const resp = await fetch("/api/chat/friends/add", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ research_id: rid }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          ElementPlus.ElMessage.error(r.detail || "添加好友失败");
          return;
        }
        this.chat.friendRid = "";
        this.chat.addModal = false;
        await this.loadChatRooms();
        if (r.room) this.selectChatRoom(r.room);
        ElementPlus.ElMessage.success(`已添加好友：${r.friend.nickname}（${r.friend.research_id}）`);
      } finally {
        this.chat.submitting = false;
      }
    },

    async submitCreateGroup() {
      const name = (this.chat.groupName || "").trim();
      if (!name) { ElementPlus.ElMessage.warning("请填写研究分组名称"); return; }
      const members = (this.chat.groupMembers || "")
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      this.chat.submitting = true;
      try {
        const resp = await fetch("/api/chat/groups", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, member_research_ids: members }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          ElementPlus.ElMessage.error(r.detail || "创建研究分组失败");
          return;
        }
        this.chat.groupName = "";
        this.chat.groupMembers = "";
        this.chat.addModal = false;
        await this.loadChatRooms();
        if (r.room) this.selectChatRoom(r.room);
        ElementPlus.ElMessage.success(`已创建研究分组「${r.room.name}」，邀请码：${r.room.invite_code}`);
      } finally {
        this.chat.submitting = false;
      }
    },

    async submitJoinGroup() {
      const code = (this.chat.joinCode || "").trim();
      if (!code) { ElementPlus.ElMessage.warning("请输入 6 位群邀请码"); return; }
      this.chat.submitting = true;
      try {
        const resp = await fetch("/api/chat/groups/join", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ invite_code: code }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          ElementPlus.ElMessage.error(r.detail || "加入分组失败");
          return;
        }
        this.chat.joinCode = "";
        this.chat.addModal = false;
        await this.loadChatRooms();
        if (r.room) this.selectChatRoom(r.room);
        ElementPlus.ElMessage.success(`已加入研究分组「${r.room.name}」`);
      } finally {
        this.chat.submitting = false;
      }
    },

    async promptInviteMember() {
      if (!this.activeChatRoom) return;
      this.chat.inviteOpen = true;
      this.chat.inviteLoading = true;
      this.chat.inviteRid = "";
      this.chat.inviteFriends = [];
      try {
        const [fRes, mRes] = await Promise.all([
          fetch("/api/chat/friends").then((x) => x.json()).catch(() => ({})),
          fetch(`/api/chat/groups/${this.activeChatRoom.id}/members`).then((x) => x.json()).catch(() => ({})),
        ]);
        const inIds = new Set(((mRes && mRes.members) || []).map((m) => m.user_id));
        const rawFriends = (fRes && fRes.friends) || [];
        this.chat.inviteFriends = rawFriends.map((f) => ({
          ...f,
          in_group: inIds.has(f.id),
        }));
      } finally {
        this.chat.inviteLoading = false;
      }
    },

    async inviteFriendToGroup(ridRaw, btnKey = "") {
      if (!this.activeChatRoom) return;
      const rid = (ridRaw || "").trim();
      if (!rid) {
        ElementPlus.ElMessage.warning("请选择好友或输入好友科研 ID");
        return;
      }
      this.chat.invitingId = btnKey || rid;
      try {
        const resp = await fetch(`/api/chat/groups/${this.activeChatRoom.id}/invite`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ research_id: rid }),
        });
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          ElementPlus.ElMessage.error(r.detail || "邀请好友失败");
          return;
        }
        const hit = (this.chat.inviteFriends || []).find(
          (f) => f.research_id === rid || f.id === btnKey
        );
        if (hit) hit.in_group = true;
        if (btnKey === "manual") this.chat.inviteRid = "";
        await this.loadChatRooms();
        ElementPlus.ElMessage.success("已邀请好友加入研究分组");
      } finally {
        this.chat.invitingId = "";
      }
    },

    async refreshActiveMessagesSilent() {
      if (!this.chat.activeRoomId) return;
      try {
        const r = await fetch(`/api/chat/rooms/${this.chat.activeRoomId}/messages`).then((x) => x.json());
        if (r && r.ok) this.chat.messages = r.messages || [];
      } catch (_) {}
    },

    startReplyMessage(cm) {
      if (!cm) return;
      const p = cm.payload || {};
      const preview = cm.msg_type === "text"
        ? (cm.content || "").slice(0, 60)
        : (p.question || p.title || p.name || p.quote || `[${cm.msg_type}]`).slice(0, 60);
      this.chat.replyTo = {
        id: cm.id,
        sender_name: (cm.sender && (cm.sender.nickname || cm.sender.username)) || "研究员",
        msg_type: cm.msg_type,
        preview,
      };
      this.$nextTick(() => {
        const inp = this.$refs.chatInput;
        if (inp && typeof inp.focus === "function") inp.focus();
        const stream = this.$refs.chatStreamEl;
        if (stream && stream.scrollHeight - stream.scrollTop - stream.clientHeight < 120) {
          stream.scrollTop = stream.scrollHeight;
        }
      });
    },

    scrollToChatMessage(msgId) {
      if (!msgId) return;
      const el = document.getElementById("chat-msg-" + msgId);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.remove("highlight-flash");
        void el.offsetWidth;
        el.classList.add("highlight-flash");
      }
    },

    onChatDraftInput(val) {
      const s = String(val || "");
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "group") {
        this.chat.mentionOpen = false;
        return;
      }
      const m = s.match(/[@＠]([^\s@＠]{0,20})$/);
      if (m) {
        this.chat.mentionOpen = true;
        this.chat.mentionQuery = m[1] || "";
        if (!this.filteredMentionMembers.length) {
          const rid = this.activeChatRoom.id;
          fetch(`/api/chat/groups/${rid}/members`).then((x) => x.json()).then((mr) => {
            if (mr && mr.ok && Array.isArray(mr.members) && this.chat.activeRoomId === rid) {
              this.chat.members = mr.members;
              const cur = this.chat.rooms.find((r) => r.id === rid);
              if (cur) cur.members = mr.members;
            }
          }).catch(() => {});
        }
      } else {
        this.chat.mentionOpen = false;
        this.chat.mentionQuery = "";
      }
    },

    pickMentionMember(m) {
      const name = (m && (m.nickname || m.display_name || m.username)) || "";
      if (!name) return;
      this.chat.draft = String(this.chat.draft || "").replace(/[@＠]([^\s@＠]{0,20})$/, `@${name} `);
      this.chat.mentionOpen = false;
      this.chat.mentionQuery = "";
      this.$nextTick(() => {
        const inp = this.$refs.chatInput;
        if (inp && typeof inp.focus === "function") inp.focus();
      });
    },

    async onChatFileChange(ev) {
      const f = ev && ev.target && ev.target.files && ev.target.files[0];
      if (ev && ev.target) ev.target.value = "";
      if (f) await this._uploadAndSendChatFile(f);
    },

    async onChatPaste(ev) {
      const items = (ev && ev.clipboardData && ev.clipboardData.items) || [];
      for (const it of items) {
        if (it.kind === "file") {
          const f = it.getAsFile();
          if (f) {
            ev.preventDefault();
            await this._uploadAndSendChatFile(f);
            return;
          }
        }
      }
    },

    async _uploadAndSendChatFile(file) {
      if (!this.chat.activeRoomId || this.chat.uploading) return;
      this.chat.uploading = true;
      try {
        const fd = new FormData();
        fd.append("file", file, file.name || "screenshot.png");
        const up = await fetch("/api/chat/upload", { method: "POST", body: fd });
        const ur = await up.json().catch(() => ({}));
        if (!up.ok || !ur.ok) {
          ElementPlus.ElMessage.error(ur.detail || "上传失败");
          return;
        }
        const mtype = ur.is_image ? "image" : "file";
        const payload = {
          url: ur.url,
          name: ur.name,
          size: ur.size,
          mime: ur.mime,
          ...(this.chat.replyTo ? { reply_to: this.chat.replyTo } : {}),
        };
        const resp = await fetch(`/api/chat/rooms/${this.chat.activeRoomId}/messages`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ msg_type: mtype, content: "", payload }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok && r.message) {
          this.chat.replyTo = null;
          if (!this.chat.messages.some((x) => x.id === r.message.id)) {
            this.chat.messages.push(r.message);
          }
          this.$nextTick(() => this._scrollChatBottom());
          this.loadChatRooms();
        }
      } catch (e) {
        ElementPlus.ElMessage.error("发送附件失败：" + e);
      } finally {
        this.chat.uploading = false;
      }
    },

    formatFileSize(n) {
      const v = Number(n) || 0;
      if (v < 1024) return `${v} B`;
      if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
      return `${(v / (1024 * 1024)).toFixed(1)} MB`;
    },

    async togglePinRoom(rm) {
      if (!rm) return;
      try {
        const r = await fetch(`/api/chat/rooms/${rm.id}/pin`, { method: "POST" }).then((x) => x.json());
        if (r && r.ok) {
          ElementPlus.ElMessage.success(r.pinned ? "已置顶该会话" : "已取消置顶");
          await this.loadChatRooms();
        }
      } catch (_) {}
    },

    async editGroupAnnouncement() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "group") return;
      try {
        const res = await ElementPlus.ElMessageBox.prompt("输入群公告（留空可清空公告）", "编辑群公告", {
          inputValue: this.activeChatRoom.announcement || "",
          inputType: "textarea",
          confirmButtonText: "发布",
          cancelButtonText: "取消",
        });
        const resp = await fetch(`/api/chat/groups/${this.activeChatRoom.id}/announcement`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ announcement: (res.value || "").trim() }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success("群公告已更新");
          await this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "更新失败");
        }
      } catch (_) {}
    },

    async lookupFriendUser() {
      const q = (this.chat.friendRid || "").trim();
      if (!q) {
        ElementPlus.ElMessage.warning("请输入对方的科研 ID 或用户名");
        return;
      }
      this.chat.lookupLoading = true;
      this.chat.lookupError = "";
      this.chat.lookupUser = null;
      try {
        const resp = await fetch(`/api/chat/users/lookup?q=${encodeURIComponent(q)}`);
        const r = await resp.json().catch(() => ({}));
        if (!resp.ok || !r.ok) {
          this.chat.lookupError = r.detail || "未找到该科研 ID 或用户名";
          return;
        }
        this.chat.lookupUser = r.user;
      } catch (_) {
        this.chat.lookupError = "查找失败，请检查网络连接";
      } finally {
        this.chat.lookupLoading = false;
      }
    },

    async openDmWithUser(u) {
      if (!u) return;
      this.chat.addModal = false;
      await this.loadChatRooms();
      const dm = (this.chat.rooms || []).find((rm) => rm.kind === "dm" && rm.peer && rm.peer.id === u.id);
      if (dm) {
        this.selectChatRoom(dm);
      } else {
        await this.submitFriendRequest(u.research_id);
      }
    },

    async openUserProfile(ident, reqObj = null) {
      if (!ident) return;
      this.chat.profileReq = reqObj || null;
      this.chat.profileUser = null;
      this.chat.profileOpen = true;
      this.chat.profileLoading = true;
      try {
        const resp = await fetch(`/api/chat/users/lookup?q=${encodeURIComponent(ident)}`);
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          this.chat.profileUser = r.user;
        } else {
          ElementPlus.ElMessage.error(r.detail || "获取用户主页失败");
          this.chat.profileOpen = false;
        }
      } catch (_) {
        ElementPlus.ElMessage.error("获取用户主页失败");
        this.chat.profileOpen = false;
      } finally {
        this.chat.profileLoading = false;
      }
    },

    async submitFriendRequest(targetRid) {
      const rid = (typeof targetRid === "string" && targetRid.trim()) ? targetRid.trim() : (this.chat.friendRid || "").trim();
      if (!rid || this.chat.submitting) return;
      this.chat.submitting = true;
      try {
        const resp = await fetch("/api/chat/friends/request", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ research_id: rid }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          this.chat.addModal = false;
          this.chat.friendRid = "";
          this.chat.lookupUser = null;
          this.chat.lookupError = "";
          if (r.status === "accepted") {
            ElementPlus.ElMessage.success("已是好友，已打开私信会话");
            await this.loadChatRooms();
            if (r.room) this.selectChatRoom(r.room);
          } else {
            ElementPlus.ElMessage.success("好友验证申请已发送，等待对方同意");
          }
        } else {
          ElementPlus.ElMessage.error(r.detail || "发送申请失败");
        }
      } finally {
        this.chat.submitting = false;
      }
    },

    async openFriendRequests() {
      this.chat.requestsOpen = true;
      try {
        const r = await fetch("/api/chat/friends/requests").then((x) => x.json());
        if (r && r.ok) this.chat.requests = r.requests || [];
      } catch (_) {}
    },

    async respondFriendRequest(rq, accept) {
      if (!rq) return;
      try {
        const resp = await fetch(`/api/chat/friends/requests/${rq.id}/respond`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ accept }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success(accept ? "已同意好友申请" : "已拒绝申请");
          this.chat.requests = (this.chat.requests || []).filter((x) => x.id !== rq.id);
          await this.loadChatRooms();
          if (accept && r.room) {
            this.chat.requestsOpen = false;
            this.selectChatRoom(r.room);
          }
        }
      } catch (_) {}
    },

    async editFriendRemark() {
      if (!this.activeChatRoom || this.activeChatRoom.kind !== "dm" || !this.activeChatRoom.peer) return;
      const peer = this.activeChatRoom.peer;
      try {
        const res = await ElementPlus.ElMessageBox.prompt("设置好友备注名（留空恢复原昵称）", "好友备注", {
          inputValue: peer.remark || "",
          confirmButtonText: "保存",
          cancelButtonText: "取消",
        });
        const resp = await fetch(`/api/chat/friends/${peer.id}/remark`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ remark: (res.value || "").trim() }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          ElementPlus.ElMessage.success("备注名已保存");
          await this.loadChatRooms();
        }
      } catch (_) {}
    },

    async editChatMessage(cm) {
      if (!cm || cm.msg_type !== "text") return;
      try {
        const res = await ElementPlus.ElMessageBox.prompt("编辑已发送的消息", "编辑消息", {
          inputValue: cm.content || "",
          inputType: "textarea",
          confirmButtonText: "保存",
          cancelButtonText: "取消",
        });
        const txt = (res.value || "").trim();
        if (!txt) return;
        const resp = await fetch(`/api/chat/messages/${cm.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: txt }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok && r.message) {
          const idx = (this.chat.messages || []).findIndex((x) => x.id === cm.id);
          if (idx >= 0) this.chat.messages.splice(idx, 1, r.message);
          ElementPlus.ElMessage.success("消息已更新");
        } else {
          ElementPlus.ElMessage.error(r.detail || "编辑失败");
        }
      } catch (_) {}
    },

    async reForwardChatMessage(cm) {
      if (!cm) return;
      await this.loadChatRooms();
      const p = cm.payload || {};
      const badgeMap = {
        qa_card: "AI 科研问答",
        outline_card: "论文框架",
        topology_card: "系统架构图",
        chart_card: "数据图表",
        translate_card: "学术译英",
        annotation_card: "句级批注",
        image: "图片截图",
        file: "文件附件",
      };
      this.forward.note = "";
      this.forward.msgType = cm.msg_type;
      this.forward.badge = badgeMap[cm.msg_type] || "科研消息";
      this.forward.title = p.question || p.title || p.name || p.quote || "科研分享";
      this.forward.subtitle = "二次转发到其他好友或研究分组";
      const cleanPayload = { ...p };
      delete cleanPayload.reply_to;
      this.forward.payload = cleanPayload;
      this.forward.open = true;
    },

    continueAskFromCard(cm) {
      if (!cm || !cm.payload) return;
      const p = cm.payload;
      this.chat.open = false;
      this.workspaceMode = "read";
      if (p.docs && p.docs.length && p.docs[0].id) {
        this.openDocByIdFromChat(p.docs[0].id);
      }
      const q = (p.question || "").trim();
      const ans = (p.answer || "").slice(0, 180).trim();
      this.input = q
        ? `基于之前的结论继续追问（原问题：${q}；原要点：${ans}…）：`
        : `基于转发的科研问答继续追问：`;
      ElementPlus.ElMessage.success("已带入问答上下文，补充你的追问后即可发送");
    },

    async openForward(kind, ctx) {
      if (this.localOfflineUi) {
        this.alertLocalUnavailable("转发到好友/群聊");
        return;
      }
      await this.loadChatRooms();
      this.forward.note = "";
      const activeVerLabel = (tool) => {
        const box = this.wVer[tool];
        const v = box && (box.list || []).find((x) => x.id === box.activeId);
        return v ? `v${v.version_num}` : "";
      };

      if (kind === "qa" && ctx && ctx.m) {
        const m = ctx.m;
        const idx = ctx.i;
        let qText = "";
        for (let k = idx - 1; k >= 0; k--) {
          if (this.messages[k] && this.messages[k].role === "user") {
            qText = this.messages[k].text || this.messages[k].rawText || "";
            break;
          }
        }
        // 收集本次检索涉及的全部文献（单篇当前文献或全库多篇检索结果）
        const docIds = [];
        const pushId = (id) => { if (id && !docIds.includes(id)) docIds.push(id); };
        (m.evidence || []).forEach((ev) => pushId(ev.doc_id));
        if (!docIds.length) {
          this.docIdsFor().forEach(pushId);
        }
        if (!docIds.length && this.activeDoc) pushId(this.activeDoc.id);
        const docsPreview = docIds.map((id) => {
          const d = (this.docs || []).find((x) => x.id === id);
          return { id, title: d ? (d.title || d.filename) : id, filename: d ? d.filename : "" };
        });
        const ans = (m.rawText || m._raw || "").trim();
        const verdict = m.checks && m.checks.bad_numbers && !m.checks.bad_numbers.length
          ? "100% 数值核验通过" : "";
        const evidences = (m.evidence || []).slice(0, 8).map((ev) => {
          const d = (this.docs || []).find((x) => x.id === ev.doc_id);
          return {
            doc_id: ev.doc_id || "",
            doc_title: ev.doc_title || (d ? (d.title || d.filename) : (ev.doc_id || "文献")),
            page: ev.page || ev.page_num || "?",
            snippet: (ev.snippet || ev.text || ev.content || "").slice(0, 260),
          };
        }).filter((ev) => ev.snippet);
        this.forward.msgType = "qa_card";
        this.forward.badge = "AI 科研问答";
        this.forward.title = qText || "AI 科研问答结论";
        this.forward.subtitle = `附 ${docsPreview.length} 篇检索文献（对方可直接下载 PDF）`;
        this.forward.payload = { question: qText, answer: ans, verdict, docs: docsPreview, doc_ids: docIds, evidences };
      } else if (kind === "outline" && this.wr.result) {
        const r = this.wr.result;
        const secNames = (r.sections || []).map((s) => s.name).join(" · ");
        this.forward.msgType = "outline_card";
        this.forward.badge = "论文框架";
        this.forward.title = r.title || "论文框架草稿";
        this.forward.subtitle = `${activeVerLabel("outline")} · ${secNames}`;
        this.forward.payload = {
          title: r.title, version_label: activeVerLabel("outline"),
          summary: secNames + "\n" + ((r.sections && r.sections[0] && r.sections[0].text) || "").slice(0, 260),
          copy_text: (r.exports && r.exports.markdown) || "",
          result: r, idea: this.wr.idea, lang: this.wr.lang,
        };
      } else if (kind === "topology" && this.wv.topology) {
        const t = this.wv.topology;
        const ck = t.checks || {};
        this.forward.msgType = "topology_card";
        this.forward.badge = "系统架构图";
        this.forward.title = t.title || "系统架构拓扑图";
        this.forward.subtitle = `${activeVerLabel("topology")} · ${ck.node_count || 0} 节点 / ${ck.edge_count || 0} 连线`;
        this.forward.payload = {
          title: t.title, version_label: activeVerLabel("topology"),
          summary: `${ck.group_count || 0} 层架构 · ${ck.node_count || 0} 节点 · 含 Mermaid / TikZ / DOT / Matplotlib 四套同源源码`,
          copy_text: (t.codes && t.codes.mermaid) || "",
          result: t, idea: this.wv.idea, lang: this.wv.tLang,
        };
      } else if (kind === "chart" && this.wv.chart) {
        const c = this.wv.chart;
        this.forward.msgType = "chart_card";
        this.forward.badge = "数据图表";
        this.forward.title = c.title || this.wv.cTitle || "实验数据图表";
        this.forward.subtitle = `${activeVerLabel("chart")} · ${c.kind} · ${c.rows || 0} 行数据`;
        this.forward.payload = {
          title: c.title || this.wv.cTitle, version_label: activeVerLabel("chart"),
          summary: (c.caption && c.caption.zh) || `${c.rows || 0} 行 × ${(c.columns || []).length} 列实验图表`,
          copy_text: c.code || "",
          result: c, csv: this.wv.csv, cKind: this.wv.cKind, cFmt: this.wv.cFmt, cTitle: this.wv.cTitle,
        };
      } else if (kind === "translate" && this.wt.out) {
        this.forward.msgType = "translate_card";
        this.forward.badge = "学术译英";
        this.forward.title = "中译英学术润色稿";
        this.forward.subtitle = `${(this.wt.out || "").length} 字符`;
        this.forward.payload = {
          title: "中译英学术润色稿",
          summary: (this.wt.out || "").slice(0, 320),
          copy_text: this.wt.out || "",
          src: this.wt.src || "", out: this.wt.out || "",
        };
      } else if (kind === "annotation" && ctx) {
        this.forward.msgType = "annotation_card";
        this.forward.badge = "句级批注";
        this.forward.title = `第 ${ctx.page || 1} 页阅读批注 · ${this.annTagLabel(ctx.tag)}`;
        this.forward.subtitle = (ctx.note || "").slice(0, 60);
        this.forward.payload = {
          ann_id: ctx.id || "",
          doc_id: ctx.doc_id || (this.activeDoc && this.activeDoc.id) || "",
          doc_title: this.activeDoc ? (this.activeDoc.title || this.activeDoc.filename || "") : "",
          page: ctx.page || 1,
          quote: ctx.quote || "",
          note: ctx.note || "",
          color: ctx.color || "yellow",
          tag: ctx.tag || "note",
          rects: Array.isArray(ctx.rects) ? ctx.rects.slice(0, 8) : [],
        };
      } else {
        ElementPlus.ElMessage.warning("暂无可转发内容");
        return;
      }
      this.forward.open = true;
    },

    async confirmForward(room) {
      if (!room || this.forward.sending) return;
      this.forward.sending = true;
      try {
        const resp = await fetch(`/api/chat/rooms/${room.id}/messages`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            msg_type: this.forward.msgType,
            content: (this.forward.note || "").trim(),
            payload: this.forward.payload || {},
          }),
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          this.forward.open = false;
          ElementPlus.ElMessage.success(`已转发到「${room.name}」`);
          this.loadChatRooms();
        } else {
          ElementPlus.ElMessage.error(r.detail || "转发失败");
        }
      } finally {
        this.forward.sending = false;
      }
    },

    async downloadAndImportDoc(d) {
      if (!d || !d.id) return;
      const url = d.download_url || `/api/documents/${encodeURIComponent(d.id)}/download`;
      const name = (d.title || d.filename || "paper").replace(/[\\/:*?"<>|]+/g, "_");
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = name.endsWith(".pdf") ? name : `${name}.pdf`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      } catch (_) {}
      try {
        const resp = await fetch(`/api/documents/${encodeURIComponent(d.id)}/save-to-library`, {
          method: "POST",
        });
        const r = await resp.json().catch(() => ({}));
        if (resp.ok && r.ok) {
          await this.loadDocs();
          await this.loadInfo();
          if (r.added) {
            ElementPlus.ElMessage.success(`已下载「${(d.title || d.filename || "").slice(0, 28)}」并自动加入左侧文献库`);
          } else {
            ElementPlus.ElMessage.success(`已开始下载「${(d.title || d.filename || "").slice(0, 28)}」（已在左侧文献库中）`);
          }
        }
      } catch (_) {
        ElementPlus.ElMessage.info("已开始下载 PDF");
      }
    },

    async openDocByIdFromChat(docId, page, opts) {
      const d = (this.docs || []).find((x) => x.id === docId);
      if (!d) {
        ElementPlus.ElMessage.warning("该文献尚未在左侧列表中，可直接点「下载 PDF」保存到本地");
        return;
      }
      this.chat.open = false;
      this.centerView = "reader";
      await this.openDoc(d);
      const pg = Number(page || 0);
      if (opts && (opts.quote || opts.ann_id)) {
        this.ann.showOnPdf = true;
        if (opts.ann_id) this.ann.focusId = opts.ann_id;
        await this.jump({
          page: pg > 0 ? pg : 1,
          bbox: [0, 0, 0, 0],
          doc_id: docId,
          text: opts.quote || "",
          focus: opts.quote ? [opts.quote] : null,
        });
        if (opts.ann_id) {
          this.$nextTick(() => {
            const hit = document.querySelector(`.pdf-ann-rect[data-ann-id="${opts.ann_id}"], .pdf-ann-pin[data-ann-id="${opts.ann_id}"]`);
            if (hit && hit.scrollIntoView) hit.scrollIntoView({ behavior: "smooth", block: "center" });
          });
        }
      } else if (pg > 0) {
        this.$nextTick(() => this.goPage(pg));
      }
    },

    async importCardToWrite(cm) {
      const p = (cm && cm.payload) || {};
      this.chat.open = false;
      this.switchMainView("write");
      if (cm.msg_type === "outline_card" && p.result) {
        this.wr.tab = "outline";
        this.wr.result = p.result;
        if (p.idea) this.wr.idea = p.idea;
        ElementPlus.ElMessage.success("已导入论文框架到写作台");
      } else if (cm.msg_type === "topology_card" && p.result) {
        this.wr.tab = "topology";
        this.wv.topology = p.result;
        if (p.idea) this.wv.idea = p.idea;
        await this.$nextTick();
        this.renderTopoActive();
        ElementPlus.ElMessage.success("已导入系统架构图到写作台");
      } else if (cm.msg_type === "chart_card" && p.result) {
        this.wr.tab = "chart";
        this.wv.chart = p.result;
        if (p.csv) this.wv.csv = p.csv;
        if (p.cKind) this.wv.cKind = p.cKind;
        if (p.cFmt) this.wv.cFmt = p.cFmt;
        if (p.cTitle) this.wv.cTitle = p.cTitle;
        await this.$nextTick();
        this.renderChartChart();
        ElementPlus.ElMessage.success("已导入数据图表到写作台");
      } else if (cm.msg_type === "translate_card") {
        this.wr.tab = "translate";
        if (p.src) this.wt.src = p.src;
        if (p.out) this.wt.out = p.out;
        ElementPlus.ElMessage.success("已导入译文到写作台");
      }
    },

    async removeDoc(d) {
      // P0：原实现点一下就永久删库。现在必须二次确认，且后端只移入回收站。
      try {
        await ElementPlus.ElMessageBox.confirm(
          `确定删除「${d.title || d.filename}」吗？\n会移入回收站，源文件保留，可随时恢复。`,
          "删除文献", { type: "warning", confirmButtonText: "移入回收站", cancelButtonText: "取消" }
        );
      } catch (e) {
        return;
      }
      const r = await fetch(`/api/documents/${d.id}?actor=ui&reason=ui_delete`, { method: "DELETE" })
        .then((x) => x.json());
      if (!r.ok) { ElementPlus.ElMessage.error("删除失败"); return; }
      ElementPlus.ElMessage.success("已移入回收站（左栏「回收站」可恢复）");
      if (this.activeDoc && this.activeDoc.id === d.id) { this.activeDoc = null; this.highlights = []; }
      this.loadDocs();
      this.loadInfo();
    },
  },
});

app.use(ElementPlus, { locale: ElementPlusLocaleZhCn });
// 暴露实例供 QA 回归台驱动真实方法（生产无副作用，也便于评审现场调试）
window.__sciagent = app.mount("#app");

// 首屏骨架收尾：mount 之后真实界面已在 DOM 里，但浏览器可能还没绘制这一帧。
// 连等两次 rAF 再淡出骨架，避免"骨架没了、界面还没画出来"的空白闪烁。
requestAnimationFrame(() => requestAnimationFrame(() => {
  const boot = document.getElementById("boot");
  if (boot) {
    boot.style.opacity = "0";
    setTimeout(() => boot.remove(), 200);
  }
  setTimeout(() => {
    if (window.LiquidGlassRefraction) window.LiquidGlassRefraction.refresh();
  }, 120);
}));
