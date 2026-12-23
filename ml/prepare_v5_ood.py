"""构造 v5 四大补强区域 SFT 训练数据（严格零泄漏）。

针对 OOD 评测暴露的 4 项短板定向造数：
1. cross_doc    (目标 80 条)：跨文献双证据对比（强制同时引用 [1] 和 [2]，长度 90–320 字）
2. table_qa     (目标 64 条)：真实 Markdown 表格极值/列对齐/跨行对比问答（强制 [1] + 100% 数字保真）
3. formula_qa   (目标 48 条)：复杂公式与算法逐步拆解与符号说明（拉回展开深度，110–340 字）
4. write_struct (目标 64 条)：36 条 JSON 论文框架（严格 json.loads + 无重复键 + 拒绝套话）+ 28 条 Mermaid flowchart LR

严格排除：
- data/sft/dev.jsonl 中的全部 chunk_id
- ml/eval_ood_uncovered.py 抽中的全部 cross_doc / table_qa / formula_qa 片段文本指纹

用法（应用 venv，调用云端教师模型生成并做硬校验）：
    .venv/Scripts/python.exe ml/prepare_v5_ood.py --out data/sft/v5_ood_train.jsonl
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agents.prompts import SYSTEM_CONTRACT  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.llm import LLMError, gateway  # noqa: E402
from app.rag.bilingual import detect_lang  # noqa: E402
from app.rag.chunker import strip_carry  # noqa: E402
from ml.eval_ood_uncovered import build_ood_cases  # noqa: E402

RE_CITE = re.compile(r"\[\d{1,2}\]")
RE_NUM = re.compile(r"\d+(?:\.\d+)?%?")
RE_META = re.compile(r"根据(提供的)?证据|受证据限制|由于篇幅|综上所?述|可能|大概|或许|作为(一个)?AI")
RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_REPEAT = re.compile(r"(.{6,60}?)\1{2,}", flags=re.S)

SYS_QA = SYSTEM_CONTRACT.format(role="科研写作助手")
SYS_OUTLINE = (
    '你是学术写作助手。严格只输出合法 JSON，不要包含 Markdown 代码块或任何解释。'
    '格式：{"title":"...","sections":[{"name":"Abstract","points":["..."]},{"name":"Method","points":["..."]}]}。'
)
SYS_MERMAID = "你是系统架构图生成器。只输出一段合法的 Mermaid flowchart LR 代码，不要输出任何额外说明文字。"


def _collect_excluded() -> tuple[set[str], set[str]]:
    """收集 dev.jsonl 的 chunk_id 和 OOD 评测证据的前缀指纹，确保零泄漏。"""
    excluded_ids: set[str] = set()
    dev_path = ROOT / "data" / "sft" / "dev.jsonl"
    if dev_path.exists():
        with dev_path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                obj = json.loads(line)
                cid = (obj.get("meta") or {}).get("chunk_id")
                if cid:
                    excluded_ids.add(str(cid))

    excluded_snippets: set[str] = set()
    ood_cases = build_ood_cases(ROOT / "data" / "sciagent.db")
    for c in ood_cases:
        body = c.get("ev_body") or ""
        for part in body.split("\n"):
            p = part.strip()
            if len(p) >= 60 and not p.startswith("["):
                excluded_snippets.add(p[:80])
    return excluded_ids, excluded_snippets


def _is_excluded(chunk_id: str, text: str, ex_ids: set[str], ex_snips: set[str]) -> bool:
    if str(chunk_id) in ex_ids:
        return True
    head = (text or "").strip()[:80]
    if head in ex_snips:
        return True
    for s in ex_snips:
        if s and s in (text or ""):
            return True
    return False


def _nums_ok(ans: str, ev_text: str) -> bool:
    ev_nums = set(RE_NUM.findall(ev_text.replace(" ", "")))
    for n in set(RE_NUM.findall(ans.replace(" ", ""))):
        if n not in ev_nums:
            return False
    return True


def _chat_json_retry(msgs: list[dict[str, str]], model: str, temp: float = 0.5, max_tokens: int = 3200) -> dict[str, Any]:
    for attempt in range(3):
        try:
            return gateway.chat_json(msgs, temperature=temp, max_tokens=max_tokens, model=model)
        except LLMError as exc:
            if attempt == 2:
                print(f"  [warn] LLM failed: {exc}", flush=True)
            time.sleep(1.2 + attempt)
    return {}


# ---------------------------------------------------------------------------
# 1. Cross-Document Dual-Evidence Comparison (cross_doc)
# ---------------------------------------------------------------------------
def build_cross_doc(con: sqlite3.Connection, ex_ids: set[str], ex_snips: set[str],
                    target: int, model: str, rng: random.Random) -> list[dict]:
    rows = con.execute(
        "select c.id, c.doc_id, c.page, c.section_path, c.text, d.title "
        "from chunks c join documents d on d.id=c.doc_id "
        "where c.kind='text' and length(c.text) between 280 and 780 order by c.doc_id, c.page, c.idx"
    ).fetchall()
    by_doc: dict[str, list[dict]] = {}
    for r in rows:
        txt = (r["text"] or "").strip()
        if _is_excluded(r["id"], txt, ex_ids, ex_snips):
            continue
        if detect_lang(txt) != "en":
            continue
        letters = sum(1 for ch in txt if ch.isalpha())
        if letters / max(1, len(txt)) < 0.62:
            continue
        by_doc.setdefault(r["doc_id"], []).append(dict(r))

    doc_ids = [d for d, lst in by_doc.items() if lst]
    pairs: list[tuple[dict, dict]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for _ in range(target * 4):
        if len(pairs) >= int(target * 1.45):
            break
        d1, d2 = rng.sample(doc_ids, 2)
        c1 = rng.choice(by_doc[d1])
        c2 = rng.choice(by_doc[d2])
        key = (str(c1["id"]), str(c2["id"]))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        pairs.append((c1, c2))

    gen_sys = """你是科研跨文献对比数据构造器。每组给定两篇不同论文的真实证据 [1] 和 [2]。
请针对两段证据的异同、互补点或各自解决的问题，造一道高质量中文对比题，并给出准确、结构清晰的对比答案。

严格输出 JSON：
{"items": [{"group": 1, "q": "...", "a": "..."}]}

硬性规则：
1. q 必须明确要求对比 [1] 和 [2]（长度 22–90 字）；
2. a 用简体中文，必须同时引用 [1] 和 [2]，严禁出现 [3] 及以上编号；
3. 先一句话点出核心差异或分工，再分点对比两篇做法/实验结果，长度 100–300 字；
4. a 中所有数字、模型名、指标名必须严格出自 [1] 或 [2]，严禁编造或换算；
5. 严禁出现“根据提供的证据”“受证据限制”“综上所述”“可能/大概/或许”等元话语。"""

    def worker(batch: list[tuple[dict, dict]]) -> list[dict]:
        blocks = []
        evs = []
        for idx, (c1, c2) in enumerate(batch, 1):
            ev = (
                f"[1] p{c1['page']} · {c1['title'][:36]}\n{c1['text'][:520]}\n\n"
                f"[2] p{c2['page']} · {c2['title'][:36]}\n{c2['text'][:520]}"
            )
            evs.append((ev, c1, c2))
            blocks.append(f"### 证据组 {idx}\n{ev}")
        user = "\n\n".join(blocks) + f"\n\n请对全部 {len(batch)} 组各造 1 道双文献对比题，输出 JSON。"
        obj = _chat_json_retry([{"role": "system", "content": gen_sys}, {"role": "user", "content": user}], model)
        arr = obj.get("items") or []
        out = []
        for it, (ev, c1, c2) in zip(arr, evs):
            q = str(it.get("q") or "").strip()
            a = str(it.get("a") or "").strip()
            cites = [int(c.strip("[]")) for c in RE_CITE.findall(a)]
            if not (18 <= len(q) <= 110 and 90 <= len(a) <= 340):
                continue
            if not (1 in cites and 2 in cites) or any(n > 2 or n < 1 for n in cites):
                continue
            if RE_META.search(a) or RE_REPEAT.search(a) or not _nums_ok(a, ev):
                continue
            out.append({
                "messages": [
                    {"role": "system", "content": SYS_QA},
                    {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n{q}"},
                    {"role": "assistant", "content": a},
                ],
                "meta": {"source": "v5_cross_doc", "chunk_ids": [c1["id"], c2["id"]]},
            })
        return out

    batches = [pairs[i : i + 4] for i in range(0, len(pairs), 4)]
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for got in ex.map(worker, batches):
            results.extend(got)
            if len(results) >= target:
                break
    return results[:target]


# ---------------------------------------------------------------------------
# 2. Real Markdown Table Numeric & Alignment QA (table_qa)
# ---------------------------------------------------------------------------
def build_table_qa(con: sqlite3.Connection, ex_ids: set[str], ex_snips: set[str],
                   target: int, model: str, rng: random.Random) -> list[dict]:
    rows = con.execute(
        "select c.id, c.page, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
        "where c.kind='table' and c.text like '%|%' and length(c.text) between 180 and 950"
    ).fetchall()
    pool = [dict(r) for r in rows if not _is_excluded(r["id"], r["text"], ex_ids, ex_snips)]
    rng.shuffle(pool)
    pool = pool[: int(target * 1.45)]

    gen_sys = """你是学术论文表格问答数据构造器。每组给定一段真实 Markdown 实验/超参数表格 [1]。
请构造一道**精准考察表格列名对齐、行内参数提取、或跨行最大/最小值查找**的中文问题与答案。

严格输出 JSON：
{"items": [{"group": 1, "q": "...", "a": "..."}]}

硬性规则：
1. 问题类型在以下四类中轮换：极值查找（最大/最小/最高/最低行及其全部关键参数）、多行对比、指定配置参数提取、趋势总结；
2. 答案必须用简体中文，严格把**列名与数值一一对应**（切勿把 Batch size 说成吞吐量、把 Layers 说成头数）；
3. 答案必须包含 [1]，严禁 [2] 及以上，严禁编造或自行加减换算表内没有的数字；
4. 长度 75–280 字，严禁出现“根据提供的证据”“综上所述”“可能/大概”等元话语。"""

    def worker(batch: list[dict]) -> list[dict]:
        blocks, evs = [], []
        for idx, r in enumerate(batch, 1):
            ev = f"[1] p{r['page']} · {r['title'][:36]}（表格）\n{r['text'][:820]}"
            evs.append((ev, r))
            blocks.append(f"### 表格组 {idx}\n{ev}")
        user = "\n\n".join(blocks) + f"\n\n请对全部 {len(batch)} 个表格各造 1 道表格数值问答，输出 JSON。"
        obj = _chat_json_retry([{"role": "system", "content": gen_sys}, {"role": "user", "content": user}], model)
        arr = obj.get("items") or []
        out = []
        for it, (ev, r) in zip(arr, evs):
            q = str(it.get("q") or "").strip()
            a = str(it.get("a") or "").strip()
            cites = [int(c.strip("[]")) for c in RE_CITE.findall(a)]
            if not (16 <= len(q) <= 100 and 70 <= len(a) <= 320):
                continue
            if not cites or any(n != 1 for n in cites):
                continue
            if RE_META.search(a) or RE_REPEAT.search(a) or not _nums_ok(a, ev):
                continue
            out.append({
                "messages": [
                    {"role": "system", "content": SYS_QA},
                    {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n{q}"},
                    {"role": "assistant", "content": a},
                ],
                "meta": {"source": "v5_table_qa", "chunk_id": r["id"]},
            })
        return out

    batches = [pool[i : i + 4] for i in range(0, len(pool), 4)]
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for got in ex.map(worker, batches):
            results.extend(got)
            if len(results) >= target:
                break
    return results[:target]


# ---------------------------------------------------------------------------
# 3. Formula & Algorithm Step-by-Step Explanation (formula_qa)
# ---------------------------------------------------------------------------
def build_formula_qa(con: sqlite3.Connection, ex_ids: set[str], ex_snips: set[str],
                     target: int, model: str, rng: random.Random) -> list[dict]:
    rows = con.execute(
        "select c.id, c.page, c.text, d.title from chunks c join documents d on d.id=c.doc_id "
        "where (c.kind='formula' or (c.kind='text' and (c.text like '%softmax%' or c.text like '%Algorithm%' or c.text like '%∑%' or c.text like '%√%' or c.text like '%θ%'))) "
        "and length(c.text) between 220 and 820"
    ).fetchall()
    pool = [dict(r) for r in rows if not _is_excluded(r["id"], r["text"], ex_ids, ex_snips)]
    rng.shuffle(pool)
    pool = pool[: int(target * 1.5)]

    gen_sys = """你是科研公式与算法解析数据构造器。每组给定一段含公式或算法步骤的真实论文片段 [1]。
请造一道中文解析题，并给出**步骤清晰、符号逐一对应、方向与限定条件完全忠于原文**的答案。

严格输出 JSON：
{"items": [{"group": 1, "q": "...", "a": "..."}]}

硬性规则：
1. 问题要求解释核心计算步骤、关键符号含义及适用范围/限定条件；
2. 答案用简体中文，**先分步说明核心计算流程，再逐一列出关键符号含义与限定条件**，长度 120–320 字（禁止敷衍成一句话）；
3. 严禁反转因果/适用范围（如“仅用于A，不用于B”不能写反），严禁编造原文未出现的数字；
4. 答案必须带 [1]，严禁 [2] 及以上，严禁出现“根据提供的证据”“综上所述”“可能/大概”等元话语。"""

    def worker(batch: list[dict]) -> list[dict]:
        blocks, evs = [], []
        for idx, r in enumerate(batch, 1):
            ev = f"[1] p{r['page']} · {r['title'][:36]}\n{r['text'][:740]}"
            evs.append((ev, r))
            blocks.append(f"### 公式/算法组 {idx}\n{ev}")
        user = "\n\n".join(blocks) + f"\n\n请对全部 {len(batch)} 组各造 1 道公式/算法解析题，输出 JSON。"
        obj = _chat_json_retry([{"role": "system", "content": gen_sys}, {"role": "user", "content": user}], model)
        arr = obj.get("items") or []
        out = []
        for it, (ev, r) in zip(arr, evs):
            q = str(it.get("q") or "").strip()
            a = str(it.get("a") or "").strip()
            cites = [int(c.strip("[]")) for c in RE_CITE.findall(a)]
            if not (16 <= len(q) <= 100 and 110 <= len(a) <= 360):
                continue
            if not cites or any(n != 1 for n in cites):
                continue
            if RE_META.search(a) or RE_REPEAT.search(a) or not _nums_ok(a, ev):
                continue
            out.append({
                "messages": [
                    {"role": "system", "content": SYS_QA},
                    {"role": "user", "content": f"【证据】\n{ev}\n\n【问题】\n{q}"},
                    {"role": "assistant", "content": a},
                ],
                "meta": {"source": "v5_formula_qa", "chunk_id": r["id"]},
            })
        return out

    batches = [pool[i : i + 4] for i in range(0, len(pool), 4)]
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for got in ex.map(worker, batches):
            results.extend(got)
            if len(results) >= target:
                break
    return results[:target]


# ---------------------------------------------------------------------------
# 4. Structured Writing: JSON Paper Outline + Mermaid flowchart LR
# ---------------------------------------------------------------------------
OUTLINE_IDEAS = [
    "基于分层图注意力网络的多跳科学文献问答与证据链追踪方法",
    "面向低资源消费级显卡的动态秩分配 QLoRA 微调与显存压缩策略",
    "融合多尺度视觉标记剪枝的高分辨率医学影像 Vision Transformer 加速",
    "面向双栏复杂版面 PDF 的版面感知语义切块与跨页表格还原框架",
    "基于对比学习与难负例挖掘的跨语言学术检索重排模型",
    "利用隐状态稀疏缓存与前缀共享优化长上下文大语言模型推理延迟",
    "面向代码仓库级补全的抽象语法树感知检索增强生成系统",
    "结合不确定性估计的自省式多智能体协作与动态工具路由机制",
    "基于知识图谱子图约束的生物医学药物重定位可解释预测模型",
    "利用周期性温度退火与梯度裁剪稳定极低比特量化神经网络训练",
    "面向实时语音转写与双语字幕对齐的流式端到端 Conformer 架构",
    "基于差分隐私与联邦蒸馏的跨医院多中心电子病历协同建模",
    "融合强化学习人类反馈与细粒度过程奖励的数学定理自动证明",
    "利用局部窗口与全局稀疏锚点混合注意力提升长视频时序定位精度",
    "基于因果特征解耦的抗分布偏移遥感图像目标检测方法",
    "面向多模态科研图表理解的像素级数值提取与语义对齐预训练",
    "利用混合专家路由负载均衡优化超大规模语言模型预训练吞吐",
    "基于轻量级状态空间模型的移动端实时语义分割与边缘部署",
    "面向长程分子动力学模拟的等变图神经网络势能面加速采样",
    "利用自监督掩码建模与跨模态对比提升工业缺陷小样本检测能力",
    "基于层次化记忆压缩的终身学习对话智能体遗忘抑制机制",
    "面向金融高频时序预测的多尺度频率分解 Transformer 架构",
    "结合物理信息先验与神经算子的偏微分方程快速求解框架",
    "基于令牌级早期退出与推测解码的端侧大模型低功耗推理引擎",
    "面向学术综述自动生成的跨文献观点冲突检测与聚类归纳方法",
    "利用结构化剪枝与知识蒸馏压缩多语言机器翻译编码器体积",
    "基于图对比学习的异构学术引用网络论文影响力早期预测",
    "面向自动驾驶点云与环视相机融合的鸟瞰图时序占据栅格预测",
    "利用合成反事实样本增强大语言模型在拒答与边界识别上的鲁棒性",
    "基于双层优化的超参数自适应调度与神经架构搜索联合框架",
    "面向多轮科研追问的对话状态追踪与历史检索证据增量更新",
    "结合符号执行与大语言模型反馈的智能合约漏洞自动修复系统",
    "利用低秩张量分解降低扩散模型高分辨率文生图采样步数与显存",
    "面向弱监督情感与立场分析的跨领域提示词自适应迁移方法",
    "基于多粒度音频频谱重构的嘈杂环境下说话人分离与增强网络",
    "利用层次化强化学习与课程采样提升机械臂灵巧抓取泛化能力",
    "面向开源软件供应链安全的依赖图异常行为检测与风险传播评估",
    "结合语义缓存与分级索引的高并发企业级检索增强问答网关",
    "基于原型网络与元学习的罕见病病理切片少样本分类框架",
    "利用自适应梯度量化降低分布式数据并行训练的跨节点通信带宽",
]

MERMAID_PIPES = [
    "用户上传PDF -> PyMuPDF版面分析 -> 标题层级切块 -> BGE向量入库 -> 混合检索索引",
    "用户提问 -> 问题改写 -> BM25词法检索/稠密向量检索 -> RRF倒数融合 -> 精排输出",
    "论文原文 -> 英文分句 -> 术语表查词 -> 批量JSON翻译 -> 译文回填渲染",
    "研究想法输入 -> 文献主题检索 -> 章节大纲生成 -> GB/T7714引文绑定 -> LaTeX导出",
    "数据文件上传 -> 字段类型推断 -> 图表类型推荐 -> ECharts配置生成 -> SVG矢量导出",
    "PDF划词选区 -> 坐标归一化 -> 批注落库SQLite -> WebSocket广播 -> 组内成员实时高亮",
    "实验数据集 -> 4-bit量化加载 -> LoRA适配器注入 -> 梯度累积反传 -> 权重合并导出GGUF",
    "自然语言查询 -> 实体关系抽取 -> Neo4j子图检索 -> 路径置信度排序 -> 知识图谱渲染",
    "用户语音输入 -> Whisper流式转写 -> 语义端点检测 -> 智能体工具调用 -> 语音合成播报",
    "传感器时序流 -> 滑动窗口滤波 -> 异常得分计算 -> 告警分级路由 -> 运维工单派发",
    "代码提交触发 -> 静态AST扫描 -> 单元测试并行执行 -> 覆盖率门禁检查 -> 镜像构建发布",
    "医学影像输入 -> 病灶区域分割 -> 多视角特征融合 -> 良恶性分级预测 -> 临床报告生成",
    "前端表单提交 -> JWT鉴权校验 -> 限流中间件拦截 -> 业务服务处理 -> 审计日志落盘",
    "多源日志采集 -> Kafka消息缓冲 -> Flink实时聚合 -> ClickHouse列存 -> 监控大盘告警",
    "论文标题检索 -> arXiv元数据拉取 -> PDF全文下载 -> 摘要关键点提取 -> 个人文献库入藏",
    "模型推理请求 -> 语义缓存查询 -> 命中直接返回/未命中路由GPU -> 令牌流式推送",
    "原始表格图片 -> 单元格边框检测 -> OCR文字识别 -> 行列结构重建 -> Markdown表格输出",
    "用户反馈标注 -> 差样本失败归因 -> 难例定向构造 -> 零泄漏验证拆分 -> 增量微调迭代",
    "科研群聊发消息 -> 敏感词与鉴权检查 -> 消息持久化 -> 在线成员WS推送 -> 离线未读计数",
    "长文档输入 -> 章节目录解析 -> 摘要层级递归 -> 冲突观点比对 -> 文献综述初稿输出",
    "商品图像上传 -> 视觉编码器提取 -> 向量库近邻召回 -> 类目属性重排 -> 相似款推荐展示",
    "SQL自然语言提问 -> 数据库Schema检索 -> SQL草稿生成 -> 只读沙箱校验 -> 图表结果返回",
    "公式图片裁剪 -> LaTeX识别模型 -> 符号语法校验 -> 渲染预览校对 -> 插入论文草稿",
    "多智能体任务下发 -> 规划器拆分子目标 -> 检索员与编码员并行执行 -> 评审员核验汇总",
    "外部API调用 -> 令牌桶限流 -> 失败指数退避重试 -> 熔断降级兜底 -> 指标埋点上报",
    "音频波形输入 -> 梅尔频谱提取 -> Conformer编码 -> CTC解码对齐 -> 双语字幕导出",
    "训练语料导入 -> 去重与控制符清洗 -> 长度分布采样 -> 指令模板封装 -> JSONL分片输出",
    "文献对比请求 -> 双篇证据检索 -> 维度自动对齐 -> 差异矩阵生成 -> 带引用结论输出",
    "客户端断线重连 -> 拉取最后消息ID -> 增量同步历史帧 -> 本地状态合并 -> 恢复实时订阅",
    "微服务灰度发布 -> 流量按权重切分 -> 错误率与延迟观测 -> 自动全量推进/异常一键回滚",
]


def _validate_outline_json(raw: str) -> tuple[bool, str]:
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    if s.count('"sections"') != 1:
        return False, ""
    try:
        obj = json.loads(s)
    except Exception:
        return False, ""
    if not isinstance(obj, dict) or not isinstance(obj.get("title"), str) or len(obj["title"]) < 8:
        return False, ""
    secs = obj.get("sections")
    if not isinstance(secs, list) or not (4 <= len(secs) <= 5):
        return False, ""
    all_pts: list[str] = []
    for sec in secs:
        if not isinstance(sec, dict) or not sec.get("name") or not isinstance(sec.get("points"), list):
            return False, ""
        pts = [str(p).strip() for p in sec["points"] if str(p).strip()]
        if not (2 <= len(pts) <= 3):
            return False, ""
        all_pts.extend(pts)
    # 拒绝跨章节重复套话
    if len(set(all_pts)) < len(all_pts):
        return False, ""
    compact = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if not (220 <= len(compact) <= 680):
        return False, ""
    return True, compact


def build_write_struct(target_json: int, target_mermaid: int, model: str, rng: random.Random) -> list[dict]:
    results: list[dict] = []

    # 4a. JSON paper outlines
    ideas = list(OUTLINE_IDEAS)
    rng.shuffle(ideas)
    json_sys = """你是顶会论文大纲生成器。给定若干研究想法，为每个想法生成一个包含 4 个核心章节的论文框架 JSON。
严格输出：{"items": [{"idx": 1, "outline": {"title": "...", "sections": [{"name": "...", "points": ["...", "..."]}]}}]}
规则：
1. 每个 outline 严格包含 4 个章节（如 Abstract/Introduction/Method/Experiments 或 引言/相关工作/方法设计/实验评估），只允许出现一个 sections 数组；
2. 每个章节的 points 包含 2 条具体、贴合该研究主题的技术要点（每条 15–45 字），严禁不同章节复用相同的空洞套话；
3. 整体简洁紧凑，总字数控制在 300–520 字。"""

    def json_worker(batch: list[str]) -> list[dict]:
        user = "\n".join(f"{i}. {idea}" for i, idea in enumerate(batch, 1)) + f"\n\n请为以上 {len(batch)} 个研究想法各生成 1 个 4 章节 JSON 论文框架。"
        obj = _chat_json_retry([{"role": "system", "content": json_sys}, {"role": "user", "content": user}], model, temp=0.6)
        arr = obj.get("items") or []
        out = []
        for it, idea in zip(arr, batch):
            outline = it.get("outline") if isinstance(it, dict) else None
            raw = json.dumps(outline, ensure_ascii=False, separators=(",", ":")) if isinstance(outline, dict) else str(outline or "")
            ok, compact = _validate_outline_json(raw)
            if not ok:
                continue
            out.append({
                "messages": [
                    {"role": "system", "content": SYS_OUTLINE},
                    {"role": "user", "content": f"研究想法：{idea}。请生成包含 4 个核心章节的论文框架 JSON。"},
                    {"role": "assistant", "content": compact},
                ],
                "meta": {"source": "v5_write_json"},
            })
        return out

    j_batches = [ideas[i : i + 4] for i in range(0, len(ideas), 4)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for got in ex.map(json_worker, j_batches):
            results.extend(got)
            if sum(1 for r in results if r["meta"]["source"] == "v5_write_json") >= target_json:
                break

    # 4b. Mermaid flowchart LR (rule-generated + LLM-polished for crisp valid Mermaid syntax)
    pipes = list(MERMAID_PIPES)
    rng.shuffle(pipes)
    m_sys = """你是 Mermaid 架构图代码生成器。给定若干系统流水线描述，为每条生成一段简洁、100% 语法合法的 Mermaid flowchart LR 代码。
严格输出 JSON：{"items": [{"idx": 1, "code": "flowchart LR\\n    A[节点1] --> B[节点2]\\n..."}]}
规则：
1. 第一行必须是 flowchart LR；
2. 每个节点用简短英文 ID + 中文方括号标签（如 A[用户上传PDF]），连线统一用 -->；
3. 若描述中含“/”表示双分支，写成两个并行分支节点汇合到下游；
4. 不要输出 ```mermaid 代码块标记或任何解释文字。"""

    def mermaid_worker(batch: list[str]) -> list[dict]:
        user = "\n".join(f"{i}. {p}" for i, p in enumerate(batch, 1)) + f"\n\n请为以上 {len(batch)} 条流水线各生成合法 Mermaid flowchart LR 代码。"
        obj = _chat_json_retry([{"role": "system", "content": m_sys}, {"role": "user", "content": user}], model, temp=0.4)
        arr = obj.get("items") or []
        out = []
        for it, pipe in zip(arr, batch):
            code = str((it.get("code") if isinstance(it, dict) else "") or "").strip()
            if code.startswith("```"):
                code = re.sub(r"^```(?:mermaid)?\s*|\s*```$", "", code, flags=re.S).strip()
            if not code.startswith("flowchart LR") or "-->" not in code or len(code) < 40 or len(code) > 420:
                continue
            out.append({
                "messages": [
                    {"role": "system", "content": SYS_MERMAID},
                    {"role": "user", "content": f"请为“{pipe}”生成 Mermaid flowchart LR 架构图代码。"},
                    {"role": "assistant", "content": code},
                ],
                "meta": {"source": "v5_write_mermaid"},
            })
        return out

    m_batches = [pipes[i : i + 5] for i in range(0, len(pipes), 5)]
    m_results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for got in ex.map(mermaid_worker, m_batches):
            m_results.extend(got)
            if len(m_results) >= target_mermaid:
                break

    json_keep = [r for r in results if r["meta"]["source"] == "v5_write_json"][:target_json]
    return json_keep + m_results[:target_mermaid]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "sft" / "v5_ood_train.jsonl"))
    ap.add_argument("--cross", type=int, default=80)
    ap.add_argument("--table", type=int, default=64)
    ap.add_argument("--formula", type=int, default=48)
    ap.add_argument("--write-json", type=int, default=36)
    ap.add_argument("--write-mermaid", type=int, default=28)
    ap.add_argument("--model", default="")
    ap.add_argument("--seed", type=int, default=2026)
    args = ap.parse_args()

    model = args.model or settings.llm_model
    rng = random.Random(args.seed)
    ex_ids, ex_snips = _collect_excluded()
    print(f"教师模型={model} | 已排除 dev chunk={len(ex_ids)}，OOD 指纹={len(ex_snips)}", flush=True)

    con = sqlite3.connect(ROOT / "data" / "sciagent.db")
    con.row_factory = sqlite3.Row

    t0 = time.time()
    cross = build_cross_doc(con, ex_ids, ex_snips, args.cross, model, rng)
    print(f"  [1/4] cross_doc   : {len(cross)}/{args.cross} 条 ({time.time()-t0:.1f}s)", flush=True)

    t1 = time.time()
    table = build_table_qa(con, ex_ids, ex_snips, args.table, model, rng)
    print(f"  [2/4] table_qa    : {len(table)}/{args.table} 条 ({time.time()-t1:.1f}s)", flush=True)

    t2 = time.time()
    formula = build_formula_qa(con, ex_ids, ex_snips, args.formula, model, rng)
    print(f"  [3/4] formula_qa  : {len(formula)}/{args.formula} 条 ({time.time()-t2:.1f}s)", flush=True)

    con.close()

    t3 = time.time()
    write = build_write_struct(args.write_json, args.write_mermaid, model, rng)
    n_j = sum(1 for x in write if x["meta"]["source"] == "v5_write_json")
    n_m = sum(1 for x in write if x["meta"]["source"] == "v5_write_mermaid")
    print(f"  [4/4] write_struct: {len(write)} 条 (JSON={n_j}/{args.write_json}, Mermaid={n_m}/{args.write_mermaid}) ({time.time()-t3:.1f}s)", flush=True)

    all_rows = cross + table + formula + write
    rng.shuffle(all_rows)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for r in all_rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"完成：{len(all_rows)} 条 → {out_path}（总耗时 {time.time()-t0:.1f}s）", flush=True)


if __name__ == "__main__":
    main()
