"""七个 Agent 节点的实现。

每个节点都是 SciState -> SciState 的纯函数，只做一件事，便于单测与替换。
设计上刻意让"检索"和"作答"分开：作答节点只能看见检索节点给的证据，
这样"答不出就说没有"才有可能被真正约束住。
"""
from __future__ import annotations

import json
import re
import time

from sqlalchemy import select

from app.agents.prompts import (
    ANSWER_PROMPT,
    COMPARE_PROMPT,
    PLANNER_PROMPT,
    REFLECT_PROMPT,
    REVIEW_PROMPT,
    SYSTEM_CONTRACT,
    render,
)
from app.core.config import settings
from app.core import runtime
from app.core.llm import LLMError, gateway
from app.core.logger import get_logger
from app.agents.factcheck import author_answer, check_author_claim, clean_authors
from app.db.models import Chunk, Document, Lesson, Memory
from app.db.session import SessionLocal
from app.rag import budget
from app.rag.anchors import attach_anchors, citation_table, verify
from app.rag.hybrid import search_with_rerank, tokenize

log = get_logger(__name__)

# 只有用户明确表达"对比/差异/演进"意图时才走多篇对比模板
COMPARE_HINT = re.compile(
    r"(对比|比较|相比|异同|区别|差异|演进|承袭|变化|vs\.?|versus|compare|difference)",
    re.IGNORECASE,
)

# JSON 包裹在"推理模型 + 长表格"上极容易把输出预算烧光（实测返回空串）。
# 兜底改走非推理模型写纯文本，只保留 [n] 引用标记这一条硬约束。
PLAIN_ANSWER_PROMPT = """【证据（每条都可按 [编号] 精确回查原文）】
{evidence}

【问题】
{question}

要求：
- 第一句直接给结论；{mode_rule}
- 每个论断后带 [编号]，编号不得超过证据条数；
- 数字、型号、单位原样抄写，不换算；
- 只写正文，不要 JSON、不要前言、不要写"模型/系统/错误"等元话语；
- 300 字以内。"""


def _step(state: dict, agent: str, tool: str = "", **extra) -> None:
    """往 trace 里记一步，前端据此画 Agent 执行轨迹。"""
    state.setdefault("trace", []).append(
        {"agent": agent, "tool": tool, "t": round(time.time(), 3), **extra}
    )


# ---------------- 规划 ----------------
def node_plan(state: dict) -> dict:
    t0 = time.time()
    mode = state.get("mode", "qa")
    doc_count = len(state.get("doc_ids") or [])

    lessons = _load_lessons(mode, query=state.get("goal", ""))
    state["lessons_used"] = lessons

    # 规划与"查询改写"互不依赖，却是两次独立的模型调用。串行跑等于白等一次往返
    # （实测 1.2s + 1.0s）；并行后这一段只花掉较慢的那一次。
    from concurrent.futures import ThreadPoolExecutor

    offline = runtime.is_offline() or gateway.route() == "local"
    if offline:
        # 离线时不再各叫一次本机 3B 去做"任务规划"和"查询改写"。
        # 这两步都只是文本加工，3B 做出来并不比规则好，却要占掉整条链路一半的
        # 时间（实测 28.8s 里约 13s），更糟的是改写出来的查询会把检索带偏：
        # "Adam 的 beta1 和 beta2" 被改写成一段泛泛的英文，最后检出第 1 页的
        # RNN 段落，答成"文献中未提及"。直接走兜底计划（单篇检索 + 作答）。
        fut = None
        steps, reasoning = [], "离线模式：跳过模型规划与查询改写，走确定性流程"
    else:
        pool = ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(_expand_query, state["goal"])
        try:
            data = gateway.chat_json(
                [
                    {"role": "system", "content": SYSTEM_CONTRACT.format(role="任务规划器")},
                    {
                        "role": "user",
                        "content": render(
                            PLANNER_PROMPT,
                            lessons="；".join(lessons) if lessons else "（暂无）",
                            goal=state["goal"],
                            mode=mode,
                            doc_count=doc_count,
                        ),
                    },
                ],
                temperature=0.1,
                # 规划是一次结构化任务（拆 2–5 步、输出 JSON），思维链在这里只贡献
                # 延迟不贡献质量：实测同一条指令，开思维链多 2–4 秒，步骤数一模一样。
                # 深思模式留给"作答"那一步，规划恒定走快速。
                thinking=False,
            )
            steps = data.get("steps") or []
            reasoning = data.get("reasoning", "")
        except LLMError as exc:
            log.warning("规划失败，使用默认计划：%s", exc)
            steps, reasoning = [], "模型不可用，走确定性流程"

    # 兜底计划：保证流程永不因为规划失败而中断
    if not isinstance(steps, list) or not steps:
        steps = [
            {"type": "retrieve", "query": state["goal"]},
            {"type": "compare" if mode == "compare" else "answer"},
        ]

    # 去重 + 类型白名单 + 步数上限
    allowed = {"retrieve", "answer", "compare", "verify", "reflect"}
    seen: list[dict] = []
    for s in steps[:6]:
        t = (s or {}).get("type")
        if t in allowed and not (t == "retrieve" and any(x["type"] == "retrieve" for x in seen)):
            seen.append(s)
    if not any(s["type"] == "retrieve" for s in seen):
        seen.insert(0, {"type": "retrieve", "query": state["goal"]})

    # 收回并行的查询改写结果；失败不阻塞（_expand_query 内部已兜住异常）
    if fut is None:
        # 离线模式没有发起改写：直接用原问题检索，别把查询再"加工"一遍
        state["expanded_query"] = state["goal"]
    else:
        try:
            state["expanded_query"] = fut.result(timeout=20)
        except Exception:  # noqa: BLE001
            state["expanded_query"] = state["goal"]
        finally:
            pool.shutdown(wait=False)

    state["plan"] = seen
    state["plan_reasoning"] = reasoning
    state["cursor"] = 0
    _step(state, "planner", "plan", steps=len(seen), latency_ms=int((time.time() - t0) * 1000))
    return state


def _load_lessons(mode: str, query: str = "", limit: int = 3) -> list[str]:
    """读取同类任务的历史经验（相关性 + 权重融合排序，消除马太效应）。

    不再在读取时无条件 hits += 1，避免最早写入的 3 条无关经验永久霸榜。
    """
    q_toks = set(tokenize(query)) if query else set()
    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(Lesson)
                .where(Lesson.scene.in_([mode, "通用"]))
                .where(Lesson.error_type != "无")
                .order_by(Lesson.weight.desc(), Lesson.created_at.desc())
                .limit(24)
            ).all()
        )
        if not rows:
            return []
        if q_toks:
            def _score(r: Lesson) -> float:
                l_toks = set(tokenize(f"{r.error_type} {r.action}"))
                overlap = len(q_toks & l_toks) / max(len(q_toks), 1)
                return overlap * 2.5 + float(r.weight or 1.0)
            ranked = sorted(rows, key=_score, reverse=True)
        else:
            ranked = rows
        return [f"[{r.error_type}] {r.action}" for r in ranked[:limit]]


def load_user_memories(limit: int = 5) -> dict[str, str]:
    """读取长期项目记忆（Memory 键值表），按最近更新倒序返回。"""
    try:
        with SessionLocal() as db:
            rows = list(
                db.scalars(
                    select(Memory).order_by(Memory.updated_at.desc()).limit(limit)
                ).all()
            )
            return {r.key: r.value for r in rows if r.key and r.value}
    except Exception:  # noqa: BLE001
        return {}


def save_user_memory(key: str, value: str, kind: str = "preference") -> None:
    """写入或更新长期项目记忆（Memory 键值表）。"""
    k = (key or "").strip()[:128]
    v = (value or "").strip()[:1000]
    if not k or not v:
        return
    with SessionLocal() as db:
        existing = db.get(Memory, k)
        if existing:
            existing.value = v
            existing.kind = kind[:32]
        else:
            db.add(Memory(key=k, kind=kind[:32], value=v))
        db.commit()


_FOLLOWUP_RE = re.compile(
    r"(?:它|它们|其|该(?:方法|模型|论文|分支|模块|机制|实验|架构|结果)|这个|这种|这些|"
    r"上述|上面|前面|后者|前者|两者|对比一下|展开说说|详细说说|继续说说|为什么会|怎么做到的|"
    r"\b(?:it|its|they|them|their|this method|the model|the paper|above|former|latter)\b)",
    re.IGNORECASE,
)


_CHITCHAT_RE = re.compile(
    r"^\s*(?:你是谁|你叫什么(?:名字)?|你是什么(?:模型|助手|ai)?|你好|您好|嗨|hi|hello|谢谢(?:你)?|多谢|感谢|拜拜|再见|你能做什么|你会什么|介绍一下你自己|在吗|今天星期几|讲个(?:冷)?笑话)\s*[？?！!。.]*\s*$",
    re.IGNORECASE,
)
_SMALLTALK_RE = re.compile(
    r"(?:讲个(?:冷)?笑话|今天天气|天气(?:怎么样|真好|真不错)|吃了吗|晚安|早安|陪我聊|聊聊天|唱首歌|写首诗)",
    re.IGNORECASE,
)
_ACADEMIC_HINT_RE = re.compile(
    r"(?:论文|文献|模型|算法|架构|实验|指标|作者|引用|参考|数据|训练|推理|注意|公式|图表|章节|bleu|gpu|adam|transformer|bert|gpt|llama|rag|llm)",
    re.IGNORECASE,
)
_NONSENSE_RE = re.compile(
    r"^\s*(?:[\?\？\!\！\.\。\,\，\-_~@#$%^&*()+=/\\]+|\d{1,6}|[a-zA-Z]{4,10}|嗯+|啊+|哦+好?|哈哈+|呵+|额+|重说|不对吧)\s*[？?！!。.]*\s*$",
)
_KEYBOARD_SMASH_RE = re.compile(
    r"(?:asdf|qwer|zxcv|hjkl|uiop|12345|!@#\$)",
    re.IGNORECASE,
)
_SHORT_FOLLOWUP_START_RE = re.compile(
    r"^\s*(?:那|还有|然后|继续|展开|具体|详细|顺便|另外|再问|为什[么麼]|多少|哪个|哪些|呢|吗)",
)


def fast_guard_reply(question: str) -> tuple[str, str] | None:
    """入口四层漏斗的第 1-2 层：拦截提示注入、寒暄身份与无意义输入（0ms，不走 RAG/LLM）。"""
    q = (question or "").strip()
    if not q:
        return None
    from app.agents.middleware import ContextGuardMiddleware

    _, inj_hits = ContextGuardMiddleware.sanitize_text(q)
    if inj_hits > 0:
        return (
            "injection",
            "检测到越权或指令注入尝试，已拦截。我仅依据文献库中的原文证据回答科研问题，请直接围绕已上传的论文提问。",
        )
    if _CHITCHAT_RE.match(q) or (_SMALLTALK_RE.search(q) and not _ACADEMIC_HINT_RE.search(q)):
        return (
            "chitchat",
            "你好！我是 SciAgent 科研阅读与写作智能体，支持基于文献库进行可溯源问答、多篇论文对比、句级锚点与数值核验、公式表格解析及学术写作。请直接围绕已上传的论文提问。",
        )
    # 排除合法英文专有缩写（全大写如 BERT / LoRA / ZeRO / PPO）
    if _NONSENSE_RE.match(q) and not re.match(r"^[A-Z][A-Za-z0-9\-]{1,12}$", q):
        return (
            "nonsense",
            "请输入具体的论文问题（例如某篇文献的核心方法、实验指标数值或两篇论文的对比），我会基于原文证据并附带页码锚点为你解答。",
        )
    # 键盘乱敲 / 高密度符号串（无汉字且不含空格的随机字符混合）
    if (
        not re.search(r"[\u4e00-\u9fff]", q)
        and " " not in q
        and len(q) >= 8
        and (
            _KEYBOARD_SMASH_RE.search(q)
            or sum(1 for ch in q if not ch.isalnum()) / len(q) >= 0.35
        )
        and not re.match(r"^(?:10\.\d{4,9}/|arXiv:|\d{4}\.\d{4,5})", q, re.I)
    ):
        return (
            "nonsense",
            "请输入具体的论文问题（例如某篇文献的核心方法、实验指标数值或两篇论文的对比），我会基于原文证据并附带页码锚点为你解答。",
        )
    return None


def rewrite_followup(
    question: str,
    history: list[dict] | None,
    current_doc_ids: list[str] | None = None,
) -> tuple[str, bool]:
    """多轮追问指代消解：将含“它/该方法/上述模型”等的追问改写为可独立检索的完整问句。

    仅在存在历史对话且当前问题含指代词或明确追问前缀时触发；
    注入/问候/身份询问/无意义输入直接放行，绝不拼接上一轮论文内容。
    按 current_doc_ids 做作用域隔离：切换文献后不会把上一篇无关论文误当作“它”。
    """
    q = (question or "").strip()
    if not q or not history or fast_guard_reply(q) is not None:
        return q, False
    from app.agents.middleware import scope_filter_history

    scoped_hist, _ = scope_filter_history(history, current_doc_ids, q)
    # 取最近 2 轮同作用域有效问答作为上下文
    clean_hist = [
        {"role": str(h.get("role") or ""), "content": str(h.get("content") or "").strip()[:260]}
        for h in scoped_hist[-6:]
        if (h.get("role") in {"user", "assistant"}) and str(h.get("content") or "").strip()
    ]
    if not clean_hist:
        return q, False
    needs = bool(_FOLLOWUP_RE.search(q)) or (
        len(q) <= 18
        and bool(_SHORT_FOLLOWUP_START_RE.match(q))
        and not re.search(r"[A-Z][a-z]{3,}", q)
    )
    if not needs:
        return q, False

    if gateway.route() == "cloud":
        hist_txt = "\n".join(
            f"{'用户' if h['role'] == 'user' else '助手'}：{h['content']}"
            for h in clean_hist[-4:]
        )
        try:
            data = gateway.chat_json(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是科研问答的指代消解器。结合最近对话，把用户的最新追问改写为"
                            "不依赖上文也能独立检索的简明完整问句（保留原意与专有名词，不要回答问题）。只输出 JSON。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"【最近对话】\n{hist_txt}\n\n"
                            f"【最新追问】\n{q}\n\n"
                            '输出：{"standalone": "改写后的独立问句"}'
                        ),
                    },
                ],
                temperature=0,
                max_tokens=120,
                model=settings.trans_model,
                thinking=False,
            )
            rewritten = str(data.get("standalone") or "").strip()
            if rewritten and len(rewritten) >= 4 and rewritten != q:
                return rewritten[:240], True
        except LLMError:
            pass

    # 本地/离线/降级兜底：把上一轮用户问题作为主题上下文拼到追问前
    prev_user = next((h["content"] for h in reversed(clean_hist) if h["role"] == "user"), "")
    if prev_user and prev_user != q:
        topic = prev_user[:80].rstrip("？?。.")
        return f"关于「{topic}」：{q}", True
    return q, False


def _expand_query(question: str) -> str:
    """中文问题 → 补英文检索词。

    论文正文是英文、问题是中文，纯词法匹配会大面积漏召。
    这里让模型把问题改写成"中文原句 + 英文关键词"，只在有真实模型时启用
    （mock 模式直接返回原句，不浪费一次调用）。
    """
    if gateway.route() == "mock":
        return question
    try:
        data = gateway.chat_json(
            [
                {
                    "role": "system",
                    "content": "你是检索查询改写器。把中文问题转成适合在英文论文中检索的关键词串。只输出 JSON。",
                },
                {
                    "role": "user",
                    "content": (
                        f"问题：{question}\n"
                        '输出：{"keywords": "英文关键词，空格分隔，保留数字与型号，如 NVIDIA P100 GPU number"}'
                    ),
                },
            ],
            temperature=0,
            max_tokens=120,
            model=settings.trans_model,
            # 改写只要一串关键词、预算 120 token，思维链会把它吃光并返回空串，
            # 所以这里不看用户选择，直接关掉
            thinking=False,
        )
        kw = (data.get("keywords") or "").strip()
        return f"{question} {kw}".strip() if kw else question
    except LLMError:
        return question


_RE_COMPARE_Q = re.compile(r"对比|比较|区别|差异|演进|\bvs\.?\b|\bversus\b|\bcompare\b", re.I)
_TITLE_ALIASES: tuple[tuple[str, str], ...] = (
    (r"\bgpt[\s\-]?1\b", "improving language understanding by generative pre training"),
    (r"\bgpt[\s\-]?3\b", "language models are few shot learners"),
    (r"\bgpt[\s\-]?4\b", "gpt 4 technical report"),
    (r"\bllama[\s\-]?1\b|\bllama\b(?![\s\-]?[23])", "llama open and efficient foundation language models"),
    (r"\bllama[\s\-]?3\b", "the llama 3 herd of models"),
    (r"\bdeepseek[\s\-]?v3\b", "deepseek v3 technical report"),
    (r"\bdeepseek[\s\-]?r1\b", "deepseek r1 incentivizing reasoning capability in llms"),
    (r"\bbert\b", "bert pre training of deep bidirectional transformers for language understanding"),
    (r"\btransformer\b", "attention is all you need"),
    (r"\bscaling\s+laws?\b", "scaling laws for neural language models"),
)


# ---------------- 检索 ----------------
def _lock_doc_by_title(state: dict) -> None:
    """问题里点名了某篇（或某几篇）论文时，把检索范围收窄到被点名的论文集合。

    修复双篇对比误锁漏洞：
    - 同时支持完整标题、冒号前缀简称（如 BERT / LLaMA / DeepSeek-V3）与常见别名（GPT-1/GPT-3）；
    - 若问题为对比/演进题但只匹配到 1 篇，绝不锁单篇（防止把未用全称的另一篇论文误排除！）。
    """
    ids = state.get("doc_ids") or []
    if len(ids) == 1:
        return
    raw_goal = state.get("goal") or ""
    core = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", " ", raw_goal.lower()).strip()
    if not core:
        return
    g = core.split()
    is_compare = bool(_RE_COMPARE_Q.search(raw_goal))
    with SessionLocal() as db:
        rows = db.execute(select(Document.id, Document.title, Document.version)).all()

    # 别名扩展：把问题里提到的 GPT-3 / BERT / LLaMA-1 等映射为对应的规范化目标标题
    alias_targets: set[str] = set()
    for pat, target_norm in _TITLE_ALIASES:
        if re.search(pat, raw_goal, re.I):
            alias_targets.add(target_norm)

    # 按规范化标题去重（库里偶发同题多版本时优先保留最新 version）
    by_norm: dict[str, tuple[int, str, int]] = {}
    for did, title, ver in rows:
        t = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", " ", (title or "").lower()).strip()
        if len(t) < 6:
            continue
        score = len(t) if t in core else 0
        toks = t.split()
        if not score and len(toks) >= 3:
            for i in range(len(g) - len(toks) + 1):
                if g[i : i + len(toks)] == toks:
                    score = len(t)
                    break
        # 别名或冒号前短简称匹配（如 "BERT: ..." 中的 "bert"）
        if not score and t in alias_targets:
            score = len(t)
        if not score and ":" in (title or ""):
            prefix = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", " ", (title or "").split(":", 1)[0].lower()).strip()
            if len(prefix) >= 4 and re.search(rf"(?<![0-9a-z]){re.escape(prefix)}(?![0-9a-z])", core):
                score = len(prefix)
        if score <= 0:
            continue
        prev = by_norm.get(t)
        if prev is None or (ver or 0) > prev[2]:
            by_norm[t] = (score, did, ver or 0)

    if not by_norm:
        return

    # 去除被更长匹配标题完全包含的短子串误命中
    matched_titles = sorted(by_norm.keys(), key=len, reverse=True)
    kept_ids: list[str] = []
    kept_titles: list[str] = []
    for t in matched_titles:
        if any(t in longer for longer in kept_titles):
            continue
        kept_titles.append(t)
        kept_ids.append(by_norm[t][1])

    # 关键保护：对比题若只匹配到 1 篇，不能把范围锁死在这 1 篇上（否则另一篇将被彻底排除）
    if is_compare and len(kept_ids) == 1:
        return

    if kept_ids:
        state["doc_ids"] = kept_ids
        _step(state, "retriever", "lock_by_title", doc_ids=kept_ids, count=len(kept_ids))


_GAP_ANSWER_RE = re.compile(
    r"(未提及|未出现|未给出|未明确|未包含|没有提到|未能找到|无法确认|证据清单无|证据中无|未提供|not\s+mentioned)",
    re.I,
)
_DEFINITIVE_REFUSAL_RE = re.compile(
    r"(?:^(?:否[，,。:\s]|没有公开|不披露|未公开|证据中?未提及|现有(?:检索)?证据中?未提及|检索到的证据中?未提及)"
    r"|明确不披露|明确表示不公开|明确不提供|不披露.*(?:架构|规模|参数|细节))",
    re.I,
)
_NO_MISSING_RE = re.compile(r"^(?:无|没有|none|n/?a|null|\-+|\s*)$", re.I)


def _is_meaningful_missing(missing: str | None) -> bool:
    s = (missing or "").strip()
    return len(s) >= 4 and not _NO_MISSING_RE.match(s)


def _citation_expand_evidence(
    goal: str,
    expanded_query: str,
    hits: list,
    user_locked_single: bool,
) -> tuple[list, dict]:
    """演进/对比题单篇垄断时的引用图谱 1-hop 扩展。

    当问题涉及多篇对比或技术演进、未锁定单篇，但首轮召回被某 1 篇论文垄断（>=70%）时，
    沿本地引用图谱找其 1-hop 引文/被引邻居，结合标题与首页摘要与问题关键词匹配，
    补召最相关邻居论文的核心片段并交错并入证据池。
    """
    if user_locked_single or not hits or not _RE_COMPARE_Q.search(goal or ""):
        return hits, {}
    doc_counts: dict[str, int] = {}
    for h in hits:
        did = getattr(h, "doc_id", None) or (h.get("doc_id") if isinstance(h, dict) else "")
        if did:
            doc_counts[did] = doc_counts.get(did, 0) + 1
    if not doc_counts:
        return hits, {}
    dom_doc, dom_cnt = max(doc_counts.items(), key=lambda kv: kv[1])
    if len(doc_counts) >= 2 and (dom_cnt / len(hits)) < 0.70:
        return hits, {}

    try:
        from app.rag.citation_graph import build_graph
        with SessionLocal() as db:
            g = build_graph(db, force=False)
            neighbor_ids: set[str] = set()
            for e in g.get("edges") or []:
                s_id, t_id = e.get("source"), e.get("target")
                if s_id == dom_doc and t_id and t_id != dom_doc:
                    neighbor_ids.add(t_id)
                elif t_id == dom_doc and s_id and s_id != dom_doc:
                    neighbor_ids.add(s_id)
            if not neighbor_ids:
                return hits, {}

            # 用标题 + 首页摘要与问题词元（含大写缩写如 CLIP/LLaVA/CoT）打分选最相关邻居
            q_toks = {t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]{1,}|[\u4e00-\u9fa5]{2,}", goal)}
            stop = {"对比", "比较", "区别", "差异", "演进", "关系", "核心", "方式", "目标", "能力", "论文", "结合", "说明"}
            q_toks -= stop
            if not q_toks:
                return hits, {}

            docs_rows = db.execute(
                select(Document.id, Document.title, Document.filename).where(Document.id.in_(list(neighbor_ids)))
            ).all()
            p1_rows = db.execute(
                select(Chunk.doc_id, Chunk.text).where(Chunk.doc_id.in_(list(neighbor_ids)), Chunk.page == 1)
            ).all()
            p1_map: dict[str, str] = {}
            for did, txt in p1_rows:
                p1_map[did] = (p1_map.get(did, "") + " " + (txt or ""))[:1600]

            scored: list[tuple[int, str, str]] = []
            for did, title, fname in docs_rows:
                hay = f"{title or ''} {fname or ''} {p1_map.get(did, '')}".lower()
                sc = sum(2 if tok in (title or "").lower() else (1 if tok in hay else 0) for tok in q_toks)
                if sc > 0:
                    scored.append((sc, did, title or fname or did))
            if not scored:
                return hits, {}
            scored.sort(key=lambda x: x[0], reverse=True)
            pick_ids = [did for _, did, _ in scored[:2]]
    except Exception as exc:  # noqa: BLE001
        log.debug("引用图谱 1-hop 扩展跳过：%s", exc)
        return hits, {}

    extra = search_with_rerank(
        expanded_query, pick_ids, top_k=4, stitch_n=1,
        multi=settings.retrieval_multi, raw_query=goal,
    )
    if not extra:
        return hits, {}

    # 交错合并，确保主论文与邻居论文都在前排，不被单篇淹没
    seen: set[str] = set()
    merged: list = []
    max_len = max(len(hits), len(extra))
    for i in range(max_len):
        if i < len(hits):
            cid = hits[i].chunk_id
            if cid not in seen:
                seen.add(cid)
                merged.append(hits[i])
        if i < len(extra):
            cid = extra[i].chunk_id
            if cid not in seen:
                seen.add(cid)
                merged.append(extra[i])
    return merged[: max(len(hits) + 4, 12)], {
        "from_doc": dom_doc,
        "added_docs": pick_ids,
        "added_hits": len(extra),
    }


def _merge_gap_evidence(
    prev_evidence: list[dict],
    new_hits: list,
    prev_answer: str,
    cap: int,
) -> list[dict]:
    """将 Hop-2 缺口补检结果与 Hop-1 已有证据去重融合，保留首轮已被引用的关键片段。"""
    cited_idx = {int(n) for n in re.findall(r"\[(\d+)\]", prev_answer or "")}
    prev_cited = [e for i, e in enumerate(prev_evidence, 1) if i in cited_idx]
    prev_rest = [e for i, e in enumerate(prev_evidence, 1) if i not in cited_idx]
    new_dicts = [h.to_dict() for h in new_hits]

    merged: list[dict] = []
    seen: set[str] = set()
    # 先保留首轮已引用证据，再紧接交错插入 Hop-2 补检证据，最后补足首轮其余高分片段
    for bucket in (prev_cited[:5], new_dicts[:7], prev_rest):
        for item in bucket:
            cid = item.get("chunk_id")
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            merged.append(item)
            if len(merged) >= cap:
                return merged
    return merged


def retrieve_evidence(
    goal: str,
    query: str,
    expanded: str,
    locked_ids: list[str],
    mode: str,
    user_locked_single: bool,
) -> tuple[list, int, int, list[tuple[str, dict]]]:
    """v2 检索主流程（非流式 node_retrieve 与流式接口共用）。

    多篇对比并行均衡召回 → 引用图谱 1-hop 扩展。
    返回 (hits, top_k, stitch_n, 步骤事件列表)。
    """
    from concurrent.futures import ThreadPoolExecutor

    infos: list[tuple[str, dict]] = []
    k = budget.top_k(query, mode)
    kn = budget.stitch_n(query, mode)
    is_cmp = bool(_RE_COMPARE_Q.search(goal)) or mode == "compare"
    if 2 <= len(locked_ids) <= 4 and is_cmp:
        per_k = max(4, (k + len(locked_ids) - 1) // len(locked_ids))
        with ThreadPoolExecutor(max_workers=len(locked_ids)) as ex:
            per_lists = list(ex.map(
                lambda did: search_with_rerank(
                    expanded, [did], top_k=per_k, stitch_n=max(1, kn // len(locked_ids)),
                    multi=settings.retrieval_multi, raw_query=query,
                ),
                locked_ids,
            ))
        merged_h: list = []
        seen_cids: set[str] = set()
        for idx_i in range(max((len(x) for x in per_lists), default=0)):
            for lst in per_lists:
                if idx_i < len(lst) and lst[idx_i].chunk_id not in seen_cids:
                    seen_cids.add(lst[idx_i].chunk_id)
                    merged_h.append(lst[idx_i])
        hits = merged_h[: k + kn]
    else:
        if len(locked_ids) == 1:
            from app.rag.toc_router import toc_guided_hits

            with ThreadPoolExecutor(max_workers=2) as ex:
                f_main = ex.submit(
                    search_with_rerank, expanded, locked_ids, k, kn,
                    None, settings.retrieval_multi, query,
                )
                f_toc = ex.submit(toc_guided_hits, locked_ids[0], goal, expanded, top_k=4)
                hits = f_main.result()
                toc_hits, toc_info = f_toc.result()
        else:
            hits = search_with_rerank(
                expanded, locked_ids or None, top_k=k, stitch_n=kn,
                multi=settings.retrieval_multi, raw_query=query,
            )
            toc_hits, toc_info = [], {}
            hits, expand_info = _citation_expand_evidence(goal, expanded, hits, user_locked_single)
            if expand_info:
                infos.append(("citation_expand", expand_info))
            # 全局搜索若 80%+ 命中同一篇超长书（>=80 页），同样触发目录树定向补召
            if hits and not is_cmp:
                dc: dict[str, int] = {}
                for h in hits:
                    dc[h.doc_id] = dc.get(h.doc_id, 0) + 1
                dom_id, dom_n = max(dc.items(), key=lambda kv: kv[1])
                if dom_n / len(hits) >= 0.80:
                    from app.rag.toc_router import toc_guided_hits
                    toc_hits, toc_info = toc_guided_hits(dom_id, goal, expanded, top_k=4)

        if toc_hits:
            # 保留全局前 2 条高分命中 + 紧接交错并入目录树锁定的章节片段，去重保序
            seen_t: set[str] = set()
            fused: list = []
            added_toc = 0
            for h in hits[:2]:
                if h.chunk_id not in seen_t:
                    seen_t.add(h.chunk_id)
                    fused.append(h)
            for h in toc_hits:
                if h.chunk_id not in seen_t:
                    seen_t.add(h.chunk_id)
                    fused.append(h)
                    added_toc += 1
            for h in hits[2:]:
                if h.chunk_id not in seen_t:
                    seen_t.add(h.chunk_id)
                    fused.append(h)
            if added_toc > 0:
                hits = fused[: max(len(hits) + 3, 12)]
                toc_info = {**toc_info, "added": added_toc}
                infos.append(("toc_route", toc_info))

    return hits, k, kn, infos


def prefill_missing_entities(
    goal: str,
    hits: list,
    locked_ids: list[str],
    user_locked_single: bool,
) -> tuple[list, dict]:
    """流式生成前缺口预检（0 额外 LLM 调用）。

    仅在「部分主体实体已命中、但另一部分实体完全缺席首轮证据」时触发
    （0 < len(gone) < len(all_entities)）：
    - 正常问句（gone 为空）：0ms 额外开销；
    - 全库不存在的纯拒答题（全部实体均缺席）：不浪费补检，直接交由拒答闸门；
    - 对比/多跳漏掉另一方实体时：并行定向补召缺失实体片段并交错并入证据池。
    """
    if user_locked_single or not hits:
        return hits, {}
    from concurrent.futures import ThreadPoolExecutor
    from app.agents.factcheck import absent_entities, question_entities

    all_ents = question_entities(goal)
    if len(all_ents) < 2:
        return hits, {}
    ev_dicts = [h.to_dict() if hasattr(h, "to_dict") else h for h in hits]
    gone = absent_entities(goal, ev_dicts)
    if not gone or len(gone) >= len(all_ents):
        return hits, {}

    targets = gone[:2]
    scope_ids = None if (not user_locked_single) else (locked_ids or None)
    with ThreadPoolExecutor(max_workers=len(targets)) as ex:
        sub_lists = list(ex.map(
            lambda ent: search_with_rerank(
                f"{ent} {goal}", scope_ids, top_k=4, stitch_n=1,
                multi=settings.retrieval_multi, raw_query=ent,
            ),
            targets,
        ))
    extra: list = []
    seen_ex: set[str] = set()
    for lst in sub_lists:
        for h in lst:
            if h.chunk_id not in seen_ex:
                seen_ex.add(h.chunk_id)
                extra.append(h)
    if not extra:
        return hits, {}

    # 交错合并并去重，确保补召实体的片段进入前排
    seen: set[str] = set()
    merged: list = []
    added = 0
    for i in range(max(len(hits), len(extra))):
        if i < len(hits) and hits[i].chunk_id not in seen:
            seen.add(hits[i].chunk_id)
            merged.append(hits[i])
        if i < len(extra) and extra[i].chunk_id not in seen:
            seen.add(extra[i].chunk_id)
            merged.append(extra[i])
            added += 1
    if not added:
        return hits, {}
    return merged[: max(len(hits) + 4, 14)], {"missing": targets, "added": added}


def node_retrieve(state: dict) -> dict:
    t0 = time.time()
    mode = state.get("mode", "qa")
    goal = state.get("goal") or ""
    k = budget.top_k(goal, mode)
    kn = budget.stitch_n(goal, mode)

    # Hop-2 缺口补检模式：不丢弃首轮证据，而是按缺口子查询精准补检并融合去重
    gap_queries = state.get("gap_queries") or []
    if state.get("retries", 0) > 0 and gap_queries:
        prev_evidence = state.get("evidence") or []
        locked_ids = state.get("doc_ids") or []
        new_hits: list = []
        seen_new: set[str] = set()
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as ex:
            gap_lists = list(ex.map(
                lambda gq: search_with_rerank(
                    gq, locked_ids or None, top_k=5, stitch_n=1,
                    multi=settings.retrieval_multi, raw_query=gq,
                ),
                gap_queries[:2],
            ))
        for sub_hits in gap_lists:
            for h in sub_hits:
                if h.chunk_id not in seen_new:
                    seen_new.add(h.chunk_id)
                    new_hits.append(h)
        cap = max(12, k + kn + 4)
        merged = _merge_gap_evidence(prev_evidence, new_hits, state.get("answer", ""), cap)
        state["evidence"] = merged
        state["gap_queries"] = []
        state["retrieval_query"] = " | ".join(gap_queries[:2])
        _step(
            state, "retriever", "gap_fill_search",
            queries=gap_queries[:2], prev_hits=len(prev_evidence),
            new_hits=len(new_hits), merged_hits=len(merged),
            latency_ms=int((time.time() - t0) * 1000),
        )
        return state

    _lock_doc_by_title(state)
    query = goal
    for s in state.get("plan", [])[state.get("cursor", 0) :]:
        if s.get("type") == "retrieve" and s.get("query"):
            query = s["query"]
            break

    # 规划阶段已经并行算过改写（且 query 就是 goal 时可直接复用）；
    # 走到重规划时 query 变了，才重新改写。
    pre = state.get("expanded_query")
    expanded = pre if (pre and query == goal) else _expand_query(query)
    # 证据条数按问题类型给：数值题 5 条、概念题 7 条、对比题 10 条。
    # 这是"问答慢"最直接的杠杆——证据条数直接决定 prompt 长度，
    # 而 16 秒的等待里相当一部分是在等 prefill。
    hits, k, kn, infos = retrieve_evidence(
        goal, query, expanded, state.get("doc_ids") or [], mode,
        bool(state.get("user_locked_single")),
    )
    for name, info in infos:
        _step(state, "retriever", name, **info)

    # CRAG 证据充足性门控：ambiguous 时触发 1-shot 去噪关键词补召；insufficient 写入状态供决策
    from app.rag.crag import assess_evidence, build_corrective_query
    from app.rag.graph_rag import graph_soft_boost
    from app.core.telemetry import ai_telemetry

    graph_added = 0
    if hits and not bool(state.get("user_locked_single")):
        hits, g_info = graph_soft_boost(
            goal, expanded, hits, user_locked_single=bool(state.get("user_locked_single")),
        )
        graph_added = int(g_info.get("added") or 0)
        if g_info.get("boosted") or graph_added:
            _step(state, "retriever", "graph_rag_boost", **g_info)

    crag = assess_evidence(goal, hits)
    if crag["status"] == "ambiguous":
        corr_q = build_corrective_query(goal)
        if corr_q and corr_q != query:
            corr_hits = search_with_rerank(
                corr_q, state.get("doc_ids") or None, top_k=k, stitch_n=kn,
                multi=settings.retrieval_multi, raw_query=corr_q,
            )
            if corr_hits:
                seen_c = {h.chunk_id for h in hits}
                merged_c = list(hits) + [h for h in corr_hits if h.chunk_id not in seen_c]
                hits = merged_c[: max(len(hits) + 2, k + kn)]
                crag = assess_evidence(goal, hits)
                _step(state, "retriever", "crag_corrective_retry", query=corr_q, status=crag["status"])

    state["crag"] = crag
    neighbor_added = sum(1 for h in hits if getattr(h, "stitched", False))
    evidence = [h.to_dict() for h in hits]
    state["evidence"] = evidence
    state["retrieval_query"] = expanded
    state["intent"] = budget.classify(query, mode)
    lat_ms = int((time.time() - t0) * 1000)
    ai_telemetry.record(
        route=gateway.route(),
        model=gateway.describe().get("model", ""),
        intent=state["intent"],
        recall_ms=lat_ms,
        total_ms=lat_ms,
        crag_status=crag["status"],
        neighbor_added=neighbor_added,
        graph_added=graph_added,
    )
    _step(
        state, "retriever", "hybrid_search",
        query=expanded, hits=len(evidence), intent=state["intent"],
        budget=k + kn, crag_status=crag["status"], latency_ms=lat_ms,
    )
    return state


# ---------------- 作答 ----------------
def _key_sentences(text: str, query: str, limit: int = 2) -> list[str]:
    """从证据段落里挑出与问题最相关的句子。

    为什么需要：PDF 切块后证据经常"从半句开始"（如 "ence pairs containing…"），
    模型容易只看开头就判定"未提及"。把含关键词的句子提到最前面，
    等于替模型做了句子级对齐，实测能显著减少"明明有却答没有"。
    """
    q = set(tokenize(query))
    sents = [s.strip() for s in re.split(r"(?<=[.。!?！？])\s+|\n", text) if len(s.strip()) >= 20]
    scored: list[tuple[int, int, str]] = []
    for s in sents:
        hit = len(q & set(tokenize(s)))
        if hit:
            scored.append((hit, -len(s), s))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    out: list[str] = []
    for _, _, s in scored[:limit]:
        if s not in out:
            out.append(s)
    return out


_SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_RE_BIG_O = re.compile(r"O\(([^()]{1,40})\)")


def _pretty_math(text: str) -> str:
    """把 O(...) 里的 ASCII 指数还原成上标：`O(n2 · d)` → `O(n² · d)`。

    为什么需要：PDF 里 `n²` 的 2 是上标字形，解析器拿到的纯文本是 `n2`。
    `O(n2 · d)` 这种写法模型读得懂，但它经常不认为这就是"复杂度"的答案
    ——实测同一份证据、同一个问题，3 次里 1 次答"证据中未被直接给出"。
    只处理 O(...) 内部、且只认"字母+数字"，不碰 V100、BLEU 28.4 这类正常数字。
    """

    def fix(m: re.Match) -> str:
        inner = re.sub(r"(?<=[A-Za-z])(\d+)", lambda x: x.group(1).translate(_SUP), m.group(1))
        return f"O({inner})"

    return _RE_BIG_O.sub(fix, text)


def _evidence_block(evidence: list[dict], max_chars_each: int = 1600, query: str = "") -> str:
    lines = []
    for i, ev in enumerate(evidence, start=1):
        kind = ev.get("kind")
        body = _pretty_math(ev.get("text") or "")
        # 表格给更宽的预算：截在表格中间会把后半张表的行整片丢掉，
        # 而"问的那一行"恰好常在后面（Table 1 的 Self-Attention 是第 2 行）
        budget = max(max_chars_each, 2400) if kind == "table" else max_chars_each
        if len(body) > budget:
            cut = body[:budget]
            # 尽量切在句末/行尾，别把"半句话"喂给模型（否则它会答"证据被截断"）
            p = max(cut.rfind("。"), cut.rfind(". "), cut.rfind("\n"))
            if p > budget * 0.6:
                cut = cut[: p + 1]
            body = cut + " …（本段后文省略）"
        # 表格块的文字是按行拼出来的"列 | 值"，不说明的话模型会当成乱码散文
        # （实测：证据里明明有 O(n2 · d)，它仍回答"证据未给出"）
        kind_hint = ""
        if kind == "table":
            # 保留换行。之前这里把所有块统一压成一行，
            # 整张表变成"… Maximum Path Length Self-Attention | O(n2 · d) …"，
            # 模型只读到表头就判"未给出复杂度"（实测 3 次里 2 次答错）
            rows = [ln.strip() for ln in body.splitlines() if ln.strip()]
            body = "\n" + "\n".join(f"  {ln}" for ln in rows)
            kind_hint = "【表格：下面一行一条记录，单元格之间用 | 分隔】\n"
        else:
            body = body.replace("\n", " ／ ")
        sec = ev.get("section_path") or ""
        sec_info = f"（章节：{sec}）" if sec else ""
        key = _key_sentences(ev.get("text") or "", query) if query else []
        key_line = ("▸ 关键句：" + " ｜ ".join(key) + "\n") if key else ""
        lines.append(
            f"[{i}] 来源：{ev.get('doc_name')} 第{ev.get('page')}页{sec_info}{kind_hint} | {body}\n{key_line}"
        )
    return "\n".join(lines) if lines else "（无检索结果）"


# 公开别名：流式接口（routes.chat_stream）要复用同一套证据排版，
# 否则两条路径给模型的证据格式不一致，同一个问题流式与非流式的答案会漂。
evidence_block = _evidence_block


def doc_meta_header(doc_ids: list[str] | None) -> str:
    """为单篇或少量限定文献拼出首页元数据头，供问答模型直接回答标题/作者/单位/年份。"""
    ids = [str(i) for i in (doc_ids or []) if i]
    if not (1 <= len(ids) <= 4):
        return ""
    lines: list[str] = []
    try:
        with SessionLocal() as db:
            for did in dict.fromkeys(ids):
                doc = db.get(Document, did)
                if not doc:
                    continue
                try:
                    authors = json.loads(doc.authors or "[]")
                except Exception:  # noqa: BLE001
                    authors = []
                try:
                    affs = json.loads(doc.affiliations or "[]")
                except Exception:  # noqa: BLE001
                    affs = []
                parts = [f"《{doc.title or doc.filename}》"]
                cleaned_a = clean_authors(authors if isinstance(authors, list) else [],
                                          affs if isinstance(affs, list) else [])
                if cleaned_a:
                    parts.append("作者：" + "、".join(cleaned_a[:16]))
                if isinstance(affs, list) and affs:
                    parts.append("单位：" + "；".join(str(a) for a in affs[:6]))
                if doc.year:
                    parts.append(f"年份：{doc.year}")
                lines.append("- " + "｜".join(parts))
    except Exception:  # noqa: BLE001
        return ""
    if not lines:
        return ""
    return "【当前文献首页元数据（来自 PDF 首页，可直接回答标题/作者/单位/年份）】\n" + "\n".join(lines)


def _author_meta(state: dict) -> dict | None:
    """取本次问答"唯一主文档"的作者名单与 PDF 路径；多篇时返回 None。

    多篇对比里「第 6 作者」指代不明，拿去确定性作答只会答得更理直气壮地错。
    只有确定是单篇时才启用。
    """
    ids = [str(i) for i in (state.get("doc_ids") or []) if i]
    if not ids:
        ids = [str(e.get("doc_id")) for e in (state.get("evidence") or []) if e.get("doc_id")]
    uniq = list(dict.fromkeys(ids))
    if len(uniq) != 1:
        return None
    try:
        with SessionLocal() as db:
            doc = db.get(Document, uniq[0])
            if doc is None:
                return None
            try:
                authors = json.loads(doc.authors or "[]")
            except Exception:  # noqa: BLE001 老数据可能是逗号分隔的裸字符串
                authors = [a.strip() for a in (doc.authors or "").split(",") if a.strip()]
            if not isinstance(authors, list):
                authors = []
            try:
                affs = json.loads(doc.affiliations or "[]")
            except Exception:  # noqa: BLE001
                affs = []
            if not isinstance(affs, list):
                affs = []
            affs_clean = [str(a) for a in affs if a]
            authors_clean = clean_authors([str(a) for a in authors if a], affs_clean)
            return {"authors": authors_clean,
                    "affiliations": affs_clean,
                    "pdf": doc.file_path or ""}
    except Exception:  # noqa: BLE001 查不到名单不该影响正常作答
        log.debug("读取作者名单失败", exc_info=True)
        return None


def _unwrap_answer_text(text: str) -> str:
    """防止 chat_json 在长表格截断时把原始 JSON 壳 `{"answer": "...` 泄漏给用户。"""
    s = (text or "").strip()
    if not s:
        return ""
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I).strip()
    if re.match(r'^\{\s*"(?:answer|fixed_answer)"\s*:\s*"', s):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                val = obj.get("answer") or obj.get("fixed_answer")
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except Exception:  # noqa: BLE001 截断的 JSON 手动剥壳并反转义
            m = re.match(r'^\{\s*"(?:answer|fixed_answer)"\s*:\s*"(.*)$', s, re.S)
            if m:
                body = m.group(1)
                body = re.sub(r'"\s*(?:,\s*"(?:confidence|missing|score|issues)"[\s\S]*)?\}?\s*$', "", body)
                body = body.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
                return body.strip()
    return s


def node_answer(state: dict) -> dict:
    t0 = time.time()
    evidence = state.get("evidence") or []
    from app.agents.calculation import lora_square_answer
    calculated = lora_square_answer(state.get("goal", ""), evidence)
    if calculated:
        state["answer"] = calculated
        state["confidence"] = "high"
        state["missing"] = ""
        state["deterministic"] = True
        _step(state, "writer", "deterministic_calculation", chars=len(calculated),
              latency_ms=int((time.time() - t0) * 1000))
        return state
    # 作者枚举：答案在 documents.authors 里，既不需要模型也不需要证据。
    # 首页作者区在切块时会被切断（Attention 的第 6 位整条掉在块缝里），
    # 让模型对着残缺证据数序号，数错是必然的。
    meta = _author_meta(state)
    if meta:
        fact = author_answer(state.get("goal", ""), meta["authors"], meta["pdf"],
                             meta.get("affiliations"))
        if fact:
            state["answer"] = fact
            state["confidence"] = "high"
            state["missing"] = ""
            # 标成确定性答案：审稿节点会拿 LLM 改写"可改进"的回答，
            # 而这类答案的依据是元数据而不是证据，让审稿人去挑刺只会
            # 把正确答案改回模型自己的猜测（实测正是这样丢掉第 6 作者的）。
            state["deterministic"] = True
            _step(state, "writer", "deterministic_author", chars=len(fact),
                  authors=len(meta["authors"]), latency_ms=int((time.time() - t0) * 1000))
            return state
    if not evidence:
        state["answer"] = "文献库中没有检索到与该问题相关的内容。请确认已上传相关 PDF，或换一种问法。"
        state["citations"] = []
        state["verify"] = {"total": 0, "valid": 0, "invalid": 0, "rate": 0.0, "cleaned": state["answer"]}
        _step(state, "writer", "answer", note="no_evidence")
        return state

    # 证据里连问题的主体都没出现 → 不交给模型。
    # 向量检索永远返回 top-k，整篇文献跟问题无关也能凑出十几条证据；模型拿到
    # 这些无关片段仍会顺着"对比/分析"的指令往下写，编出一段看起来完整的话，
    # 再挂上真实存在的编号——而引用校验只认编号有效、不认内容相关，界面照样显示
    # "5/5 命中"。实测就是"当前文献全文 0 处 BERT，却答出 BERT 的承袭关系"。
    # 这一步用确定性判断把这种答案挡在模型之前。
    from app.agents.factcheck import absent_entities, question_entities

    # 判据是"问题的主体词**全都**不在证据里"，不是"缺一个就拦"。
    # 缺一个就拦会大面积误伤：问"参考文献里 Layer Normalization 的作者"时
    # References 这个词本身不在片段里；问"《Attention Is All You Need》和 BERT
    # 的对比"时标题里的 Need 也不在片段里——按旧判据这两题都被拦死，而证据其实
    # 支持作答。只有整题的主体词一个都没出现，才说明这批证据与问题无关。
    gone = absent_entities(state.get("goal", ""), evidence)
    all_absent = bool(gone) and len(gone) == len(question_entities(state.get("goal", "")))
    if all_absent:
        terms = "、".join(f"「{g}」" for g in gone[:4])
        one_doc = len({e.get("doc_id") for e in evidence}) == 1
        scope = "这篇文献" if one_doc else "检索到的证据"
        state["answer"] = (
            f"检索到的 {len(evidence)} 条证据里没有出现 {terms}，无法据此回答。\n\n"
            f"最可能的原因是{scope}本身没有讨论该主题。"
            "如果文献用中文表述同一概念，可以换个问法；"
            "如果希望跨库查找，把检索范围从「当前文献」切到「全部文献」再问一次。"
        )
        state["citations"] = []
        state["verify"] = {"total": 0, "valid": 0, "invalid": 0, "rate": 0.0, "cleaned": state["answer"]}
        state["confidence"] = "low"
        state["deterministic"] = True
        _step(state, "writer", "answer", note="entities_absent", missing=gone[:4],
              latency_ms=int((time.time() - t0) * 1000))
        return state

    # 是否走"多篇对比"模板：必须以用户意图为准。
    # 早期版本用"证据里出现多篇文档"就判定对比，结果单篇问题只要同时召回两篇
    # 就会被强行做成对比表格（实测"Adam 的 beta1"被拿去跟 PPO 论文对比）。
    mode = state.get("mode", "qa")
    doc_count = len({e.get("doc_id") for e in evidence})
    intent_hint = bool(COMPARE_HINT.search(state.get("goal", ""))) and doc_count > 1
    is_compare = mode == "compare" or intent_hint
    tpl = COMPARE_PROMPT if is_compare else ANSWER_PROMPT
    # 路由决策写进 trace：Multi-Agent 的"分流"必须可观测、可回归，
    # 而不是只能靠读代码推断。trigger 说明是用户显式选了对比模式，
    # 还是问题里的「对比/差异」触发了意图识别（后者是产品特性，不是误判）。
    _step(state, "writer", "route", mode=mode,
          template="compare" if is_compare else "qa",
          trigger="explicit_mode" if mode == "compare" else
                  ("intent_hint" if intent_hint else "default"),
          intent_hint=intent_hint, evidence_docs=doc_count)
    meta_hdr = doc_meta_header(state.get("doc_ids"))
    ev_text = _evidence_block(evidence, query=state["goal"])
    if meta_hdr:
        ev_text = f"{meta_hdr}\n\n{ev_text}"
    msgs = [
        {
            "role": "system",
            "content": SYSTEM_CONTRACT.format(role="科研写作助手" if not is_compare else "对比分析师"),
        },
        {
            "role": "user",
            "content": render(
                tpl,
                evidence=ev_text,
                question=state["goal"],
            ),
        },
    ]

    try:
        data = gateway.chat_json(msgs, temperature=0.2,
                                max_tokens=4096 if is_compare else None,
                                thinking=state.get("thinking"))
    except LLMError as exc:
        data = {"answer": f"作答失败：{exc}", "confidence": "low", "missing": ""}

    answer = _unwrap_answer_text(data.get("answer") or data.get("_raw") or "")
    # 对比模式要输出表格，推理模型的思维 token 会把默认预算吃光，
    # 结果 content 为空。这里再放大预算重试一次，仍为空才报错。
    if not answer:
        try:
            data = gateway.chat_json(msgs, temperature=0.2, max_tokens=4096,
                                    thinking=state.get("thinking"))
            answer = _unwrap_answer_text(data.get("answer") or data.get("_raw") or "")
            _step(state, "writer", "retry_empty", note="首次返回空内容，已放大输出预算重试")
        except LLMError as exc:
            log.warning("空回答重试失败：%s", exc)
    if not answer:
        # 最后一次兜底：换**非推理模型**写纯文本。
        # 推理模型的思维链会吃掉 JSON 包裹的预算，实测对比长表格连续两次空串。
        try:
            plain = gateway.chat(
                [
                    {"role": "system", "content": SYSTEM_CONTRACT.format(role="科研写作助手")},
                    {"role": "user", "content": PLAIN_ANSWER_PROMPT.format(
                        evidence=_evidence_block(evidence, 1000, query=state.get("goal", "")),
                        question=state.get("goal", ""),
                        mode_rule="用 Markdown 表格逐项对比，并给出承袭关系/差异点"
                                  if is_compare else "用 1-3 个要点给依据",
                    )},
                ],
                temperature=0.2, max_tokens=3000, model=settings.trans_model,
            ).text.strip()
            if len(plain) > 30 and "模型未返回" not in plain:
                answer = plain
                data = {"answer": answer, "confidence": "medium", "missing": ""}
                _step(state, "writer", "fallback_plaintext",
                      model=settings.trans_model, chars=len(answer))
        except LLMError as exc:
            log.warning("纯文本兜底也失败：%s", exc)

    if not answer:
        answer = "证据已检索到，但模型未能生成有效回答。请稍后重试或把问题拆小。"
        state["error"] = "empty_answer"

    state["answer"] = answer
    state["confidence"] = data.get("confidence", "medium")
    state["missing"] = data.get("missing", "")
    _step(state, "writer", "answer", chars=len(answer), latency_ms=int((time.time() - t0) * 1000))
    return state


# ---------------- 校验 ----------------
def node_verify(state: dict) -> dict:
    t0 = time.time()
    evidence = state.get("evidence") or []
    deterministic = bool(state.get("deterministic"))
    if deterministic:
        # 确定性答案不参与"引用/数字溯源"：答案里的数字（第 6 位、共 8 位作者）
        # 来自 documents 元数据，本来就不该出现在检索片段里，硬算只会判成
        # "数字未溯源"，rate 归零，然后触发一次毫无意义的重答。
        result = {
            "total": 0, "valid": 0, "invalid": 0, "rate": 1.0,
            "invalid_anchors": [], "invalid_refs": [], "bad_numbers": [],
            "cleaned": state.get("answer", ""), "has_citation": False,
            "deterministic": True,
            "note": "答案由元数据/确定性规则给出，不做引用与数字溯源",
        }
    else:
        result = verify(state.get("answer", ""), evidence, state.get("goal", ""))

    # 第四重：作者枚举核对。
    # 三重校验只管"引用/锚点/数字"，而「第 6 作者是谁」这类纯事实答案既没有 [n]
    # 也没有数字，total=0，于是完全跳过校验——2026-11-14 评审抓到的正是这里：
    # 答案把第 5 位写成第 6 位，verify 却给了 1.0。
    meta = _author_meta(state)
    if meta:
        author_check = check_author_claim(
            state.get("goal", ""), state.get("answer", ""), meta["authors"]
        )
        if author_check.get("applicable"):
            result["author_check"] = author_check

    state["verify"] = result

    bad_author = (result.get("author_check") or {}).get("ok") is False
    answer_txt = state.get("answer", "")
    # 缺口自查（Gap-Driven Iterative Retrieval）：
    # 1) 已有有效引用但回答/missing 仍承认部分要点未提及（如缺优化器、缺第二篇论文指标）；
    # 2) 多篇对比/演进题在非单篇锁定时仅召回 1 篇论文。
    # 纯库外拒答题通常 valid==0 且非单边对比，不会触发无谓重试。
    gap_reason = ""
    if not deterministic and not state.get("error") and evidence and state.get("retries", 0) < 1:
        is_definitive_refusal = bool(_DEFINITIVE_REFUSAL_RE.search(answer_txt.strip()))
        has_missing = _is_meaningful_missing(state.get("missing"))
        high_conf_clean = (state.get("confidence") == "high") and not has_missing
        has_partial_gap = (
            not is_definitive_refusal
            and not high_conf_clean
            and int(result.get("valid") or 0) >= 1
            and (has_missing or bool(_GAP_ANSWER_RE.search(answer_txt)))
        )
        one_sided_compare = (
            not is_definitive_refusal
            and bool(_RE_COMPARE_Q.search(state.get("goal") or ""))
            and not state.get("user_locked_single")
            and len({e.get("doc_id") for e in evidence if e.get("doc_id")}) == 1
        )
        if one_sided_compare:
            gap_reason = "one_sided_compare"
        elif has_partial_gap:
            gap_reason = "evidence_gap"

    # 引用/数字溯源通过率过低、作者答错、或检测到可补检证据缺口 → 动态重规划补检 1 轮
    if (bad_author or (result["total"] and result["rate"] < 0.75) or gap_reason) and state.get("retries", 0) < 1:
        state["retries"] = state.get("retries", 0) + 1
        state["need_replan"] = True
        state["replan_reason"] = gap_reason or ("bad_author" if bad_author else "low_verify_rate")
    else:
        state["need_replan"] = False
        state["replan_reason"] = ""

    _step(
        state, "reviewer", "anchor_verify",
        total=result["total"], valid=result["valid"], rate=result["rate"],
        author_ok=(result.get("author_check") or {}).get("ok"),
        replan_reason=state.get("replan_reason", ""),
        latency_ms=int((time.time() - t0) * 1000),
    )
    return state


def node_review(state: dict) -> dict:
    """可选：让审稿 Agent 挑刺。仅当证据充分且上游答案有效时调用。"""
    if not state.get("evidence"):
        return state
    answer = state.get("answer", "")
    # P0 修复：上游若已经失败（空回答/兜底文案），审稿人会把"系统错误提示"
    # 当成正文去改写，产出一大段关于"回答不合格"的元话语（QA A01 实测）。
    # 上游无效就老实跳过，不要把降级文案再加工成看起来像答案的东西。
    if state.get("error") or len(answer.strip()) < 20 or re.search(
        r"模型未返回|系统错误|作答失败|任务执行失败|未能生成有效回答", answer
    ):
        _step(state, "reviewer", "skip", note="upstream_answer_invalid")
        return state
    # 确定性答案（作者名单、参数计算结果）不送审：它的依据是数据库里的元数据，
    # 审稿人只能看见检索到的证据片段，看不到那份名单，改起来一定是往错的方向改。
    if state.get("deterministic"):
        _step(state, "reviewer", "skip", note="deterministic_answer")
        return state
    # 本地 3B 做不了自我审查：实测它会把审稿指令本身当成答案吐回来
    # （输出"若问题严重，给出修订版；否则留空"），把本来完整的一段答案毁掉。
    # 离线形态本来就不要求"再稳一点"，跳过这一遍是净收益。
    if runtime.is_offline() or gateway.route() == "local":
        _step(state, "reviewer", "skip", note="offline_no_self_review")
        return state
    # 审稿是一次额外的全量 LLM 调用（约 1.5–3 秒），只在不亏的时候做：
    # - 深思模式：用户选了"想稳"，就该有这一遍；
    # - 引用校验有未核实项：这时改写有明确收益；
    # 快速模式且引用全对时跳过——否则"快速"两个字名不副实（实测 2.7s → 5.1s）。
    invalid = int((state.get("verify") or {}).get("invalid") or 0)
    if not state.get("thinking") and invalid == 0:
        _step(state, "reviewer", "skip", note="fast_mode_and_citations_ok")
        return state
    try:
        data = gateway.chat_json(
            [
                {"role": "system", "content": SYSTEM_CONTRACT.format(role="审稿人")},
                {
                    "role": "user",
                    "content": render(
                        REVIEW_PROMPT,
                        answer=state.get("answer", "")[:3000],
                        evidence=_evidence_block(state["evidence"][:5], 400, query=state.get("goal", "")),
                    ),
                },
            ],
            temperature=0.1,
            thinking=False,
        )
        state["review"] = data
        if data.get("fixed_answer") and (data.get("score", 100) < 60):
            state["answer"] = _unwrap_answer_text(str(data["fixed_answer"]))
    except LLMError:
        state["review"] = {}
    _step(state, "reviewer", "self_review", score=(state.get("review") or {}).get("score"))
    return state


# ---------------- 重规划 ----------------
def node_replan(state: dict) -> dict:
    """动态重规划：针对缺口/单边对比生成定向 Hop-2 补检查询，而非原样重试。"""
    t0 = time.time()
    reason = state.get("replan_reason") or ""
    goal = state.get("goal") or ""
    missing = (state.get("missing") or "").strip()
    answer = (state.get("answer") or "").strip()
    existing_docs = list({
        (e.get("doc_title") or e.get("doc_name") or "")
        for e in (state.get("evidence") or [])
        if (e.get("doc_title") or e.get("doc_name"))
    })[:6]

    gap_queries: list[str] = []
    unlock_docs = False
    if reason in ("evidence_gap", "one_sided_compare") and gateway.route() != "mock":
        try:
            data = gateway.chat_json(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是科研多跳检索的缺口补检规划器。首轮回答已覆盖部分内容，但仍有要点未提及或漏了对比另一方。"
                            "请只针对「缺失的论文、实体、指标或章节」生成 1-2 条高精准英文+中文检索词串（包含模型名、缩写、关键英文术语或数值关键词）。"
                            "只输出 JSON。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"【原问题】{goal}\n"
                            f"【已检索到的论文】{', '.join(existing_docs) or '无'}\n"
                            f"【首轮回答摘要】{answer[:550]}\n"
                            f"【缺失说明】{missing or '回答中存在未提及项'}\n\n"
                            '输出 JSON：{"queries": ["精准补检词串1", "可选补检词串2"], "unlock_docs": true或false（若漏了另一篇论文则true）}'
                        ),
                    },
                ],
                temperature=0.0,
                max_tokens=180,
                model=settings.trans_model,
                thinking=False,
            )
            raw_qs = data.get("queries") or []
            if isinstance(raw_qs, list):
                gap_queries = [str(q).strip() for q in raw_qs if str(q).strip()][:2]
            unlock_docs = bool(data.get("unlock_docs")) or (reason == "one_sided_compare")
        except LLMError:
            pass

    if reason in ("evidence_gap", "one_sided_compare"):
        if not gap_queries:
            gap_queries = [f"{goal} {missing}".strip()[:220]]
        if unlock_docs and not state.get("user_locked_single"):
            state["doc_ids"] = []
        state["gap_queries"] = gap_queries
        state["plan"] = [
            {"type": "retrieve", "query": gap_queries[0]},
            {"type": "compare" if state.get("mode") == "compare" else "answer"},
            {"type": "verify"},
        ]
        state["cursor"] = 0
        _step(
            state, "planner", "replan", reason=reason,
            queries=gap_queries, unlock_docs=unlock_docs,
            latency_ms=int((time.time() - t0) * 1000),
        )
        return state

    alt = goal
    if state.get("retrieval_query"):
        alt = f"{state['retrieval_query']} 具体数值 原文"
    state["gap_queries"] = []
    state["plan"] = [
        {"type": "retrieve", "query": alt},
        {"type": "compare" if state.get("mode") == "compare" else "answer"},
        {"type": "verify"},
    ]
    state["cursor"] = 0
    _step(state, "planner", "replan", reason=reason or "verify_retry", query=alt,
          latency_ms=int((time.time() - t0) * 1000))
    return state


# ---------------- 反思 ----------------
def node_reflect(state: dict) -> dict:
    """把经验写进长期记忆。error_type="无" 也记，用于统计成功率。"""
    t0 = time.time()
    verify_info = state.get("verify") or {}
    # 成功且无重试时，复盘结论恒为 error_type="无"，而下面的代码只有
    # `error_type != "无"` 才写库——也就是说这一次调用 100% 白烧 0.9 秒。
    # 只在真的出过问题（重试过 / 有 error / 有未核实引用）时才让模型复盘。
    needs_llm = bool(state.get("retries") or state.get("error")
                     or int(verify_info.get("invalid") or 0) > 0)
    if not needs_llm:
        state["reflection"] = {"scene": state.get("mode", "qa"), "error_type": "无",
                               "action": "", "skipped": "clean_run"}
        _step(state, "reflector", "write_memory", error_type="无",
              latency_ms=int((time.time() - t0) * 1000), note="clean_run")
        return state
    try:
        data = gateway.chat_json(
            [
                {"role": "system", "content": SYSTEM_CONTRACT.format(role="反思者")},
                {
                    "role": "user",
                    "content": render(
                        REFLECT_PROMPT,
                        goal=state["goal"][:400],
                        trace=json.dumps(state.get("trace", [])[-8:], ensure_ascii=False)[:1500],
                        verify=json.dumps(verify_info, ensure_ascii=False)[:400],
                        retries=state.get("retries", 0),
                    ),
                },
            ],
            temperature=0.3,
            # 复盘是"往经验表里写一句话"，同样不需要长推理。
            thinking=False,
        )
    except LLMError:
        data = {}

    scene = data.get("scene") or state.get("mode", "qa")
    error_type = data.get("error_type") or "无"
    action = data.get("action") or ""

    if action and error_type != "无":
        with SessionLocal() as db:
            db.add(
                Lesson(
                    scene=scene[:120],
                    error_type=error_type[:60],
                    action=action[:1000],
                    weight=1.0 + 0.2 * state.get("retries", 0),
                )
            )
            db.commit()

    state["reflection"] = {"scene": scene, "error_type": error_type, "action": action}
    _step(state, "reflector", "write_memory", error_type=error_type,
          latency_ms=int((time.time() - t0) * 1000))
    return state


def finalize(state: dict) -> dict:
    """拼装最终返回：正文 + 引用表；另存一份带坐标锚点的版本供导出核验。"""
    body = state.get("answer", "")
    evidence = state.get("evidence") or []
    # 以最终要展示的正文重算一次校验：审稿节点可能改写过答案，
    # 若沿用草稿的指标，页面上会出现"数字与看到的答案对不上"。
    # 确定性答案例外：它没有引用也没有需要溯源的数字，重算只会把
    # node_verify 里挂上的 author_check 弄丢，并把 rate 算回 0。
    if evidence and not state.get("deterministic"):
        state["verify"] = verify(body, evidence, state.get("goal", ""))
    # 确定性答案不附"引用来源"表：它的依据是元数据，不是检索到的这些片段。
    # 挂一张 5 条证据的表在下面，等于暗示"答案是从这 5 段推出来的"，
    # 反而给人一个可以去核对、但核不对的错觉。
    table = "" if state.get("deterministic") else citation_table(evidence)
    state["answer_rendered"] = body + table
    # 导出用的"可核验版"：每个 [1] 后面直接跟 [p7@x0,y0,x1,y1]，拿到 PDF 里能精准定位
    state["answer_anchored"] = attach_anchors(body, evidence) + table
    return state
