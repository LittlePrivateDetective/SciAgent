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
    """对已生成的论文框架进行单章或全文局部精修，严格锁定既有真实文献编号 [1]..[N]。"""
    instruction = (instruction or "").strip()
    if len(instruction) < 2:
        return {"ok": False, "error": "请先输入具体的局部修改意见"}
    if not references:
        return {"ok": False, "error": "缺少真实参考文献池，请先生成一次完整框架"}

    eff_lang = "zh" if str(lang or "").lower().startswith("zh") else "en"
    target_key = section_key if section_key in _SECTIONS else "all"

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
    if target_key == "all":
        cur_blob = "\n\n".join(f"### {k}\n{cur_by_key.get(k, '')}" for k in _SECTIONS)
        sys_msg = (
            f"你是学术论文审稿与写作润色助手。请严格按用户指令修改全文框架（语言：{lang_rule}）。\n"
            f"硬性规则：正文引用只能使用【可用文献清单】中的 [1]..[{max(valid) if valid else 1}] 编号，"
            "严禁编造文献或数据；只输出 JSON："
            '{"title": "...", "abstract": "...", "introduction": "...", "related_work": "...", "plan": "..."}'
        )
        user_msg = (
            f"研究想法：{idea}\n当前标题：{title}\n\n【当前框架】\n{cur_blob}\n\n"
            f"【可用文献清单】\n{catalog}\n\n【局部修改指令】\n{instruction}\n\n请输出修订后的完整 JSON。"
        )
        try:
            obj = gateway.chat_json(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                temperature=0.25, max_tokens=settings.write_max_tokens, model=settings.write_model,
            )
        except LLMError as exc:
            return {"ok": False, "error": f"局部精修调用失败：{exc}"}
        if not any(str(obj.get(k) or "").strip() for k in _SECTIONS):
            return {"ok": False, "error": "模型本次未返回有效修订章节，请重试"}
        new_title = str(obj.get("title") or title)[:160]
        new_texts = {k: str(obj.get(k) or cur_by_key.get(k, "")).strip() for k in _SECTIONS}
    else:
        sec_label = _SECTION_CN.get(target_key, target_key)
        cur_txt = cur_by_key.get(target_key, "")
        other_ctx = "\n".join(f"- {k}: {cur_by_key.get(k, '')[:220]}" for k in _SECTIONS if k != target_key)
        sys_msg = (
            f"你是学术论文写作润色助手。请仅按用户指令重写或扩写 `{sec_label}` 这一章节（语言：{lang_rule}）。\n"
            f"硬性规则：引用只能使用【可用文献清单】中的 [1]..[{max(valid) if valid else 1}] 编号，"
            "严禁编造文献或未提供指标；只输出 JSON："
            f'{{"{target_key}": "修订后的该章节正文"}}'
        )
        user_msg = (
            f"论文标题：{title}\n研究想法：{idea}\n其余章节概览：\n{other_ctx}\n\n"
            f"【待修订章节：{sec_label}】\n{cur_txt}\n\n"
            f"【可用文献清单】\n{catalog}\n\n【修改指令】\n{instruction}"
        )
        try:
            obj = gateway.chat_json(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                temperature=0.25, max_tokens=1800, model=settings.write_model,
            )
        except LLMError as exc:
            return {"ok": False, "error": f"局部精修调用失败：{exc}"}
        revised = str(obj.get(target_key) or obj.get("text") or obj.get("answer") or "").strip()
        if not revised:
            return {"ok": False, "error": "模型未返回有效修订内容，请重试"}
        new_title = title
        new_texts = {k: (revised if k == target_key else cur_by_key.get(k, "")) for k in _SECTIONS}

    new_sections = []
    used_all: set[int] = set()
    invalid_all: set[int] = set()
    for key in _SECTIONS:
        cleaned, used, invalid = _scrub_citations(new_texts[key], valid)
        used_all.update(used)
        invalid_all.update(invalid)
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
