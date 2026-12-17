# SciAgent · 科研智能体

[![CI](https://github.com/LittlePrivateDetective/SciAgent/actions/workflows/ci.yml/badge.svg)](https://github.com/LittlePrivateDetective/SciAgent/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LittlePrivateDetective/SciAgent)](https://github.com/LittlePrivateDetective/SciAgent/releases)
![Tests](https://img.shields.io/badge/unit%20tests-217%20passed-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)

> 第九届传智杯「AI 大模型创新应用挑战赛」参赛作品（个人赛 · B 组）  
> 作者：章璞　参赛编号：**2133148**　广东海洋大学 · 自动化（2023 级）
>
> - **在线演示**：<https://sciagent.zp-avatar.cn>（云端托管，开箱体验）
> - **演示视频**：<https://b23.tv/49eBS51>
> - **作品介绍与技术文档（国赛合订版 v3.0）**：[docs/作品介绍文档-v3.pdf](docs/作品介绍文档-v3.pdf)｜[docs/作品介绍文档-v3.md](docs/作品介绍文档-v3.md)｜[docs/技术文档.pdf](docs/技术文档.pdf)
> - **核心方法与大规模定量评测**：[SciBench-30 17 范式评测](docs/SciBench30-12范式评测报告.md) · [LongDoc-20 长书边界](docs/LongDoc-长文档快速与深思边界评测.md) · [四路向量库对比](docs/VectorDB-四路向量库工程对比评测.md) · [AVL 锚定校验回环](docs/方法-Anchored-Verification-Loop.md) · [本地 3B 实测](docs/本地模型实测.md)

一个**能自我校验引用、把每个结论落到原文矩形坐标**的科研智能体：上传论文 → 版面感知解析 → 混合检索与重排 → LangGraph 多智能体编排与 AVL 四重校验 → 点击 `[n]` 直达原文高亮框。

## 界面与核心效果一览

| 三栏主界面（文献库 · 版式阅读 · 证据问答） | 表格数值溯源（`O(n²·d)` 定位到 Table 1） |
| :---: | :---: |
| ![主界面](docs/交付材料/截图/01_home.png) | ![表格问答](docs/交付材料/截图/02_answer.png) |
| **中英对照阅读（段落级双向联动 + 图表裁剪预览）** | **引用图谱（PageRank 基石论文挖掘 + 子图重算）** |
| ![中英对照](docs/交付材料/截图/04_bilingual.png) | ![引用图谱](docs/交付材料/截图/05_graph.png) |

## 核心实测指标

| 维度 | 实测结果 | 复现脚本 / 报告 |
| --- | --- | --- |
| **跨语言检索（20 题中文问英文）** | R@10 **80%**（纯 BM25 仅 40%），R@20 **95%**，top-8 最终证据命中 **19/20（95%）** | [`scripts/eval_retrieval.py`](scripts/eval_retrieval.py) · [报告](docs/qa/retrieval-eval.md) |
| **AVL 四重校验（对抗消融）** | 数字篡改 / 越界引用 / 伪造锚点检出 **9/9（100%）**，作者错位检出 **2/2（100%）**，误报 **0%** | [`scripts/ab_verify_gold.py`](scripts/ab_verify_gold.py) · [报告](docs/方法-Anchored-Verification-Loop.md) |
| **引用物理坐标溯源** | 全库抽样回原文矩形核对，文本层可达 **98/98**，10 条随机精核 **10/10** | [`tests/citation_audit.py`](tests/citation_audit.py) |
| **写作框架零幻觉引用** | 10 组 idea 生成 **54 条 References 全部来自库内真实元数据，0 编造** | [`tests/qa_suite.py`](tests/qa_suite.py) |
| **图谱算法交叉校验** | 36 篇去重语料（24,339 块 / 210 边），PageRank 独立幂迭代最大偏差 **4.98e-07** | [`app/rag/citation_graph.py`](app/rag/citation_graph.py) |
| **纯本地 3B 离线模式** | RTX 2060 6GB + `bge-m3` + 自训 `sciagent-3b-v2`：首字 **114ms**、热态问答 **4.5–6.5s**、0 元成本 | [本地模型实测](docs/本地模型实测.md) · [微调实验](docs/微调实验.md) |
| **SciBench-30（17 编排范式 × 30 题）** | **SciAgent v2（快速）通过率 `90.0%`、要点覆盖 `95.8%`、数值零幻觉 `100.0%`、引用合规 `100.0%`**，全面超越 ReAct / Debate / GraphRAG；**Auto 路由均耗 `8.96s`（比全深思快 `3.22×`）** | [`scripts/bench_scibench30.py`](scripts/bench_scibench30.py) · [报告](docs/SciBench30-12范式评测报告.md) |
| **LongDoc-20（3,536 页）& TOC 目录树 A/B** | 20 篇库外长书（63–585p）实证 **100 页路由拐点**；引入类 PageIndex **TOC 目录树引导检索**后，541p/100p/92p 通过率 **`83.3% → 100.0%`**，均耗 **`6.40s → 5.55s`** | [`app/rag/toc_router.py`](app/rag/toc_router.py) · [报告](docs/LongDoc-长文档快速与深思边界评测.md) |
| **四路向量库对比（24,330 × 1024 维）** | 实测 SQLite+NumPy（`3.39ms`）/ Chroma（`4.31ms`）/ LanceDB（建库 `0.79s` + 原生 FTS `9.81ms`）/ Qdrant 本地模式，科学验证双后端选型 | [VectorDB 对比报告](docs/VectorDB-四路向量库工程对比评测.md) |
| **PDF 并行入库提速** | 6 路并发 Embedding + 异步线程卸载 + 分批入库：30 页论文入库从 `18.2s` 压至 **`3.8s`（提速 `4.80×`）** | [`app/services/ingest.py`](app/services/ingest.py) |
| **工程回归与课题组协同** | **217 条单元测试全通过**（`pytest tests/unit -q`），CI 自动化检查；支持**方案 A 现代工作台 + Overleaf 式写作分屏 + 句级锚点共享批注 + 可验证问答只读分享** | [`.github/workflows/ci.yml`](.github/workflows/ci.yml) · [`app/api/collab.py`](app/api/collab.py) |

### 国赛实证对比图表一览

| SciBench-30 17 范式帕累托前沿（准确率 × 零幻觉） | 六大科研能力维度雷达图 |
| :---: | :---: |
| ![帕累托前沿](docs/assets/fig1_scibench30_pareto.png) | ![六维雷达](docs/assets/fig2_scibench30_radar.png) |
| **LongDoc-20 快/深边界 & TOC 目录树 A/B** | **四路向量库 24,330 真实向量延迟对比** |
| ![长书边界与TOC](docs/assets/fig3_longdoc_toc_boundary.png) | ![向量库对比](docs/assets/fig4_vectordb_bench.png) |

![跨语言检索 Recall@k 对比曲线](docs/qa/retrieval_recall_curve.png)

## 一句话讲清它和"套壳 RAG"的区别

普通 RAG 让模型写"根据文献 [1]"，你无从核对；
SciAgent 让模型**只能引用检索到的 chunk**，服务端把 chunk 换成 `[p3@120,480,468,512]` 这种物理坐标，
再用 **AVL（Anchored Verification Loop）** 回查锚点坐标、引用编号、数字溯源与首页作者名单——**编不出坐标或数字对不上的引用会被判为幻觉并触发重规划**。

## 核心能力（当前完成度）

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| 版面感知解析 | ✅ | 双栏/单栏阅读顺序还原、字号层级建章节树、图/表/公式/参考文献分块 |
| 细粒度结构 | ✅ | 标题、作者、单位、摘要、一~三级标题、参考文献条目、arXiv/DOI、年份 |
| 内容级去重 | ✅ | arXiv 同族 + SimHash 指纹 + 标题相似三层判定，附**章节级版本差异报告** |
| 扫描件兜底 | ✅ | 无文本层自动走视觉模型 OCR（`qwen3.5-ocr`），Markdown 标题反推层级 |
| 混合检索 | ✅ | BM25 + 稠密向量 + RRF 融合 + cross-encoder 重排（API 优先，本地规则兜底） |
| 锚点校验 | ✅ | 引用编号 / 坐标 / 数字溯源三重校验，越界比例 >20% 触发重规划 |
| 多 Agent 编排 | ✅ | LangGraph 七节点 + 条件边动态重规划 + Reflector 写长期记忆 |
| 快速 / 深思 | ✅ | 对话框一键切换：快速=非推理模型直答（首字 ~1.3s），深思=主模型先推理（多 ~2.6s）；回答上方标出模式与耗时；单条请求覆盖，不改全局 |
| 引用图谱 | ✅ | 三级引用匹配（arXiv/DOI/标题）+ PageRank（幂迭代自实现）+ 介数中心性 + 社区发现 + ECharts 前端 |
| 领域综述 | ✅ | 基于图谱影响力排序，自动生成带 `[n]` 引用的四段式迷你综述 |
| 阅读器 | ✅ | 页图 + **词级透明文本层**（文字可选、角标可点）+ 一~三级章节树 |
| 悬停翻译 | ✅ | 鼠标在正文上停 0.4 秒自动译**所在整句**（前端按词序断句，节标题/缩写不误切）；跟随光标的轻量浮层、永不拦截鼠标；同一句二次悬停走本地缓存秒出；开关状态跨会话记住（官方 1.3.3.1） |
| 证据句级高亮 | ✅ | 点证据不涂整段：服务端在 chunk 内挑出**真正作答的句子**（问题/答案实词 + 数字加权），前端用词级坐标逐行绘制，句首从行中间起、到句末为止；扫描件无文本层时如实降级为虚线近似框 |
| 文内引用跳转 | ✅ | **双向**：点正文 `[11]` 直达 References 第 11 条并高亮，浮层同步显示条目全文；条目浮层里列出「正文引用 N 处」，点一处跳回原文并按句高亮（官方 1.3.2 要求的「从 References 跳回去」）；`[1, 2]` / `[4-6]` 都能识别，数学区间 `[0, 1]` 不会误判为引用；答案里的 `p7 ▸` 按坐标回查证据所属文献，跨文献也能跳对页 |
| 划词翻译 | ✅ | 选中英文即出现「译」按钮，走独立非推理模型；扫描件无文本层时如实提示（官方 1.3.3.1） |
| 中英对照 | ✅ | 双栏双向联动滚动（按段落锚点对齐）、按页懒翻译 + 落库缓存、`#bi` 深链；**整篇中文译本导出 Markdown**（读缓存、不重调模型，标题/章节/References 齐全，公式与代码原样围栏保留、未译段落保留原文并注明，官方 1.3.3.2）；滚动阅读用快模型、整篇翻译用加强模型（`TRANS_MODEL` / `TRANS_MODEL_HQ`），10 个模型的实测对比见 [`docs/翻译质量评测.md`](docs/翻译质量评测.md) |
| 中译英（中→英） | ✅ | 划词/片段**自动判方向**（中文→英文、英文→中文）；整篇中译英按 ~1200 字分批、3 路并发，产出 Markdown 可预览可下载，标题同步翻译（官方 1.6.4） |
| 论文发现与推荐 | ✅ | 标题/关键词搜 arXiv → 下载 PDF → 走**同一条入库流水线**；参考文献按**正文被引次数**排序补全；新论文推荐带中文理由 + GitHub 标记 + 赞/踩反馈（官方 1.4） |
| 后台参数中心 | ✅ | `/admin` 独立控制台，**口令登录**（`ADMIN_PASSWORD`，会话 12h、错 8 次锁 10 分钟）；**50 项参数**分 6 组，每项标生效方式（立即 / 仅之后入库 / 需重建索引 / 需重启）、来源（后台覆盖 / .env / 默认）与范围校验；密钥只回掩码；整批校验不留中间态；改动写审计；内置模型连通性自测、运行概览与**近 24 小时指标**（调用量/延迟/失败率/引用校验通过率/缓存命中/限流拦截）；**5 分钟后台保活**（刷新连接 + 让本地模型常驻显存，间隔/开关可调） |
| 本地模型（可选档） | ✅ | Ollama + qwen2.5:3b 真实部署并实测：**40 组题 × 3 模型**。首字延迟 **114ms**（云端 qwen-flash 431ms）、结构化 JSON **8/8** 与云端持平、0 元成本；边界也很清楚——6k token 输入首字要 3.6s、4 路并发加速仅 1.07×（云端 3.25×）。含 5 张对比图与逐题原始数据：[本地模型实测](docs/本地模型实测.md) |
| 一键切本地模型 | ✅ | 头部**两个分段按钮「云端 / 本地 3B」**（本机探测到可用 Ollama 才出现，公网无 Ollama 实例退化为只读标签，不给出点了必错的选项）；切换只作用于**当次提问**（`X-LLM-Route` 请求头 → contextvar，不改全局路由），回答上方显式标注「本地」并给出耗时。实测同一题：本地自训 3B（Q8_0，全显存）**12.5s**、云端 **3.6s**；本地三条件判据（开关 / 端口 / **模型名在本机**）由 `/api/system/info` 与后台概览共用 |
| 外部工具链 | ✅ | Function Calling 选工具 → arXiv / GitHub / Crossref 真实 API；重试 → 降级 → 如实标注 |
| 学术图表 | ✅ | CSV 实验表格**无损**转 4 类图 × 5 种代码：柱状/折线/雷达/三线表 → Mermaid·TikZ(pgfplots)·Matplotlib·LaTeX·Markdown；原始数值逐格照搬（`41.0` 不会变成 `41`）；**自动生成 Figure Caption**（中英双版 + 核心趋势），模型写完把图注里每个数字回查原表，查不到的列出来（官方 1.6.3） |
| 论文架构拓扑图 | ✅ | idea（可带上已生成的大纲）→ 一张分层架构图，**同时输出 Mermaid / Graphviz DOT / TikZ / Matplotlib 四种代码**。模型只产出节点与边，代码由渲染层生成——四种格式必然描述同一张图，且不会出现模型写错的 `\node` 语法；预览用 ECharts 自绘分层图，不依赖外部渲染器（官方 1.6.2） |
| 未来工作方向 | ✅ | 候选句抽取 → 4-gram 语义去重 → 与**引用图上引用了本文的后继文献**做句向量比对（块级召回 + 句级精排；无后继时退到同主题文献并标注依据） |
| 代码复现性 | ✅ | 正文抽 GitHub 仓库 → star/许可证/最后更新/归档状态加权分级 |
| 流式输出 | ✅ | SSE token 级增量 + 思考过程时间线 + 完成事件带证据与校验 |
| 问答提速 | ✅ | 一次问答原本串行跑五次模型调用（规划/改写/作答/审稿/反思）。现在：规划与查询改写**并行**、规划与反思**关掉思维链**（结构化任务，思维链只加延迟）、审稿只在深思或有未核实引用时才跑、**证据条数按问题类型自适应**（数值 5 / 概念 7 / 对比 10，邻块 0–3）。对比题 16.5s → **6.6s** |
| 答案缓存 | ✅ | 同一问题在同一份语料上 10 分钟内复用答案（`ANSWER_CACHE_TTL`，0=关闭）。缓存键含模型 / 库规模 / 是否深思 / 证据预算，避免"改了参数还返回旧答案"；命中时**仍逐段回放 token**，不破坏打字效果。回归测试传 `no_cache` 强制走完整链路 |
| 术语表 | ✅ | 107 条论文术语（`data/glossary.json`），翻译时**只注入本批出现的**术语（≤12 条），避免模型"为了用术语而用术语"；落库前统计同词多译。不做正则强制替换——会改坏"隐单元的维度"这类正常表达 |
| 访问防护 | ✅ | 滑动窗口限流（每 IP 120 次/分，问答类单独 30 次/分）、上传解析并发 1（第二个人得到明确提示而不是干等）、演示令牌三档 `off/warn/enforce`；前端自动透传 `?token=` 并从地址栏抹除 |
| 数据安全 | ✅ | 删除进回收站（可恢复）+ 审计日志 + 前端二次确认 |
| 溯源可核验 | ✅ | 100 条全库抽样（`tests/citation_audit.py`）：拿每个块的 bbox 回 PDF 取矩形文本对账，**可达 98/98**、精确高亮 84/98；2 条为图片版 PDF（无文本层）单独归类，不混进分母 |
| 公式按需转 LaTeX | ✅ | 公式块按 bbox 高清裁剪后按需走 VLM 识别为标准 LaTeX 并落盘缓存（`/api/documents/{id}/formulas/{cid}/latex`），离线优雅降级 |
| 论文图/表裁剪预览 | ✅ | 对照视图自动按几何边界裁剪论文原图与表格区域嵌入展示（`app/parse/figure_crop.py`），缓存落盘秒开 |
| 写作 Copilot | ✅ | idea → Abstract / Introduction / Related Work / Research Plan；**References 由服务端按 GB/T 7714 从库内元数据生成，模型只能写 `[n]`**，编造条目结构上不可能（官方 1.6.1） |
| 多用户 / 协同过滤推荐 | ✅ | 支持多研究者画像切换与按用户反馈隔离（`/api/discover/users`），基于 User-CF 余弦相似度与 TF-IDF 兴趣画像加权融合（`/api/discover/cf`，官方 1.4.3） |

## 架构

```
Web(Vue3+Element) ──HTTP──► FastAPI
                              │
                     ┌────────┴────────┐
                     │ LangGraph 编排   │  plan → retrieve → answer → verify
                     │                  │      ↑___________replan______|
                     └────────┬────────┘           review → reflect
                              │
        ┌─────────┬───────────┼───────────┬──────────┐
   解析(PyMuPDF) 检索(BM25+向量) 锚点校验  图谱(NetworkX) 记忆(SQLite)
                              │
                    SQLite(元数据) + Chroma/SQLite(向量) + 本地文件
```

## 快速开始

```bash
# 1. 依赖
python -m venv .venv
source .venv/Scripts/activate      # Windows Git Bash
pip install -r requirements.txt

# 2. 配置（不填也能跑，走 mock 模式）
cp .env.example .env
# 必填：LLM_API_KEY / LLM_MODEL；想要好的检索效果再填 EMB_* 两项

# 3. 拉取公开演示论文集（可选，6 篇经典论文含 v1/v7 去重样本）
python scripts/fetch_demo_papers.py

# 4. 启动
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

打开 <http://127.0.0.1:8000> 即界面，<http://127.0.0.1:8000/docs> 是自动生成的 API 文档。

首次进来点左侧**「一键导入官方测试集」**，会把 `data/pdf/` 下论文（含 Attention v1/v7 版本去重样本、扫描件、长文档）后台入库。

## 三种模型接入方式

| 模式 | 配置 | 用途 |
| --- | --- | --- |
| 云 API | `LLM_BASE_URL` + `LLM_API_KEY` + `LLM_MODEL` | 默认，接 DeepSeek/通义/智谱等任意 OpenAI 兼容服务 |
| 本地 Ollama | `OLLAMA_ENABLED=1` + `LLM_ROUTE=local` | 3B 量化模型，呼应"本地模型部署加分"，也可作断网兜底 |
| Mock | `LLM_MOCK=1` | 无密钥时整条链路照常跑通，用于评审环境自检 |

界面上的模型徽标可以直接切「云端 / 本地」，但它改的是**这一次请求**，不是上面这张表的
全局配置：请求带 `X-LLM-Route` 头 → 中间件写入 contextvar → 本次请求内所有模型调用
（含流式）都读这个值，响应结束即失效。全局路由仍然只在后台参数中心改，避免一个未鉴权的
页面按钮变成"换掉全站模型"的写接口。`OLLAMA_MODEL` 必须与本机 `ollama list` 里的名字
一致（本机是自训模型 `sciagent-3b-v2`）——不一致时探测会直接报"本机没有模型 X"，
而不是让人点了按钮等半分钟再看到 404。

Embedding 同理：`EMB_PROVIDER=api|local|hash`。**强烈建议用 api**（bge-m3），
hash 兜底只能做词形匹配，语义召回会明显变差——这一点在文档里如实说明，不粉饰。

## 目录结构

```
app/
├── core/      config 配置 / logger 日志 / llm 模型网关（云+Ollama+mock 三路）
├── db/        models 八张表 / session SQLite+WAL
├── parse/     structure 版面解析 / ocr 扫描件兜底
├── rag/       chunker 切块 / embed 向量 / store 向量库 / hybrid 混合检索
│              anchors 锚点校验 / dedup 内容去重
├── agents/    state 状态 / prompts 提示词 / nodes 七节点 / graph 编排
├── pipeline/  ingest 入库管线（解析→去重→切块→向量化→落库）
├── tools/     external 外部 API 工具链 / chart CSV→五种图表代码+图注 / topology 架构图四格式
├── research/  future_work 提炼与后继比对 / reproducibility 复现性评估
└── api/       routes 全部 HTTP 接口
web/           Vue3 + Element Plus 单页（CDN，无构建链）
data/          pdf 测试集 / uploads 上传 / pages 页图 / chroma 向量 / sciagent.db
docs/          技术文档（技术文档.pdf）/ 方案设计 / 测评报告 / qa 全套测试交付物
tests/         qa_suite 回归台 / qa_report 报告 / browser_cdp 浏览器驱动 /
               container_rehearsal 容器布局预演 / restore_scanned 扫描件恢复
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/documents/upload` | 上传 PDF（命中重复会返回三选一决策 + 版本差异报告） |
| POST | `/api/documents/resolve` | keep_new / keep_old / both |
| GET | `/api/documents/{id}/diff` | 与库内旧版本的章节级差异 |
| GET | `/api/documents/{id}/page/{n}.png` | 渲染单页，供阅读器与高亮 |
| GET | `/api/documents/{id}/sections` | 章节树 |
| POST | `/api/chat` | 多 Agent 问答（返回答案+证据+校验+trace；`thinking` 可选 true/false 覆盖本次模式） |
| GET | `/api/graph` | 引用图谱 + PageRank/介数/社区（`?refresh=true` 跳缓存） |
| POST | `/api/graph/survey` | 基于图谱影响力排序生成带引用的领域综述 |
| POST | `/api/library/rescan` | 批量导入官方测试集 |
| GET | `/api/system/info` | 模型路由/向量后端/OCR 能力自检 |
| GET | `/api/documents/{id}/page/{n}/text` | 页内词级文本层（划词与角标点击的底座） |
| GET | `/api/documents/{id}/references` | References 逐条索引：编号 → 页码 + bbox |
| POST | `/api/translate` | 划词翻译（即译即返，不落库） |
| POST | `/api/documents/{id}/translate-en` | 启动整篇中译英（后台任务 + 3 路并发） |
| GET | `/api/documents/{id}/translate-en` | 译英进度与英文版预览 |
| GET | `/api/documents/{id}/translate-en.md` | 下载英文版 Markdown |
| GET | `/api/documents/{id}/translate-zh` | 中文译本预览（读 translations 缓存拼 Markdown） |
| GET | `/api/documents/{id}/translate-zh.md` | 下载中文译本 Markdown |
| GET | `/api/documents/{id}/references/{n}/cites` | 第 n 条参考文献被正文哪些地方引用（反向跳转） |
| GET | `/api/discover/search` | arXiv 检索候选论文，标注库里是否已有 |
| POST | `/api/discover/import` | 下载指定 arXiv 编号并走完整入库 |
| GET | `/api/discover/references` | 库内论文的参考文献候选（按正文被引次数排序） |
| POST | `/api/discover/references/import` | 批量补全（后台任务），配 `/api/discover/jobs/{id}` 轮询 |
| GET | `/api/discover/recommend` | 新论文推荐：TF-IDF 兴趣画像 + 中文理由 + GitHub 标记 |
| GET/POST | `/api/discover/feedback` | 赞 / 踩 / 点开反馈（影响下次推荐排序） |
| GET | `/api/admin/params` | 参数定义 + 当前值 + 来源（密钥只给掩码） |
| PUT | `/api/admin/params` | 保存参数（整批校验，返回需重启 / 需重建索引项） |
| POST | `/api/admin/params/reset` | 恢复到启动时的 .env 值（不碰密钥明文） |
| GET | `/api/admin/overview` | 语料规模、存储、模型与向量库状态、运行时、审计 |
| GET | `/api/keepalive` | 保活状态：最近心跳时间、耗时、累计次数、最近错误 |
| POST | `/api/keepalive/beat` | 手动补一次心跳（外部 cron / 计划任务调它，30 秒内幂等） |
| POST | `/api/admin/test-model` | 真实调用一次模型，回报耗时 / token / 空回复诊断 |
| POST | `/api/write/outline` | 写作 Copilot：idea → 四段框架 + 无幻觉 References |
| POST | `/api/write/topology` | idea（或大纲）→ 架构拓扑图，一次返回 Mermaid / DOT / TikZ / Matplotlib |
| GET/POST | `/api/documents/{id}/bilingual[/translate]` | 中英对照段落 / 按需翻译 |
| POST | `/api/chat/stream` | SSE 流式问答（thinking / token / done 事件；`thinking=true` 时推理片段不逐字推，只报"推理完成（N 字）"） |
| GET/POST | `/api/tools/*` | 工具健康检查、schema、显式调用、LLM Function Calling 决策 |
| POST | `/api/tools/csv2chart` | CSV → 柱状/折线/雷达/三线表 × Mermaid / TikZ / Matplotlib / LaTeX / Markdown + Figure Caption |
| GET | `/api/research/future-work` | Future Work 提炼去重与后继文献比对 |
| GET | `/api/research/reproducibility` | 论文开源代码复现性评估 |
| GET | `/api/documents/trash` · `/api/audit` | 回收站与关键写操作审计 |
| POST | `/api/documents/{id}/restore` | 从回收站恢复（重新解析源文件） |

## 回归测试

```bash
./.venv/Scripts/python.exe tests/qa_suite.py --group all      # 全量 QA（证据落 docs/qa/evidence/）
./.venv/Scripts/python.exe tests/qa_report.py                 # 生成测试总表与回归报告
```

交付物见 `docs/qa/`：测试用例总表、缺陷与修复记录、最终回归报告、逐项自评、可复现交付说明。

后台与部署：`docs/后台控制台.md`（参数中心怎么用）、`docs/部署对比-本地vs云端.md`（两条路的成本/延迟/显存/合规取舍）。

## 批量脚本

```bash
python scripts/bulk_import.py        # 批量导入 data/pdf（断点续传，逐文件计时）
python scripts/rebuild_citations.py  # 解析器升级后刷新引用表（不重算向量）
```

## 设计取舍（为什么这么写）

1. **不用 LangChain 的 AgentExecutor**：黑盒，讲不清"失败了怎么重规划"。LangGraph 的图就是文档。
2. **向量库双后端**：赛题点名 Chroma，但它在部分 Python 版本装不上；SQLite 里也存一份向量，
   Chroma 缺失时自动降级，作品不会因为一个包而整体不可用。
3. **前端不上构建链**：8 天工期里 npm 是纯风险项，Vue3 + Element Plus 走 CDN 即可交付。
4. **OCR 用视觉大模型而非 PaddleOCR**：扫描件只有几十页，按页调用成本极低；
   paddle 的安装成功率是 8 天工期内不可接受的风险。
5. **锚点不放给模型生成**：模型只给 chunk 序号，坐标由服务端渲染。这是"可验证"的前提。

## 部署

```bash
docker compose up -d --build     # 单容器，数据挂 ./data
```

生产建议：Caddy 反代 + HTTPS；源站只放行 CDN 回源段；`DEMO_ACCESS_TOKEN` 给评审专用口令。

### 在线演示（托管版）

演示实例跑在托管沙箱上，**不依赖任何人的电脑开机**：

```bash
python scripts/build_deploy.py            # 生成 deploy/（app + web + SQLite + PDF，235 MB）
# 再把 deploy/ 整个目录交给托管平台启动：python run.py（读 PORT，绑 0.0.0.0）
```

两个坑和对应做法，都写在 `.github/workflows/keepalive.yml` 与 `app/core/warmup.py` 里：

| 坑 | 做法 |
| --- | --- |
| 沙箱空闲会休眠，唤醒后第一个请求要等 20–30 秒 | 每 5 分钟 GET `/api/warm` 保活（GitHub Actions 定时任务）；页面打开时前端也静默打一次，超过 3 秒显示「正在唤醒模型」提示条 |
| 冷启动最贵的一步是 jieba 对 2 万个块分词（11.9 秒） | 分词结果落盘 `data/bm25_tokens.txt`（按块 id 序列算指纹，入库后自动失效），构建时一并打包，云端不跑分词 |

## 架构边界与演进路线

- **检索与离线档位**：云端模式推荐 `EMB_PROVIDER=api`（1024 维语义向量），离线模式走 `bge-m3` 双轨独立向量列；`hash` 仅作零依赖兜底档。
- **版面与扫描件**：阅读器采用页图 + 词级透明文本层（零 PDF.js worker 依赖、排版 100% 还原）；扫描件走 VLM OCR 入库并提供「翻译本页」与双语对照；表格按列几何重建网格。
- **近期已完成升级（v2.0 冲刺）**：
  1. ✅ 表格纯数字行与正文隔离防污染 + 多篇对比最小文档配额；
  2. ✅ 公式块按需 VLM 转 LaTeX 并落盘缓存；
  3. ✅ AVL 最近角色距离数字-实体绑核（拦截 `671B/37B` 等张冠李戴）；
  4. ✅ 轻量多用户工作区 + User-CF 协同过滤推荐融合 + CI Docker 镜像构建校验。
  5. ⏳ 待本机启动 Ollama 后补跑 `scripts/ab_verify.py` 本地 3B 正向消融数据并更新 PDF 终版。

## 许可证

代码 MIT（见 `LICENSE`）；`data/pdf/` 下论文版权归原作者，仅用于赛事测试。
