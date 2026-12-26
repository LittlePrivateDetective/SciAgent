"""写作 Copilot：给定 idea 生成论文框架，References 只来自库内真实文献。

官方 1.6.1 的硬要求是"确保 References 是真实没有幻觉"。常见做法是让模型写条目、
再事后核对——但模型只要有机会写条目，就有机会编。这里换了个方向：

    **条目文本根本不由模型生成。**

模型只负责组织论述、在正文里标 [n]；References 的每一条都由服务端从 Document
元数据按 GB/T 7714-2015 拼出来。模型想编一条不存在的文献，也没有地方落笔——
它只能写编号，而编号越界会被直接剔除并记入 checks。

这样"无幻觉"不依赖模型听话，而是结构上不可能发生。
"""
from __future__ import annotations

import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.llm import LLMError, gateway
from app.core.logger import get_logger
from app.db.models import Document
from app.rag.hybrid import search_with_rerank

log = get_logger(__name__)

_SECTIONS = ("abstract", "introduction", "related_work", "plan")
_SECTION_CN = {
    "abstract": "Abstract · 摘要",
    "introduction": "Introduction · 引言",
    "related_work": "Related Work · 相关工作",
    "plan": "Research Plan · 研究方案",
}

_SYS = (
    "你是学术写作助手。基于用户给定的研究想法和一份【可用文献清单】，生成论文框架。\n"
    "硬性规则：\n"
    "1. 输出四个部分：Abstract / Introduction / Related Work / Research Plan；\n"
    "2. 引用**只能**使用清单里给出的编号，写作 [1]、[2,3] 这种形式；清单之外的编号一律不许出现；\n"
    "3. 不得编造清单外文献，不得编造论文中没有的数据、指标或结论；\n"
    "4. Abstract 150–200 词，其余每部分 200–350 词，学术英文；\n"
    "5. 只输出 JSON，不要任何解释文字：\n"
    '{"title": "...", "abstract": "...", "introduction": "...", '
    '"related_work": "...", "plan": "..."}'
)

_SYS_ZH = (
    "你是学术写作助手。基于用户给定的研究想法和一份【可用文献清单】，生成规范中文论文框架。\n"
    "硬性规则：\n"
    "1. 输出四个部分：Abstract / Introduction / Related Work / Research Plan；\n"
    "2. 引用**只能**使用清单里给出的编号，写作 [1]、[2,3] 这种形式；清单之外的编号一律不许出现；\n"
    "3. 不得编造清单外文献，不得编造论文中没有的数据、指标或结论；\n"
    "4. 摘要 180–260 字，其余每部分 260–420 字，规范学术中文（专有名词可用英文缩写）；\n"
    "5. 只输出 JSON，不要任何解释文字：\n"
    '{"title": "...", "abstract": "...", "introduction": "...", '
    '"related_work": "...", "plan": "..."}'
)

# 引用标记：[1] [1,2] [1, 2, 5]
_RE_CITE = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")


def _fmt_author(name: str) -> str:
    """GB/T 7714-2015：欧美姓名「姓全大写 + 名缩写」，中文姓名保持原序不倒装。"""
    s = (name or "").strip()
    if not s:
        return ""
    if re.search(r"[\u4e00-\u9fff]", s):
        return re.sub(r"\s+", "", s)
    parts = [p for p in re.split(r"\s+", s) if p]
    if len(parts) == 1:
        return parts[0].upper()
    surname = parts[-1].upper()
    initials = " ".join(p[0].upper() for p in parts[:-1] if p[0].isalpha())
    return f"{surname} {initials}".strip()


def format_gbt7714(doc: Document) -> str:
    """按 GB/T 7714-2015 风格拼一条参考文献。

    只用库里已有的字段，缺什么就省略什么——宁可信息少，也不补一个猜的年份或期刊名。
    """
    try:
        authors = json.loads(doc.authors) if doc.authors else []
    except Exception:  # noqa: BLE001 历史上存在非 JSON 的脏数据
        authors = []
    authors = [a for a in (authors or []) if str(a).strip()]

    if len(authors) > 3:
        who = ", ".join(_fmt_author(a) for a in authors[:3]) + ", et al"
    elif authors:
        who = ", ".join(_fmt_author(a) for a in authors)
    else:
        who = "佚名"

    title = (doc.title or doc.filename or "").strip().rstrip(".")
    venue = (doc.venue or "").strip()
    arxiv = (doc.arxiv_id or "").strip()
    year = doc.year or ""

    # 有会议/期刊名按会议论文，否则按电子预印本
    kind = "[C]" if venue else "[EB/OL]"
    source = venue if venue else (f"arXiv:{arxiv}" if arxiv else "")
    tail = ", ".join(x for x in (source, str(year) if year else "") if x)
    line = f"{who}. {title}{kind}."
    return f"{line} {tail}." if tail else line


def _bib_key(doc: Document, idx: int) -> str:
    """生成稳定、合法的 BibTeX 引用键（如 vaswani2017attention）。"""
    try:
        authors = json.loads(doc.authors) if doc.authors else []
    except Exception:  # noqa: BLE001
        authors = []
    first = ""
    for a in authors or []:
        s = str(a).strip()
        if s:
            parts = re.findall(r"[A-Za-z]+", s)
            first = parts[-1].lower() if parts else ""
            break
    year = str(doc.year or "") if doc.year else ""
    words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", doc.title or doc.filename or "")
             if w.lower() not in {"the", "and", "for", "with", "from", "via", "towards", "using"}]
    kw = words[0] if words else f"ref{idx}"
    base = re.sub(r"[^a-z0-9]", "", f"{first or 'paper'}{year}{kw}")
    return base or f"ref{idx}"


def format_bibtex(doc: Document, idx: int) -> tuple[str, str]:
    """由库内真实 Document 元数据直接拼出 BibTeX（零模型编造）。"""
    try:
        authors = json.loads(doc.authors) if doc.authors else []
    except Exception:  # noqa: BLE001
        authors = []
    clean_a = [str(a).strip() for a in (authors or []) if str(a).strip()]
    author_str = " and ".join(clean_a[:12]) if clean_a else "Anonymous"
    key = _bib_key(doc, idx)
    title = (doc.title or doc.filename or "").strip().replace("{", "").replace("}", "")
    venue = (getattr(doc, "venue", "") or "").strip()
    arxiv = (getattr(doc, "arxiv_id", "") or "").strip()
    doi = (getattr(doc, "doi", "") or "").strip()
    year = str(getattr(doc, "year", "") or "").strip()
    entry_type = "inproceedings" if venue else "article"
    fields = [
        f"  author = {{{author_str}}}",
        f"  title = {{{{{title}}}}}",
    ]
    if venue:
        fields.append(f"  booktitle = {{{venue}}}")
    elif arxiv:
        fields.append(f"  journal = {{arXiv preprint arXiv:{arxiv}}}")
    if year:
        fields.append(f"  year = {{{year}}}")
    if arxiv:
        fields.append(f"  eprint = {{{arxiv}}}")
    if doi:
        fields.append(f"  doi = {{{doi}}}")
    return key, f"@{entry_type}{{{key},\n" + ",\n".join(fields) + "\n}"


def _pick_docs(db: Session, idea: str, doc_ids: list[str] | None, top_k: int) -> list[dict]:
    """按 idea 检索（中文想法自动补英文检索词），按文献去重，保留每篇最相关的一段作为选题依据。"""
    query = idea
    if gateway.route() == "cloud" and len(re.findall(r"[\u4e00-\u9fff]", idea)) >= 2:
        try:
            from app.agents.nodes import _expand_query
            query = _expand_query(idea)
        except Exception:  # noqa: BLE001
            query = idea
    try:
        hits = search_with_rerank(query, doc_ids or None, top_k=max(top_k * 3, 12))
    except Exception as exc:  # noqa: BLE001
        log.warning("写作选题检索失败：%s", exc)
        hits = []

    picked: dict[str, dict] = {}
    for h in hits:
        if h.doc_id in picked:
            continue
        doc = db.get(Document, h.doc_id)
        if not doc:
            continue
        bkey, btex = format_bibtex(doc, len(picked) + 1)
        picked[h.doc_id] = {
            "doc_id": doc.id,
            "title": doc.title or doc.filename,
            "year": doc.year or "",
            "arxiv": doc.arxiv_id or "",
            "gbt": format_gbt7714(doc),
            "bib_key": bkey,
            "bibtex": btex,
            "snippet": (h.text or "")[:400],
            "page": h.page,
        }
        if len(picked) >= top_k:
            break

    # 若检索命中的不同篇数不足用户请求的 top_k（如选了「全部引用」），从限定文献库内补齐
    if len(picked) < top_k:
        stmt = select(Document)
        if doc_ids:
            stmt = stmt.where(Document.id.in_(doc_ids))
        rows = db.scalars(stmt.order_by(Document.created_at.desc()).limit(top_k * 2)).all()
        for doc in rows:
            if doc.id in picked:
                continue
            bkey, btex = format_bibtex(doc, len(picked) + 1)
            picked[doc.id] = {
                "doc_id": doc.id,
                "title": doc.title or doc.filename,
                "year": doc.year or "",
                "arxiv": doc.arxiv_id or "",
                "gbt": format_gbt7714(doc),
                "bib_key": bkey,
                "bibtex": btex,
                "snippet": (doc.abstract or doc.title or "")[:400],
                "page": 1,
            }
            if len(picked) >= top_k:
                break
    return list(picked.values())


def _scrub_citations(text: str, valid: set[int]) -> tuple[str, list[int], list[int]]:
    """把正文里越界的 [n] 剔除，并返回（清洗后文本、用到的合法编号、被剔除的编号）。

    越界引用不能只是"记录一下"就放着——留在正文里，读者会以为它指向某篇真文献。
    """
    used: set[int] = set()
    invalid: set[int] = set()

    def repl(m: re.Match) -> str:
        nums = [int(x) for x in re.split(r"\s*,\s*", m.group(1)) if x.strip()]
        keep = [n for n in nums if n in valid]
        bad = [n for n in nums if n not in valid]
        used.update(keep)
        invalid.update(bad)
        if not keep:
            return ""  # 整个标记都是编的：连同括号一起删掉
        return "[" + ",".join(str(n) for n in keep) + "]"

    cleaned = _RE_CITE.sub(repl, text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(), sorted(used), sorted(invalid)


def _build_exports(title: str, sections: list[dict], references: list[dict]) -> dict:
    """一次性生成 Markdown / LaTeX (.tex) / BibTeX (.bib) 三种可直接投稿或复用的导出文本。"""
    cited_refs = [r for r in references if r.get("cited")] or references
    key_by_idx = {r["index"]: r.get("bib_key") or f"ref{r['index']}" for r in references}

    # 1) Markdown
    md_lines = [f"# {title}", ""]
    for s in sections:
        md_lines += [f"## {s['name']}", "", s["text"], ""]
    md_lines += ["## References", ""]
    for r in cited_refs:
        md_lines.append(f"- [{r['index']}] {r['gbt']}")
    md_text = "\n".join(md_lines).strip() + "\n"

    # 2) BibTeX（仅导出正文实际引用到的真实条目）
    bib_text = "\n\n".join(r.get("bibtex", "") for r in cited_refs if r.get("bibtex")).strip() + "\n"

    # 3) LaTeX（安全转义 % _ & # $ ~ ^，防止 Overleaf 编译报错；中文自动注入 ctex；[1,2] → \cite{k1,k2}）
    def _tex_esc_text(txt: str) -> str:
        s = str(txt or "")
        for ch, rep in (
            ("\\", r"\textbackslash{}"),
            ("&", r"\&"),
            ("%", r"\%"),
            ("$", r"\$"),
            ("#", r"\#"),
            ("_", r"\_"),
            ("{", r"\{"),
            ("}", r"\}"),
            ("~", r"\textasciitilde{}"),
            ("^", r"\textasciicircum{}"),
        ):
            s = s.replace(ch, rep)
        return s

    def _to_tex_body(txt: str) -> str:
        cites: list[str] = []

        def hold(m: re.Match) -> str:
            nums = [int(x) for x in re.split(r"\s*,\s*", m.group(1)) if x.strip().isdigit()]
            keys = [key_by_idx[n] for n in nums if n in key_by_idx]
            if not keys:
                return m.group(0)
            tok = f"SCICITEHOLD{len(cites)}END"
            cites.append(f"\\cite{{{','.join(keys)}}}")
            return tok

        held = _RE_CITE.sub(hold, txt or "")
        escaped = _tex_esc_text(held)
        for idx_c, cmd in enumerate(cites):
            escaped = escaped.replace(f"SCICITEHOLD{idx_c}END", cmd)
        return escaped

    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", title + "".join(s.get("text", "") for s in sections)))
    tex_lines = [
        "% Generated by SciAgent (References strictly grounded in local library)",
        "% Compile with XeLaTeX (ctex enabled for Chinese)" if has_cjk else "% Compile with pdfLaTeX / XeLaTeX",
        "\\documentclass{article}",
        "\\usepackage[UTF8]{ctex}" if has_cjk else "\\usepackage[utf8]{inputenc}",
        "\\usepackage{cite}",
        f"\\title{{{_tex_esc_text(title)}}}",
        "\\begin{document}",
        "\\maketitle",
        "",
    ]
    for s in sections:
        body = _to_tex_body(s["text"])
        if s["key"] == "abstract":
            tex_lines += ["\\begin{abstract}", body, "\\end{abstract}", ""]
        else:
            sec_title = _tex_esc_text(s["name"].split("·")[0].strip())
            tex_lines += [f"\\section{{{sec_title}}}", body, ""]
    tex_lines += [
        "\\bibliographystyle{plain}",
        "\\bibliography{references}",
        "\\end{document}",
    ]
    tex_text = "\n".join(tex_lines).strip() + "\n"
    return {"markdown": md_text, "latex": tex_text, "bibtex": bib_text}


def generate(
    db: Session,
    idea: str,
    doc_ids: list[str] | None = None,
    top_k: int = 6,
    lang: str = "en",
) -> dict:
    """生成论文框架（支持英文/中文双语与 Markdown/LaTeX/BibTeX 一键导出）。"""
    idea = (idea or "").strip()
    if not idea:
        return {"ok": False, "error": "请先写一句你的研究想法"}
    eff_lang = "zh" if str(lang or "").lower().startswith("zh") else "en"

    docs = _pick_docs(db, idea, doc_ids, top_k)
    if not docs:
        return {"ok": False, "error": "库内没有可用文献：请先上传论文，References 必须来自真实文献"}

    catalog = "\n".join(
        f"[{i}] {d['title']}（{d['year'] or '年份未知'}）\n    相关片段：{d['snippet']}"
        for i, d in enumerate(docs, start=1)
    )
    try:
        obj = gateway.chat_json(
            [
                {"role": "system", "content": _SYS_ZH if eff_lang == "zh" else _SYS},
                {
                    "role": "user",
                    "content": (
                        f"研究想法：{idea}\n\n"
                        f"【可用文献清单】（共 {len(docs)} 篇，编号即引用编号）\n{catalog}\n\n"
                        "请生成框架 JSON。"
                    ),
                },
            ],
            temperature=0.3,
            max_tokens=settings.write_max_tokens,
            model=settings.write_model,
        )
    except LLMError as exc:
        log.warning("写作框架生成失败：%s", exc)
        return {"ok": False, "error": f"模型调用失败：{exc}"}

    # 模型偶尔会返回 {} 或只有 title：这时必须明确失败，绝不能把四个空段落
    # 当成"生成成功"交给前端（用户会看到一片空白却没有任何报错）。
    if not any(str(obj.get(k) or "").strip() for k in _SECTIONS):
        log.warning("写作模型返回空章节，原始 keys=%s", list(obj.keys())[:8])
        return {"ok": False, "error": "模型本次未返回有效内容，请重试（已切换非推理模型，通常一次即可）"}

    valid = set(range(1, len(docs) + 1))
    sections = []
    used_all: set[int] = set()
    invalid_all: set[int] = set()
    for key in _SECTIONS:
        raw = str(obj.get(key) or "").strip()
        cleaned, used, invalid = _scrub_citations(raw, valid)
        used_all.update(used)
        invalid_all.update(invalid)
        sections.append({
            "key": key,
            "name": _SECTION_CN[key],
            "text": cleaned,
            "citations": [f"[{n}]" for n in used],
        })

    # 只列出正文真正引用到的文献：arXiv 投稿不是"参考文献越多越好"，
    # 挂着一堆没引用的条目反而会被审稿人挑。
    references = []
    for i, d in enumerate(docs, start=1):
        references.append({
            "index": i,
            "gbt": d["gbt"],
            "bib_key": d.get("bib_key", f"ref{i}"),
            "bibtex": d.get("bibtex", ""),
            "doc_id": d["doc_id"],
            "title": d["title"],
            "year": d["year"],
            "cited": i in used_all,
        })

    final_title = str(obj.get("title") or idea)[:160]
    exports = _build_exports(final_title, sections, references)

    return {
        "ok": True,
        "title": final_title,
        "idea": idea,
        "lang": eff_lang,
        "sections": sections,
        "references": references,
        "exports": exports,
        "checks": {
            "citations_total": sum(len(s["citations"]) for s in sections),
            "citations_valid": sum(1 for n in used_all if n in valid),
            "citations_invalid": sorted(invalid_all),
            # 这两个数字是本功能的立论：0 = References 里没有一条是模型写的
            "refs_from_library": len(references),
            "refs_generated_by_llm": 0,
            "cited_refs": len(used_all),
        },
        "source_pool": len(docs),
    }


_SECTION_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("abstract", ("摘要", "abstract", "摘要部分")),
    ("introduction", ("引言", "导论", "introduction", "intro", "背景")),
    ("related_work", ("相关工作", "文献综述", "综述部分", "related work", "related_work")),
    ("plan", ("研究计划", "实验方案", "方法设计", "消融实验", "research plan", "methodology", "第4节", "第 4 节", "04")),
]


def _detect_section_from_instruction(instruction: str, current_key: str) -> str:
    """当指令明确指向单一章节（如“把摘要压缩到150字以内”）时自动锁定该章节，避免改错或全篇重写。"""
    if current_key in _SECTIONS:
        return current_key
    low = (instruction or "").lower()
    if any(k in low for k in ("全文", "整篇", "所有章节", "各章节")):
        return "all"
    # 忽略“不要改其他章节”这类否定描述中的误匹配
    cleaned = re.sub(r"(?:不要|别|勿|无需|不用)(?:改|动|修改|重写)(?:其他|其余|别的)?章节?", "", low)
    matched: list[str] = []
    for key, aliases in _SECTION_ALIASES:
        if any(a in cleaned for a in aliases):
            matched.append(key)
    if len(matched) == 1:
        return matched[0]
    return current_key if current_key in _SECTIONS else "all"


def _count_section_len(text: str, lang: str, unit: str = "auto") -> tuple[int, str]:
    """统计章节正文长度（排除空白和 [n] 引用角标）：中文按字数、英文按词数（若用户显式写“字”则按字符）。"""
    clean = re.sub(r"\[\d+\]", "", text or "")
    has_zh = len(re.findall(r"[\u4e00-\u9fff]", clean)) >= 6
    if unit == "word" and not has_zh:
        return len(re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*", clean)), "词"
    if has_zh or lang == "zh" or unit == "char":
        return len(re.sub(r"\s+", "", clean)), "字"
    return len(re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*", clean)), "词"


def _parse_length_constraint(instruction: str, cur_len: int, lang: str) -> dict | None:
    """从修改指令中提取字数/词数硬约束，用于 prompt 强化 + 生成后实测校验 + 自动二次压缩。"""
    s = (instruction or "").strip()
    if not s:
        return None
    low = s.lower()

    # 1. 显式上限：压缩到 150 字以内 / 不超过 180 词 / <=150 / under 150 words / within 180 chars
    m_max = re.search(
        r"(?:压缩|精简|缩短|控制|限制|改|写|保持)(?:到|至|在|为)?\s*(\d{2,4})\s*(字|词|字符|words?|chars?)?\s*(?:以内|以下|之内|左右)?",
        low,
    )
    if not m_max:
        m_max = re.search(r"(?:不超过|最多|<=|≤|under|within|at\s+most|no\s+more\s+than)\s*(\d{2,4})\s*(字|词|字符|words?|chars?)?", low)
    if m_max:
        num = int(m_max.group(1))
        raw_u = (m_max.group(2) or "").lower()
        unit = "word" if raw_u in ("word", "words") else ("char" if raw_u in ("字", "字符", "char", "chars") else ("word" if raw_u == "词" and lang != "zh" else "char"))
        is_expand = any(k in low for k in ("扩写", "扩展", "增加到", "扩充", "至少", "不少于"))
        kind = "min" if is_expand else "max"
        # 中文语境下“180 词以内”实际期望控制在 ~180 字符以内，直接按更严格口径把关
        return {"kind": kind, "limit": num, "unit": unit, "label": "词" if unit == "word" else "字"}

    # 2. 扩写上限/下限：至少 300 字 / 不少于 200 词
    m_min = re.search(r"(?:至少|不少于|扩写到|扩展到|>=|≥)\s*(\d{2,4})\s*(字|词|字符|words?|chars?)?", low)
    if m_min:
        num = int(m_min.group(1))
        raw_u = (m_min.group(2) or "").lower()
        unit = "word" if raw_u in ("word", "words") else "char"
        return {"kind": "min", "limit": num, "unit": unit, "label": "词" if unit == "word" else "字"}

    # 3. 相对比例：压缩一半 / 缩短 50% / 精简篇幅
    if any(k in low for k in ("一半", "50%", "五成")):
        return {"kind": "max", "limit": max(60, int(cur_len * 0.55)), "unit": "auto", "label": "字" if lang == "zh" else "词"}
    if any(k in low for k in ("精简冗余", "精简篇幅", "更紧凑", "简短一点", "短一些", "压缩一点")):
        return {"kind": "max", "limit": max(80, int(cur_len * 0.80)), "unit": "auto", "label": "字" if lang == "zh" else "词"}
    return None


def _check_constraint(text: str, cons: dict | None, lang: str) -> tuple[bool, int, str]:
    if not cons:
        n, lbl = _count_section_len(text, lang)
        return True, n, lbl
    n, lbl = _count_section_len(text, lang, cons.get("unit", "auto"))
    if cons["kind"] == "max":
        return n <= cons["limit"], n, lbl
    return n >= cons["limit"], n, lbl


def _parse_step_count(instruction: str) -> int | None:
    """识别“改成 50 步 / 列出 12 条 / 分为 10 个阶段”等数量要求，用于动态扩容 max_tokens 与校验。"""
    m = re.search(r"(\d{1,3})\s*(?:个)?\s*(?:步|步骤|阶段|条|点|项|小节|模块|steps?|stages?|items?)", (instruction or "").lower())
    if not m:
        return None
    n = int(m.group(1))
    return n if 2 <= n <= 120 else None


def _count_numbered_steps(text: str) -> int:
    """粗略统计正文中的编号步骤数（1. / 第X步 / 第X阶段）。"""
    s = text or ""
    hits_num = re.findall(r"(?:^|[\n；;])\s*(?:\d{1,3}[\.\、\)\s]|步骤\s*\d+|第\s*[一二三四五六七八九十百\d]+\s*(?:步|阶段|点|条))", s)
    return len(hits_num)


def _hard_trim_zh(text: str, limit: int) -> str:
    """兜底：多轮 LLM 压缩仍超字数上限时，按句末边界无损截断，绝不把 379 字冒充 150 字以内。"""
    s = (text or "").strip()
    if len(re.sub(r"\s+|\[\d+\]", "", s)) <= limit:
        return s
    parts = re.split(r"(?<=[。！？；])", s)
    out = ""
    for p in parts:
        cand = out + p
        if len(re.sub(r"\s+|\[\d+\]", "", cand)) <= limit:
            out = cand
        else:
            break
    if out.strip():
        return out.strip()
    # 单句本身就超过 limit：保留前 limit 个非空非引用字符
    buf: list[str] = []
    cnt = 0
    for tok in re.findall(r"\[\d+\]|.", s):
        if tok.startswith("[") and tok.endswith("]"):
            buf.append(tok)
            continue
        if not tok.isspace():
            if cnt >= limit - 1:
                break
            cnt += 1
        buf.append(tok)
    return "".join(buf).rstrip("，、；：, ") + "。"


def refine_outline(
    db: Session,
    *,
    title: str,
    idea: str,
    lang: str,
    section_key: str,
    instruction: str,
    sections: list[dict],
    references: list[dict],
) -> dict:
    """对已生成的论文框架进行单章或全文局部精修，严格锁定既有真实文献编号 [1]..[N]，并对字数/词数等硬约束执行校验与自动二次压缩。"""
    instruction = (instruction or "").strip()
    if len(instruction) < 2:
        return {"ok": False, "error": "请先输入具体的局部修改意见"}
    if not references:
        return {"ok": False, "error": "缺少真实参考文献池，请先生成一次完整框架"}

    eff_lang = "zh" if str(lang or "").lower().startswith("zh") else "en"
    target_key = _detect_section_from_instruction(instruction, section_key)

    # 重建带片段的真实文献目录，保持 [1]..[N] 原索引不变，确保引用编号不漂移、零幻觉
    doc_ids = [r.get("doc_id") for r in references if r.get("doc_id")]
    docs_map = {
        d.id: d for d in db.scalars(select(Document).where(Document.id.in_(doc_ids))).all()
    } if doc_ids else {}
    catalog_lines = []
    for r in references:
        idx = int(r["index"])
        d = docs_map.get(r.get("doc_id"))
        snip = ((d.abstract if d else "") or r.get("gbt") or "")[:280].replace("\n", " ")
        catalog_lines.append(f"[{idx}] {r.get('title', '')}（{r.get('year') or '年份未知'}）\n    摘要线索：{snip}")
    catalog = "\n".join(catalog_lines)

    cur_by_key = {str(s.get("key")): str(s.get("text") or "").strip() for s in (sections or [])}
    valid = {int(r["index"]) for r in references if str(r.get("index", "")).isdigit()}

    lang_rule = "规范学术中文（专有名词可用英文缩写）" if eff_lang == "zh" else "自然地道的学术英文（顶会风格）"
    constraint_info: dict | None = None
    retries_used = 0

    if target_key == "all":
        before_lens = {k: _count_section_len(cur_by_key.get(k, ""), eff_lang)[0] for k in _SECTIONS}
        cons = _parse_length_constraint(instruction, sum(before_lens.values()), eff_lang)
        extra_rule = ""
        if cons and cons["kind"] == "max":
            extra_rule = f"\n硬性长度约束：本次修订后篇幅必须明显短于原稿（目标 ≤ {cons['limit']} {cons['label']}），删去冗余铺陈，保留核心结论与 [n] 引用。"
        cur_blob = "\n\n".join(f"### {k}（当前 {before_lens[k]} {'字' if eff_lang == 'zh' else '词'}）\n{cur_by_key.get(k, '')}" for k in _SECTIONS)
        sys_msg = (
            f"你是学术论文审稿与写作润色助手。请严格按用户指令修改全文框架（语言：{lang_rule}）。\n"
            f"硬性规则：正文引用只能使用【可用文献清单】中的 [1]..[{max(valid) if valid else 1}] 编号，"
            f"严禁编造文献或数据；{extra_rule}\n只输出 JSON："
            '{"title": "...", "abstract": "...", "introduction": "...", "related_work": "...", "plan": "..."}'
        )
        user_msg = (
            f"研究想法：{idea}\n当前标题：{title}\n\n【当前框架】\n{cur_blob}\n\n"
            f"【可用文献清单】\n{catalog}\n\n【局部修改指令】\n{instruction}\n\n请输出修订后的完整 JSON。"
        )
        try:
            obj = gateway.chat_json(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                temperature=0.25, max_tokens=settings.write_max_tokens, model=settings.write_model, thinking=False,
            )
        except LLMError as exc:
            return {"ok": False, "error": f"局部精修调用失败：{exc}"}
        if not any(str(obj.get(k) or "").strip() for k in _SECTIONS):
            return {"ok": False, "error": "模型本次未返回有效修订章节，请重试"}
        new_title = str(obj.get("title") or title)[:160]
        new_texts = {k: str(obj.get(k) or cur_by_key.get(k, "")).strip() for k in _SECTIONS}
        total_after = sum(_count_section_len(new_texts[k], eff_lang)[0] for k in _SECTIONS)
        if cons:
            constraint_info = {
                "section": "all",
                "kind": cons["kind"],
                "target": cons["limit"],
                "unit": cons["label"],
                "before_len": sum(before_lens.values()),
                "after_len": total_after,
                "satisfied": (total_after <= cons["limit"]) if cons["kind"] == "max" else (total_after >= cons["limit"]),
                "retries": 0,
            }
    else:
        sec_label = _SECTION_CN.get(target_key, target_key)
        cur_txt = cur_by_key.get(target_key, "")
        before_n, before_lbl = _count_section_len(cur_txt, eff_lang)
        cons = _parse_length_constraint(instruction, before_n, eff_lang)
        length_rule = ""
        if cons:
            cmp_word = "必须 ≤" if cons["kind"] == "max" else "必须 ≥"
            # 给模型留一点安全缓冲（上限的 88%），大幅提高一次达标率
            safe_goal = int(cons["limit"] * 0.88) if cons["kind"] == "max" else cons["limit"]
            length_rule = (
                f"\n【字数硬约束（最高优先级）】当前正文实测 {before_n}{before_lbl}；"
                f"修订后正文{cmp_word} {cons['limit']}{cons['label']}（建议精确控制在 {safe_goal}{cons['label']} 左右，不含 [n] 编号与空白）。"
                "如果同时要求写多个要点/贡献，必须用极简短语合并表达，绝不能因为列要点而超字数！"
            )
        other_ctx = "\n".join(f"- {k}: {cur_by_key.get(k, '')[:220]}" for k in _SECTIONS if k != target_key)
        req_steps = _parse_step_count(instruction)
        step_rule = ""
        # 按步骤数动态扩容 max_tokens，彻底防止“50 步”在 1800 token 处截断导致 JSON 解析失败
        dyn_max_tokens = 2400 if not req_steps else min(8000, max(2400, req_steps * 140))
        if req_steps and req_steps >= 10:
            per_step = "35 字以内" if req_steps >= 30 else "55 字以内"
            step_rule = (
                f"\n【数量硬约束】必须完整输出恰好 {req_steps} 条编号步骤（从 1. 到 {req_steps}.，用换行分隔），"
                f"不得合并省略、不得只写前几步。为避免输出超长截断，请保持每步高度凝练（每步约 {per_step}），"
                "每步直陈核心实验、指标与消融。"
            )
        sys_msg = (
            f"你是学术论文写作润色助手。请仅按用户指令重写 `{sec_label}` 这一章节（语言：{lang_rule}）。\n"
            f"硬性规则：引用只能使用【可用文献清单】中的 [1]..[{max(valid) if valid else 1}] 编号，"
            f"严禁编造文献或未提供指标；{length_rule}{step_rule}\n只输出 JSON："
            f'{{"{target_key}": "修订后的该章节正文"}}'
        )
        user_msg = (
            f"论文标题：{title}\n研究想法：{idea}\n其余章节概览：\n{other_ctx}\n\n"
            f"【待修订章节：{sec_label}（当前 {before_n}{before_lbl}）】\n{cur_txt}\n\n"
            f"【可用文献清单】\n{catalog}\n\n【修改指令】\n{instruction}"
        )
        try:
            obj = gateway.chat_json(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                temperature=0.25, max_tokens=dyn_max_tokens, model=settings.write_model, thinking=False,
            )
        except LLMError as exc:
            return {"ok": False, "error": f"局部精修调用失败：{exc}"}
        revised = str(obj.get(target_key) or obj.get("text") or obj.get("answer") or "").strip()
        # 大步数（如 50 步）首次 JSON 仍可能截断或返回空串，自动切紧凑单行模式重试一次
        if not revised and req_steps and req_steps >= 10:
            compact_msg = (
                f"请直接输出 `{sec_label}` 的 {req_steps} 步紧凑列表（不要输出 JSON、不要多余开场白）。\n"
                f"格式要求：每行一条 `1. 实验｜指标｜消融`（总计必须恰好 {req_steps} 行，每行 ≤ 40 字），"
                f"引用仅限 [1]..[{max(valid) if valid else 1}]。\n"
                f"论文标题：{title}\n修改指令：{instruction}"
            )
            try:
                res_raw = gateway.chat(
                    [{"role": "system", "content": f"你是严谨的科研写作助手。语言：{lang_rule}。"},
                     {"role": "user", "content": compact_msg}],
                    temperature=0.2, max_tokens=min(8000, max(3600, req_steps * 120)),
                    model=settings.write_model, thinking=False,
                )
                revised = (res_raw.text or "").strip()
                retries_used += 1
            except LLMError:
                pass
        if not revised:
            return {"ok": False, "error": "模型输出过长被截断或未返回有效内容，建议减少单次步骤数（如 15–30 步）后重试"}
        if not cons and req_steps:
            actual_steps = _count_numbered_steps(revised)
            constraint_info = {
                "section": target_key,
                "kind": "steps",
                "target": req_steps,
                "unit": "步",
                "before_len": _count_numbered_steps(cur_txt),
                "after_len": actual_steps,
                "satisfied": actual_steps >= req_steps,
                "retries": retries_used,
            }

        # 硬校验 + 自动二次压缩（最多 2 轮），彻底杜绝“要求 150 字却输出 379 字”
        if cons:
            ok_len, actual_n, unit_lbl = _check_constraint(revised, cons, eff_lang)
            while not ok_len and retries_used < 2:
                retries_used += 1
                if cons["kind"] == "max":
                    safe_goal = max(40, int(cons["limit"] * 0.85))
                    fix_prompt = (
                        f"你刚才改写的 `{sec_label}` 实测有 {actual_n}{unit_lbl}，"
                        f"超出了用户硬性上限 {cons['limit']}{cons['label']}（多了 {actual_n - cons['limit']}{unit_lbl}）！\n"
                        f"请立即删减冗余修饰、合并长句，把正文严格压缩到 {safe_goal}{cons['label']} 左右（绝不超过 {cons['limit']}{cons['label']}），"
                        f"同时尽量保留核心要点和合法的 [n] 引用。原稿如下：\n{revised}\n\n"
                        f'只输出 JSON：{{"{target_key}": "压缩后的正文"}}'
                    )
                else:
                    fix_prompt = (
                        f"你刚才改写的 `{sec_label}` 实测只有 {actual_n}{unit_lbl}，"
                        f"未达到用户要求的下限 {cons['limit']}{cons['label']}。\n"
                        f"请在保持严谨和既有 [n] 引用的前提下扩写至至少 {cons['limit']}{cons['label']}。\n原稿如下：\n{revised}\n\n"
                        f'只输出 JSON：{{"{target_key}": "扩写后的正文"}}'
                    )
                try:
                    retry_obj = gateway.chat_json(
                        [
                            {"role": "system", "content": f"你是严格遵守字数约束的学术编辑。语言：{lang_rule}。只输出合法 JSON。"},
                            {"role": "user", "content": fix_prompt},
                        ],
                        temperature=0.15, max_tokens=1200, model=settings.write_model, thinking=False,
                    )
                    cand = str(retry_obj.get(target_key) or retry_obj.get("text") or "").strip()
                    if cand:
                        revised = cand
                except LLMError:
                    break
                ok_len, actual_n, unit_lbl = _check_constraint(revised, cons, eff_lang)

            # 中文上限兜底：2 轮 LLM 压缩仍超限时按句边界收口，确保字数硬达标
            if not ok_len and cons["kind"] == "max" and eff_lang == "zh":
                revised = _hard_trim_zh(revised, cons["limit"])
                ok_len, actual_n, unit_lbl = _check_constraint(revised, cons, eff_lang)

            constraint_info = {
                "section": target_key,
                "kind": cons["kind"],
                "target": cons["limit"],
                "unit": unit_lbl,
                "before_len": before_n,
                "after_len": actual_n,
                "satisfied": ok_len,
                "retries": retries_used,
            }

        new_title = title
        new_texts = {k: (revised if k == target_key else cur_by_key.get(k, "")) for k in _SECTIONS}

    new_sections = []
    used_all: set[int] = set()
    invalid_all: set[int] = set()
    len_diff: dict[str, dict] = {}
    for key in _SECTIONS:
        cleaned, used, invalid = _scrub_citations(new_texts[key], valid)
        used_all.update(used)
        invalid_all.update(invalid)
        b_n, b_lbl = _count_section_len(cur_by_key.get(key, ""), eff_lang)
        a_n, _ = _count_section_len(cleaned, eff_lang)
        len_diff[key] = {"before": b_n, "after": a_n, "unit": b_lbl, "changed": cleaned != cur_by_key.get(key, "")}
        new_sections.append({
            "key": key,
            "name": _SECTION_CN[key],
            "text": cleaned,
            "citations": [f"[{n}]" for n in used],
        })

    new_refs = [{**r, "cited": int(r["index"]) in used_all} for r in references]
    exports = _build_exports(new_title, new_sections, new_refs)
    return {
        "ok": True,
        "title": new_title,
        "idea": idea,
        "lang": eff_lang,
        "refined": target_key,
        "sections": new_sections,
        "references": new_refs,
        "exports": exports,
        "constraints": constraint_info,
        "len_diff": len_diff,
        "checks": {
            "citations_total": sum(len(s["citations"]) for s in new_sections),
            "citations_valid": sum(1 for n in used_all if n in valid),
            "citations_invalid": sorted(invalid_all),
            "refs_from_library": len(new_refs),
            "refs_generated_by_llm": 0,
            "cited_refs": len(used_all),
        },
        "source_pool": len(new_refs),
    }
