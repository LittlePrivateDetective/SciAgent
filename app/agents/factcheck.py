"""作者枚举类问题的确定性作答与核对。

为什么单独处理这一种：

PDF 首页的作者区在切块阶段是按版面切碎的，而「第 6 作者是谁」依赖**顺序**。
Attention 的实测结果是：证据第一块到 Jakob Uszkoreit（第 4 位）就断了，第二块
从 "oogle Brain" 开始，Aidan N. Gomez 那一整条落在缝里——模型手上根本没有第 6 位，
只能数错或者编。2026-11-14 的独立评审就抓到这里：问第 6 作者，它答成第 5 位
Llion Jones，而校验环节因为答案里没有 `[n]` 引用，完全旁观（verify 的 total=0，
连"不通过"都谈不上）。

`documents.authors` 取自 page1_lines（切块之前），顺序就是原文顺序，是这类问题
唯一可靠的依据。于是这里做两件事：

1. 问题命中「第 N 作者 / 第一作者 / 最后一位作者 / 共几位作者」时，直接按名单
   确定性作答，不消耗模型调用，也不会数错；
2. 模型自由作答时，用同一份名单核对它写出的人名，不一致就返回 `ok=False`，
   让编排层触发一次重答。

名单本身为空（首页作者区没抽出来）时一律返回 None / 不适用，把问题还给模型，
不拿空名单去"确定"一个答案。
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# 「共几位作者」「一共多少位作者」「how many authors」——数量类，优先判定，
# 否则会被下面的「第 N 作者」正则以 N=0 误吃。
_RE_COUNT = re.compile(
    r"(?:一共|总共|共有|共)\s*(?:有\s*)?([0-9]{1,3}|[一二三四五六七八九十]{1,3})\s*(?:位|名|个)?\s*作者"
    r"|(?:多少|几)\s*(?:位|名|个)\s*作者"
    r"|\bhow many (?:authors|people)\b",
    re.I,
)
_RE_FIRST = re.compile(r"第一作者|首位作者|第一位作者|\bfirst author\b", re.I)
_RE_LAST = re.compile(r"最后(?:一)?位作者|末位作者|\blast author\b|\bcorresponding author\b", re.I)
_RE_NTH = re.compile(
    r"第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*(?:位|名|个)?\s*(?:作者|作 者)"
    r"|\b([0-9]{1,2})(?:st|nd|rd|th)\s+(?:author|author listed)\b",
    re.I,
)
# 通用"作者是谁 / 谁写的 / 哪些作者"问法；注意排除"参考文献的作者"和"作者提出了什么"
_RE_REF_AUTHOR = re.compile(r"(参考文献|引用的|引文|references?\b|cited\b)", re.I)
_RE_ALL_AUTHORS = re.compile(
    r"(?:这篇|该|本|当前)?(?:论文|文章|文献|pdf)?的?作者(?:是谁|有谁|有哪些|是什么|名单|列表|信息|分别有|分别是)"
    r"|谁写的|谁撰写的|哪几位作者|哪些人写的"
    r"|\bwho (?:are the authors|wrote (?:this|the) paper)\b"
    r"|\b(?:list|name) (?:the )?authors\b|\bauthor list\b",
    re.I,
)

# 单位行的形态：同一行里作者名后面跟机构名，PDF 首页几乎都是
# `Name Affiliation email`。中英文期刊都适用。
_AFFIL_HINT = re.compile(
    r"(?:University|Universit[a-z]*|Institute|Institution|College|Academy|Laborator|"
    r"Department|School of|Research|Inc\.|Ltd|Corp|Google|Microsoft|Meta |OpenAI|"
    r"DeepMind|大学|学院|研究院|研究所|实验室|公司|中心)",
)


def _to_int(s: str) -> int:
    """把「6」「六」「十二」都换成整数。超过两位的中文数字不认，返回 0。"""
    s = (s or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        head, _, tail = s.partition("十")
        return _CN_DIGIT.get(head, 1 if not head else 0) * 10 + (_CN_DIGIT.get(tail, 0) if tail else 0)
    return _CN_DIGIT.get(s, 0)


_RE_COMPOSITE_NON_AUTHOR = re.compile(
    r"出版社|出版商|出版|页数|章节|方法|模型|架构|实验|指标|准确率|参数|损失|公式|结论|局限|创新|发表于|哪一年|年份|会议|期刊"
    r"|\b(?:publisher|published|method|experiment|dataset|accuracy|parameter|conclusion|limitation)\b",
    re.I,
)


def parse_author_query(question: str) -> dict | None:
    """识别作者类问题（位次 / 数量 / 全部作者是谁）。不是这类问题就返回 None。

    注意排除三类误伤：
    1) 问「参考文献里的作者」（如"引用的关于 Layer Normalization 的参考文献作者"），
       那是在问被引文献，必须交给 RAG 检索 References；
    2) 问「作者的贡献/提出的方法是什么」，不是在问人名，交给正常检索；
    3) 复合问法（如「作者是谁，由哪家出版社出版？」），若走纯作者短路会漏答后半句，
       应交由正常检索（doc_meta_header 仍会注入准确作者元数据）。
    """
    q = (question or "").strip()
    if not q or _RE_REF_AUTHOR.search(q) or _RE_COMPOSITE_NON_AUTHOR.search(q):
        return None
    if _RE_COUNT.search(q):
        return {"kind": "count"}
    if _RE_FIRST.search(q) and _RE_LAST.search(q):
        return {"kind": "first_and_last"}
    if _RE_FIRST.search(q):
        return {"kind": "nth", "n": 1}
    if _RE_LAST.search(q):
        return {"kind": "last"}
    m = _RE_NTH.search(q)
    if m:
        n = _to_int(m.group(1) or m.group(2) or "")
        if n > 0:
            return {"kind": "nth", "n": n}
    if _RE_ALL_AUTHORS.search(q) or re.fullmatch(
        r"(?:本文|该文|论文|文章)?作者[?？!！。\s]*|\bauthors?[?？!！.\s]*", q, re.I
    ):
        return {"kind": "all"}
    return None


def _surname(name: str) -> str:
    """取姓做匹配。全名在 PDF 里可能是 `Łukasz Kaiser`、`Aidan N. Gomez`，
    而答案里常只写姓（"Gomez"）或带变音符号的写法，比全名稳。"""
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    return parts[-1] if parts else ""


@lru_cache(maxsize=64)
def _page1_text(pdf_path: str) -> str:
    """第 1 页纯文本，按路径缓存。只在命中作者枚举时才会走到这里。"""
    try:
        import pymupdf

        doc = pymupdf.open(pdf_path)
        try:
            return doc[0].get_text("text") if doc.page_count else ""
        finally:
            doc.close()
    except Exception:  # noqa: BLE001 读不到就当没有，不影响作答
        return ""


def affiliation_of(name: str, pdf_path: str = "", roster: list[str] | None = None) -> str:
    """从首页原文里找这位作者的单位。

    两种版式都要照顾：
    - `Name Affiliation email` 排在同一行（多数双栏论文）；
    - `Name` 单独一行、单位另起一行（Attention 的 `Aidan N. Gomez∗†` 下面
      隔一行才是 `University of Toronto`）。

    跨行找的时候必须设边界：只往后看 3 行，一旦遇到**名单里另一位作者**就停。
    不设这个边界的话，同页十几位作者会把下一位的单位安到这一位头上，
    那比"未提及"更糟——它是错的，而且看起来很像对的。

    不做上标数字对齐（`Gomez^2` 与单位列表第 2 项）：PDF 里上标常被抽成独立
    字符甚至丢掉，硬对齐得到的机构看着确定，实际不可靠。
    """
    if not pdf_path or not Path(pdf_path).exists():
        return ""
    surname = _surname(name)
    if not surname:
        return ""
    lines = _page1_text(pdf_path).splitlines()
    others = {_surname(a).lower() for a in (roster or []) if a}
    others.discard(surname.lower())

    def clean(seg: str) -> str:
        seg = re.sub(r"\S+@\S+", " ", seg)
        seg = re.sub(r"[∗*†‡§¶\u2020\u2021\d]", " ", seg)
        seg = " ".join(seg.split()).strip(" ,;:-")
        return seg[:60] if seg and _AFFIL_HINT.search(seg) else ""

    for i, line in enumerate(lines):
        if surname not in line:
            continue
        same = clean(line.split(surname, 1)[1])
        if same:
            return same
        for nxt in lines[i + 1: i + 4]:
            seg = nxt.strip()
            if not seg:
                continue
            low = seg.lower()
            if any(o and o in low for o in others):
                break  # 到了下一位作者的地盘，说明这位没有独立单位行
            got = clean(seg)
            if got:
                return got
        return ""
    return ""


_TEAM_OK = {
    "deepseek-ai", "openai", "qwen team", "meta ai", "genai, meta",
    "google deepmind", "gemini team", "anthropic", "mistral ai",
}
_NON_AUTHOR_RE = re.compile(
    r"^(?:the|in|for|of|at|on|from|and|with|fig(?:ure)?|table|preprint|abstract|department|school|university|institute|college|laboratory|center|key\s+lab)\b"
    r"|\b(?:university|institute|college|school of|department|laboratory|key lab|figure|table|preprint|arxiv)\b",
    re.I,
)


def clean_authors(authors: list[str], affiliations: list[str] | None = None) -> list[str]:
    """清洗作者名单：剔除混入的大学/机构碎片（如 'The Johns Hopkins'、'Shanghai Jiaotong'、'in Figure'）。"""
    if not authors:
        return []
    aff_norms = [
        re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(af).lower())
        for af in (affiliations or []) if af
    ]
    out: list[str] = []
    seen: set[str] = set()
    for raw in authors:
        name = str(raw or "").strip(" ,;·•*†‡")
        if not name:
            continue
        low = name.lower()
        if low in _TEAM_OK:
            if low not in seen:
                seen.add(low)
                out.append(name)
            continue
        # 上标粘连脏词（如 "bShanghai Key"）或机构/非人名词
        if re.match(r"^[a-z][A-Z]", name) or _NON_AUTHOR_RE.search(name):
            continue
        norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", low)
        if len(norm) >= 6 and any(norm in af and len(af) > len(norm) for af in aff_norms):
            continue
        if norm and norm not in seen:
            seen.add(norm)
            out.append(name)
    return out


def author_answer(question: str, authors: list[str], pdf_path: str = "",
                  affiliations: list[str] | None = None) -> str | None:
    """作者枚举类问题的确定性答案。不适用时返回 None。

    返回的文案要和项目的答题风格一致：第一句就给结论，后面才补依据。
    """
    q = parse_author_query(question)
    authors = clean_authors(authors, affiliations)
    if not q or not authors:
        return None
    total = len(authors)

    if q["kind"] == "count":
        return f"这篇论文共有 {total} 位作者（按首页署名顺序）：{'、'.join(authors[:24])}。"

    if q["kind"] == "all":
        shown = "、".join(authors[:24]) + (f" 等共 {total} 位" if total > 24 else "")
        uniq_aff = list(dict.fromkeys(a.strip() for a in (affiliations or []) if a and a.strip()))
        aff_txt = f"所属机构：{'；'.join(uniq_aff[:6])}。" if uniq_aff else ""
        return (
            f"这篇论文的作者（共 {total} 位，按首页署名顺序）为：{shown}。"
            f"{aff_txt}（直接依据 PDF 首页作者元数据，不依赖参考文献片段。）"
        )

    if q["kind"] == "first_and_last":
        first_name = authors[0]
        last_name = authors[-1]
        af1 = affiliation_of(first_name, pdf_path, authors)
        af2 = affiliation_of(last_name, pdf_path, authors)
        s1 = f"{first_name}（{af1}）" if af1 else first_name
        s2 = f"{last_name}（{af2}）" if af2 else last_name
        return (
            f"第 1 作者（第一作者）是 {s1}，最后一位作者（第 {total} 位）是 {s2}。"
            f"（共 {total} 位作者，直接按 PDF 首页署名顺序提取，不依赖检索片段。）"
        )

    n = total if q["kind"] == "last" else int(q.get("n") or 0)
    if not 1 <= n <= total:
        # 名单只有 total 位却问第 n 位：直接说没有，不能交给模型。
        # 实测模型会顺着"第 8 作者"这个前提编出 Anian Ruoss / Cornell University
        # （Llama 2 全部作者都是 Meta），有名字、有机构，看起来比不答更像答案。
        return (
            f"这篇论文的署名名单里没有第 {n} 位：首页只解析到 {total} 位作者。"
            f"如果原文作者更多，说明首页署名版式没被完整识别，建议在阅读器里核对原文。"
        )
    name = authors[n - 1]
    affil = affiliation_of(name, pdf_path, authors)
    if not affil:
        # 技术报告（Llama 2 / GPT-3）全篇同一机构，只在署名区末尾标一行
        # "GenAI, Meta"，不在每个人名旁边。整篇只有一个机构时归给它，
        # 但必须说明依据，不能说得像逐人标注那样确定。
        uniq = list(dict.fromkeys(a for a in (affiliations or []) if a))
        if len(uniq) == 1:
            affil = f"{uniq[0]}（全篇署名统一标注）"
    who = f"第 {n} 作者是 {name}" + (f"，单位是 {affil}" if affil else "")
    return (
        f"{who}。这一条按原文首页的署名顺序数出（共 {total} 位作者），"
        f"与 PDF 首页作者区一致，不依赖检索到的正文片段。"
    )


def check_author_claim(question: str, answer: str, authors: list[str]) -> dict:
    """核对模型自由作答里的作者人名。

    `applicable=False` 表示"这不是作者枚举题，或名单缺失"，调用方应当原样放行；
    `ok=False` 才是"答错了"，可以触发重答。

    判定只认姓：全名在答案里可能被缩写、被翻译、带变音符；对不上姓才算错，
    宁可漏判也不要因为 `Lukasz` 少一个 `Ł` 就判模型答错。
    """
    q = parse_author_query(question)
    if not q or not authors or q["kind"] == "count":
        return {"applicable": False}
    total = len(authors)
    low = (answer or "").lower()
    mentioned = [a for a in authors if _surname(a) and _surname(a).lower() in low]
    if q["kind"] == "all":
        first_sur = _surname(authors[0]).lower()
        ok = bool(first_sur and first_sur in low) and (len(mentioned) >= min(2, total))
        return {
            "applicable": True,
            "position": 0,
            "expected": "、".join(authors[:8]),
            "mentioned": mentioned[:8],
            "ok": ok,
            "detail": "" if ok else f"首页署名作者为 {'、'.join(authors[:6])}（共 {total} 位）",
        }
    if q["kind"] == "first_and_last":
        first_sur = _surname(authors[0]).lower()
        last_sur = _surname(authors[-1]).lower()
        ok = bool(first_sur and first_sur in low) and bool(last_sur and last_sur in low)
        return {
            "applicable": True,
            "position": 0,
            "expected": f"{authors[0]} / {authors[-1]}",
            "mentioned": mentioned[:8],
            "ok": ok,
            "detail": "" if ok else f"第一作者应为 {authors[0]}，最后一位作者应为 {authors[-1]}",
        }

    n = total if q["kind"] == "last" else int(q.get("n") or 0)
    if not 1 <= n <= total:
        return {"applicable": False}
    expected = authors[n - 1]
    exp_sur = _surname(expected).lower()
    ok = bool(exp_sur) and exp_sur in low
    return {
        "applicable": True,
        "position": n,
        "expected": expected,
        "mentioned": mentioned[:8],
        "ok": ok,
        "detail": "" if ok else (
            f"第 {n} 位应为 {expected}，答案里出现的是 "
            f"{'、'.join(mentioned[:3]) if mentioned else '名单之外的人名'}"
        ),
    }


# ---------------------------------------------------------------- 证据覆盖闸门
# 向量检索永远会返回 top-k，哪怕整篇文献跟问题毫无关系也能凑出十几条。
# 实测：问「对比 BERT 与 Transformer」而当前文献全文 0 处提到 BERT，
# 模型仍编出一段"承袭关系"，并挂上真实存在的 [13]；界面显示"引用校验 5/5 命中"
# ——那道校验只认编号有效，不认内容相关，反而给了用户"已验证"的错觉。
# 这里把"证据里有没有问题的主体"变成一个确定性判断，不交给模型自由发挥。

_ENTITY = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")
_ENTITY_STOP = {
    # 英文虚词
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "has", "have", "can", "not", "but", "you", "how", "what", "why", "when",
    "which", "who", "use", "using", "used", "does", "did", "its", "their",
    # 论文结构词。问"参考文献里的完整作者"时，References 这个词本身不会出现在
    # 任何正文片段里；把它当硬实体比对，等于把整题判死（实测误伤 S5）。
    "references", "reference", "appendix", "table", "tables", "figure", "figures",
    "section", "sections", "chapter", "algorithm", "equation", "eq", "paper",
    "pdf", "page", "pages", "abstract", "introduction", "conclusion", "keywords",
    # 书名号内标题的虚词。问题里整串带上《Attention Is All You Need》，其中
    # Need / All / You 在正文里根本不会出现，却足以把整道题拦下来（实测误伤 C1）。
    "need", "all", "you", "your", "our", "one", "two", "first", "last", "new",
    "state", "art", "based", "towards", "toward", "about", "into", "than",
    "does", "how", "many", "much", "what", "s", "t", "et", "al",
}

# 带序号的模型名在原文里往往不带序号：问题写 GPT-1，GPT-1 的论文从标题到正文
# 都没出现过 "GPT-1"（它自称 Generative Pre-Training）。按字面比对必然判"未提及"，
# 把本来能答的题拦掉（实测误伤 C2 / C4）。
_RE_ORDINAL_SUFFIX = re.compile(r"[-_]\d+$")


def question_entities(question: str) -> list[str]:
    """抽出问题里的英文专有名词/缩写（BERT / Transformer / BLEU / GPT-4）。

    只收**含大写字母**的词：这是"专有名词与缩写"的可靠特征，也正是模型最容易
    张冠李戴的对象。全小写词一律不收——实测收进来会误伤："Adam 的 beta1 是多少"
    里 beta1 是小写普通变量名，而证据把同一量写成希腊字母 β1，按字面比对必然
    判成"未提及"，把本来答得对的问题拦下来。
    """
    out: list[str] = []
    for m in _ENTITY.finditer(question or ""):
        w = m.group(0).strip("-")
        if len(w) < 3 or w.lower() in _ENTITY_STOP:
            continue
        if not any(c.isupper() for c in w):
            continue
        if w not in out:
            out.append(w)
    return out


def absent_entities(question: str, evidence: list[dict]) -> list[str]:
    """返回"问题提到、但证据文本里一次都没出现"的实体。

    只要有实体缺失就返回它——问题问的是这些词的对比，缺一个就凑不齐论据。
    大小写不敏感；连字符做归一（GPT-4 与 GPT4、BERT-base 与 BERTbase 视为同一个词），
    否则写法差异会把"文献其实讲过"的题误拦下来。
    """
    ents = question_entities(question)
    if not ents:
        return []
    blob = " ".join(
        f"{e.get('text') or ''} {e.get('doc_name') or ''} {e.get('title') or ''} {e.get('doc_title') or ''} {e.get('section') or ''}"
        for e in evidence
    ).lower()
    flat = blob.replace("-", "").replace(" ", "")
    miss: list[str] = []
    for e in ents:
        low = e.lower()
        if low in blob or low.replace("-", "").replace(" ", "") in flat:
            continue
        # 去掉序号后缀再试一次：GPT-1 → gpt，BERT-base → bert
        stem = _RE_ORDINAL_SUFFIX.sub("", low)
        if stem and (stem in blob or stem.replace("-", "") in flat):
            continue
        miss.append(e)
    return miss
