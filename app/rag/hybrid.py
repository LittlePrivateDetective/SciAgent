"""混合检索：BM25（稀疏）+ 向量（稠密）→ RRF 融合 → 可选重排。

为什么必须混合（这是 8% "高级 RAG" 的明写考点）：
- 稠密向量擅长语义相似，但对 "BLEU 28.4"、"β2=0.98"、"8 块 P100" 这类
  专有名词、符号、数字几乎无力——而这类问题恰恰是评委最爱问的防幻觉题；
- BM25 对术语/数字精确匹配强，但不理解同义改写。
两者融合后，术语题和语义题都能召回。

融合用 RRF（Reciprocal Rank Fusion）而不是加权求和：两路分数量纲不同，
RRF 只用名次，不需要调权重，工程上更稳。
"""
from __future__ import annotations

import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
from sqlalchemy import select

from app.core import runtime
from app.core.config import settings
from app.core.logger import get_logger
from app.db.models import Chunk, Document
from app.db.session import SessionLocal
from app.rag.chunker import strip_carry
from app.rag.embed import embed_query
from app.rag.store import get_store

log = get_logger(__name__)

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_\-\.]{0,}|[0-9]+(?:\.[0-9]+)?|[\u4e00-\u9fa5]")


def tokenize(text: str) -> list[str]:
    """轻量分词：英文按词+数字，中文按单字+jieba 双字词。

    不追求学术级分词，只保证术语（bleu、gpu、β）和数字（28.4）能精确命中。
    """
    base = [t.lower() for t in _TOKEN.findall(text)]
    # 极简词形归并：英文复数去 s。不做的话 "gpu" 匹配不上 "GPUs"，
    # 而"用了多少块 GPU"恰恰是官方给的示例问题之一。
    base += [t[:-1] for t in base if len(t) > 3 and t.endswith("s") and not t.endswith("ss")]
    try:
        import jieba

        zh = [w for w in jieba.cut(text) if len(w) > 1 and not w.isspace()]
        base.extend(w.lower() for w in zh)
    except Exception:  # noqa: BLE001 jieba 缺失不影响主流程
        pass
    return base


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    doc_name: str
    page: int
    bbox: str
    text: str
    section_path: str
    kind: str
    score: float
    dense_score: float = 0.0
    sparse_score: float = 0.0
    idx: int = 0
    stitched: bool = False
    neighbor_of: str = ""      # 若本条是邻块扩展出来的，记下主块 id

    @property
    def anchor(self) -> str:
        x0, y0, x1, y1 = (self.bbox or "0,0,0,0").split(",")
        return f"[p{self.page}@{int(float(x0))},{int(float(y0))},{int(float(x1))},{int(float(y1))}]"

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "doc_name": self.doc_name,
            "page": self.page,
            "bbox": [float(v) for v in (self.bbox or "0,0,0,0").split(",")],
            "anchor": self.anchor,
            "section_path": self.section_path,
            "kind": self.kind,
            "text": self.text,
            "score": round(self.score, 4),
            "stitched": self.stitched,
            "neighbor_of": self.neighbor_of,
        }


# ---------------- BM25 ----------------
class BM25:
    """纯 Python BM25（k1=1.5, b=0.75）。不依赖第三方库，避免装包风险。"""

    def __init__(self, corpus: list[list[str]]):
        self.corpus = corpus
        self.n = len(corpus)
        self.doc_len = [len(d) for d in corpus]
        self.avgdl = sum(self.doc_len) / max(self.n, 1)
        self.df: dict[str, int] = {}
        for doc in corpus:
            for w in set(doc):
                self.df[w] = self.df.get(w, 0) + 1
        self.idf = {
            w: math.log(1 + (self.n - c + 0.5) / (c + 0.5)) for w, c in self.df.items()
        }
        self.tf = [{w: doc.count(w) for w in set(doc)} for doc in corpus]

    def scores(self, query: list[str]) -> np.ndarray:
        k1, b = 1.5, 0.75
        out = np.zeros(self.n)
        for i in range(self.n):
            s = 0.0
            for w in query:
                if w not in self.tf[i]:
                    continue
                f = self.tf[i][w]
                denom = f + k1 * (1 - b + b * self.doc_len[i] / self.avgdl)
                s += self.idf.get(w, 0) * f * (k1 + 1) / denom
            out[i] = s
        return out


_BM25_CACHE: dict[str, tuple[BM25, list[str]]] = {}


def _tokens_path():
    from pathlib import Path

    return Path(settings.data_dir) / "bm25_tokens.txt"


def _corpus_fingerprint(chunks: list["CorpusRow"]) -> str:
    """按块 id 序列算指纹：入库/删除/重切块后指纹变，旧缓存自然失效。"""
    import hashlib

    h = hashlib.sha1()
    for c in chunks:
        h.update(c.id.encode())
        h.update(b"|")
    return h.hexdigest()[:16]


def token_cache_status() -> dict:
    """诊断用：分词缓存此刻是什么状态（排查云端冷启动异常时最直接的一眼）。"""
    path = _tokens_path()
    out: dict = {"path": str(path), "exists": path.exists()}
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                head = f.readline().strip()
            out.update({"mb": round(path.stat().st_size / 1e6, 1), "fingerprint": head})
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)[:120]
    return out


def _load_tokens(chunks: list["CorpusRow"], cache: bool = True) -> list[list[str]]:
    """取分词结果，优先读磁盘缓存。

    为什么要缓存：jieba 对 2 万个块（634 万字）分词实测 11.9 秒，
    是冷启动里最大的一块开销（云沙箱 CPU 弱，实测 26 秒）。
    分词结果本身与进程无关，落盘后冷启动只剩读文件（0.2 秒）+ 建索引（2 秒）。

    格式：首行是指纹，之后一行一个块、词按空格分隔。没用 pickle 是因为
    15.7MB 的 pickle 反序列化并不更快，而纯文本出问题时人能直接打开看。

    `cache=False` 用于"只检索某几篇"的场景：缓存文件只有一份，子集写进去会把
    全量那份覆盖掉（两者指纹不同），下次全量检索又要重分 12 秒——来回抖动。
    子集通常只有几十个块，现分也就 0.1 秒，不值得缓存。
    """
    if not cache:
        return [tokenize(c.text) for c in chunks]

    fp = _corpus_fingerprint(chunks)
    path = _tokens_path()
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                head = f.readline().strip()
                if head == fp:
                    body = f.read().split("\n")
                    if len(body) == len(chunks):
                        return [ln.split(" ") if ln else [] for ln in body]
                    log.debug("分词缓存行数不符（%d vs %d），重建", len(body), len(chunks))
    except Exception:  # noqa: BLE001 缓存读不了不算错误，重建即可
        log.debug("分词缓存读取失败，重建", exc_info=True)

    corpus = [tokenize(c.text) for c in chunks]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(f"{fp}\n")
            f.write("\n".join(" ".join(t) for t in corpus))
        tmp.replace(path)
        log.info("分词缓存已写入 %s（%d 块）", path.name, len(corpus))
    except Exception:  # noqa: BLE001 写不进去（只读挂载）就每次重建，不影响正确性
        log.debug("分词缓存写入失败", exc_info=True)
    return corpus


@dataclass(slots=True)
class CorpusRow:
    """轻量语料行：只带检索需要的字段，不带 embedding。

    Chunk 表里 embedding 是 1024 维浮点的 BLOB（每块约 4KB）。
    39 篇 5000+ 块时，每次查询都把它们整体读进内存会拖到几十秒——
    检索根本用不到这些向量（向量走 Chroma），删掉它们是纯收益。
    """

    id: str
    doc_id: str
    idx: int
    page: int
    bbox: str
    text: str
    section_path: str
    kind: str


_CORPUS_CACHE: dict[str, tuple[list[CorpusRow], dict[str, str]]] = {}


def _load_corpus(doc_ids: list[str] | None) -> tuple[list[CorpusRow], dict[str, str]]:
    key = ",".join(sorted(doc_ids or ["*"]))
    hit = _CORPUS_CACHE.get(key)
    if hit:
        return hit

    with SessionLocal() as db:
        stmt = select(
            Chunk.id, Chunk.doc_id, Chunk.idx, Chunk.page, Chunk.bbox,
            Chunk.text, Chunk.section_path, Chunk.kind,
        )
        if doc_ids:
            stmt = stmt.where(Chunk.doc_id.in_(doc_ids))
        # 按文档内顺序推进，边读边剥掉 overlap 前缀。
        # 不这么做的话，Hit.text 会带着上一块的尾巴，而 bbox 只框住本块，
        # "点锚点回原文核对"就会失败（QA A04）。
        raw_rows = db.execute(stmt.order_by(Chunk.doc_id, Chunk.page, Chunk.idx)).all()
        rows: list[CorpusRow] = []
        last_raw: dict[str, str] = {}
        for r in raw_rows:
            cr = CorpusRow(*r)
            cr.text = strip_carry(last_raw.get(cr.doc_id, ""), cr.text)
            last_raw[cr.doc_id] = r[5]  # 原始 text；carry 是基于未剥离的上一块算的
            rows.append(cr)
        names = {d.id: d.filename for d in db.scalars(select(Document)).all()}
    _CORPUS_CACHE[key] = (rows, names)
    return rows, names


def _get_bm25(doc_ids: list[str] | None):
    key = ",".join(sorted(doc_ids or ["*"]))
    hit = _BM25_CACHE.get(key)
    if hit:
        return hit

    chunks, names = _load_corpus(doc_ids)
    # 空列表与 None 都表示"全库"（调用方为了省事常传 []），必须同样吃缓存：
    # 之前只判 `is None`，接口层传的是全量 id 列表 → 每次提问都重分 2 万块，
    # 实测一次 15 秒，而缓存在时只要 0.9 秒。
    corpus = _load_tokens(chunks, cache=not doc_ids)
    bm25 = BM25(corpus)
    entry = (bm25, [c.id for c in chunks])
    # 缓存带上样本量指纹，入库新文档后自然失效
    _BM25_CACHE[key] = entry
    _BM25_CACHE["__names__"] = names  # type: ignore[assignment]
    return entry


def invalidate_cache() -> None:
    """入库/删除文献后清空 BM25 与语料缓存，避免检索到已删除的块。"""
    _BM25_CACHE.clear()
    _CORPUS_CACHE.clear()


_STOP = {
    "the", "a", "an", "of", "and", "or", "in", "on", "for", "to", "with", "is", "are", "was",
    "what", "how", "which", "paper", "pdf", "版", "论文", "文献", "这篇", "那篇", "什么", "多少",
}

# 对比类问题必须跨文献取证，不能用"文献指认"把范围收窄到一篇
_COMPARE_HINT = re.compile(
    r"(对比|比较|相比|异同|区别|差异|演进|承袭|vs\.?|versus|compare|difference)",
    re.IGNORECASE,
)


# 领域别名表：通行叫法 ↔ 论文标题关键词。
# 论文正文几乎不会自称 "GPT-1"，用户却只会这么问；缺了这层映射，
# "GPT-1 的参数量" 在 37 篇库里检索不到那篇原始论文（标题里根本没有 GPT 字样）。
# 表只覆盖库内实际存在的工作，新增文献时按需补一行即可。
_ALIAS = {
    "gpt-1": "generative pre-training",
    "gpt1": "generative pre-training",
    "gpt-2": "unsupervised multitask learners",
    "gpt2": "unsupervised multitask learners",
    "gpt-3": "few-shot learners",
    "gpt3": "few-shot learners",
    "bert": "bidirectional transformers",
    "t5": "text-to-text transformer",
    "vit": "image is worth",
    "lora": "low-rank adaptation",
    "qlora": "qlora",
    "instructgpt": "follow instructions",
    "rlhf": "follow instructions",
    "chinchilla": "compute-optimal",
    "ppo": "proximal policy optimization",
    "layernorm": "layer normalization",
    "ln": "layer normalization",
    "transformer": "attention is all you need",
    "gat": "graph attention",
    "mixtral": "mixture of experts",
    "moe": "mixture of experts",
}


def _alias_boosts(query: str) -> dict[str, float]:
    """把问题里的模型别名映射到库内标题，给出按篇的加权。

    与 _doc_boost_map 的区别：这张表是**加性**的——对比题里同时提到
    GPT-1/2/3 时，三篇都该被抬上来，而不是只留一篇。
    """
    low = query.lower()
    wanted: list[str] = []
    for key, title_kw in _ALIAS.items():
        # 用词边界匹配，避免 "ln" 命中 "alignment"
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", low):
            wanted.append(title_kw)
    if not wanted:
        return {}

    with SessionLocal() as db:
        docs = db.execute(select(Document.id, Document.title, Document.filename)).all()

    out: dict[str, float] = {}
    for did, title, fname in docs:
        hay = f"{title or ''} {fname or ''}".lower()
        if any(kw in hay for kw in wanted):
            out[did] = 1.7
    return out


def _doc_boost_map(query: str) -> dict[str, float]:
    """问题里点名了某篇文献时，给这篇的块加权。

    典型场景："Layer Normalization 论文里 LN 放在残差之前还是之后？"
    —— 库里同时有 Transformer 和 Layer Normalization 两篇，两篇都大量出现
    "residual / layer normalization"，纯检索会把 Transformer 排前面。
    这里用"问题词 ∩ 文献标题"判断用户到底在问哪篇，命中明显时给 1.45 倍加成。

    两种必须放弃加权的情况（都是实测踩出来的）：
    1. 用户在问"对比/异同"：这时证据必须横跨多篇，加权反而会把另一篇挤掉；
    2. 多篇文献同时命中标题：说明用户没有特指某一篇。
    """
    if _COMPARE_HINT.search(query):
        return {}
    q = {t for t in tokenize(query) if len(t) > 2 and t not in _STOP}
    if not q:
        return {}
    with SessionLocal() as db:
        docs = db.execute(select(Document.id, Document.filename, Document.title)).all()

    # 用"标题被命中词覆盖的比例"决胜，而不是命中词个数：
    # 问"Layer Normalization 论文"时，标题《Layer Normalization》(覆盖 1.0) 应压过
    # 《On Layer Normalization in the Transformer Architecture》(覆盖 0.29)，
    # 但两者命中词数都是 2，只数个数会判成并列而放弃加权。
    scored: list[tuple[str, int, float]] = []
    for did, fname, title in docs:
        toks = {t for t in tokenize(f"{title or ''} {fname or ''}") if len(t) > 2 and t not in _STOP}
        if len(toks) < 2:
            continue
        inter = q & toks
        if len(inter) >= 2:
            scored.append((did, len(inter), len(inter) / len(toks)))

    if not scored:
        return {}
    scored.sort(key=lambda x: (x[2], x[1]), reverse=True)
    if len(scored) > 1 and abs(scored[0][2] - scored[1][2]) < 1e-6:
        return {}  # 覆盖率并列 → 用户没特指，别猜
    return {scored[0][0]: 1.45}


# ---------------- 融合检索 ----------------
_DENSE_WARNED: set[str] = set()


def _warn_empty_dense(n_chunks: int) -> None:
    """稠密路返回空时报警，每个进程序只报一次。

    为什么值得单独报：Chroma 集合为空时 `search` 正常返回空列表，
    融合公式里稠密那一项退化成 0，排序完全由 BM25 和语料顺序决定——
    服务不报错、接口 200、答案还像模像样，只有检索质量悄悄掉档。
    这种情况必须留痕，否则"线上效果突然变差"永远查不出原因。
    """
    key = "local" if runtime.is_offline() else "embedding"
    if key in _DENSE_WARNED:
        return
    _DENSE_WARNED.add(key)
    log.warning(
        "稠密检索返回 0 条（语料 %d 块，列=%s）——向量索引可能是空的，"
        "检索已退化为纯 BM25。用 scripts/rebuild_chroma.py 回灌后重启。",
        n_chunks, key,
    )


def search(
    query: str,
    doc_ids: list[str] | None = None,
    top_k: int | None = None,
    alpha: float | None = None,
    profile: dict | None = None,
) -> list[Hit]:
    """混合召回。`profile` 是可选的分阶段计时容器（毫秒），只用于诊断与 SSE 展示。

    为什么单独开一个容器而不是打日志：单次问答的耗时要在**界面上**能看见，
    否则"优化检索"只能靠猜。routes 层把它塞进 retrieve 事件的 profile 字段里。
    """
    prof = profile if profile is not None else {}
    _t = time.perf_counter()

    def mark(key: str) -> None:
        nonlocal _t
        now = time.perf_counter()
        prof[key] = round((now - _t) * 1000, 1)
        _t = now

    top_k = top_k or settings.top_k
    alpha = settings.hybrid_alpha if alpha is None else alpha
    # hash 向量只保留词袋信息，语义能力接近零；此时把稠密权重压低，主要靠 BM25，
    # 否则噪声向量会把正确结果挤下去（实测 GPU 数量类问题会跑到附录图表）。
    if settings.emb_provider.lower() == "hash":
        alpha = min(alpha, 0.2)

    bm25, id_list = _get_bm25(doc_ids)
    mark("index")
    if not id_list:
        return []

    sparse = bm25.scores(tokenize(query))
    mark("sparse")

    # 语料加载是本地 SQLite 查询、查询向量化是一次远程 HTTP 调用，两者互不依赖。
    # 串行时"等网络"的时间白白叠在"查库"后面（实测合计 200–350ms），并发后只剩较慢的那个。
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_corpus = pool.submit(_load_corpus, doc_ids)
        f_qvec = pool.submit(embed_query, query)
        chunks, names = f_corpus.result()
        qvec = f_qvec.result()
    mark("load_embed")

    # 先取块对象：后面既要按 doc 加权，也要回填命中信息，只查一次
    by_id = {c.id: c for c in chunks}

    # 稠密路
    # 云版读 chunks.embedding（qwen 向量），离线版读 chunks.embedding_local（bge-m3）。
    # 两套向量同维但不同空间，读错列不会报错、只会悄悄降低召回，所以这里显式分派。
    emb_col = "local" if runtime.is_offline() else "embedding"
    dense_hits = dict(get_store().search(qvec, doc_ids, top_k=max(30, top_k * 3),
                                         column=emb_col))
    if not dense_hits and id_list:
        _warn_empty_dense(len(id_list))
    dense = np.array([dense_hits.get(cid, 0.0) for cid in id_list])
    mark("dense")

    # RRF 融合（名次倒数），alpha 用作两路的软权重
    def rrf_ranks(scores: np.ndarray) -> np.ndarray:
        order = np.argsort(-scores)
        ranks = np.empty_like(order)
        ranks[order] = np.arange(len(order))
        return 1.0 / (60 + ranks + 1)

    fused = alpha * rrf_ranks(dense) + (1 - alpha) * rrf_ranks(sparse)
    fused = fused * (1.0 + 0.15 * (dense > 0) * (sparse > 0))  # 两路同时命中给一点加成

    # 两档加权相乘：别名映射（加性，对比题也生效）× 文献指认（单篇收窄，对比题禁用）
    narrow = _doc_boost_map(query)
    alias = _alias_boosts(query)
    if narrow or alias:
        fused = fused * np.array(
            [
                (narrow.get(by_id[cid].doc_id, 1.0) if cid in by_id else 1.0)
                * (alias.get(by_id[cid].doc_id, 1.0) if cid in by_id else 1.0)
                for cid in id_list
            ]
        )

    k = min(max(top_k * 3, 20), len(id_list))
    top_idx = np.argpartition(-fused, k - 1)[:k]
    top_idx = top_idx[np.argsort(-fused[top_idx])]

    hits: list[Hit] = []
    for i in top_idx[: top_k * 2]:
        c = by_id.get(id_list[i])
        if c is None:
            continue
        hits.append(
            Hit(
                chunk_id=c.id,
                doc_id=c.doc_id,
                doc_name=names.get(c.doc_id, c.doc_id),
                page=c.page,
                bbox=c.bbox,
                text=c.text,
                section_path=c.section_path,
                kind=c.kind,
                score=float(fused[i]),
                dense_score=float(dense[i]),
                sparse_score=float(sparse[i]),
                idx=int(c.idx),
            )
        )

    # 同页去重：同一页相邻块只保留最高分那块，避免答案被切碎后重复堆砌。
    # 只对正文块生效——表格/图表/公式是"独立被引用的对象"，同页各留一条才是对的。
    # 早期一视同仁，结果 Table 1 所在页已有正文块时，表格块直接被丢掉（D-67）。
    seen: set[tuple[str, int]] = set()
    deduped: list[Hit] = []
    for h in hits:
        key = (h.doc_id, h.page)
        if h.kind == "text" and key in seen and len(deduped) >= top_k:
            continue
        seen.add(key)
        deduped.append(h)

    return _scope_hits(deduped[:top_k], doc_ids)


def _stitch(hits: list[Hit], top_n: int = 3) -> list[Hit]:
    """邻块扩展：把命中块的**同页紧邻后一块**作为独立证据条目追加。

    P0 修复（2026-11-11 QA 实测）：旧实现把邻块文本拼进 `h.text`，
    但 `h.bbox` 仍指向主块——证据文本与锚点框不再一一对应，
    10 条随机引用只有 4 条能回原文核对（QA A04）。这直接违背
    "细粒度内容有精准原文出处"的核心承诺，比少召回几个字严重得多。

    现在每条证据（含邻块）都带自己的 chunk_id / bbox / anchor：
    - 被 600 字窗口切断的句子后半，模型仍能读到（独立编号，可单独引用）；
    - 点任何一条锚点，PDF 上高亮的就是这段文本本身；
    - 数字溯源不会把邻块内容当成无依据幻觉。
    """
    if not hits:
        return hits
    seen = {h.chunk_id for h in hits}
    extra: list[Hit] = []
    with SessionLocal() as db:
        for h in hits[:top_n]:
            rows = db.execute(
                select(Chunk.id, Chunk.idx, Chunk.text, Chunk.bbox,
                       Chunk.section_path, Chunk.kind)
                .where(Chunk.doc_id == h.doc_id,
                       Chunk.page == h.page,
                       Chunk.idx.in_((h.idx, h.idx + 1)))
                .order_by(Chunk.idx).limit(2)
            ).all()
            # 邻块是从 Chunk 表直接取的**原始文本**，开头仍带着分块时的
            # 80 字 overlap（来自主块尾部）；而它的 bbox 只框住本块。
            # 主检索通道已在 _load_corpus 里统一剥离，这里必须同样处理，
            # 否则邻块证据的文本里有一段根本不在锚点框内（QA A04 实测
            # 唯一一条 MISS 就是这么来的：evidence 589 字 vs 原文 508 字）。
            main_raw = next((t for _, i, t, *_ in rows if i == h.idx), "")
            for cid, idx, text, bbox, sec, kind in rows:
                if idx == h.idx or cid in seen or not text:
                    continue
                seen.add(cid)
                extra.append(Hit(
                    chunk_id=cid, doc_id=h.doc_id, doc_name=h.doc_name,
                    page=h.page, bbox=bbox, text=strip_carry(main_raw, text),
                    section_path=sec or "", kind=kind or "text",
                    score=round(h.score * 0.8, 4), idx=int(idx),
                    neighbor_of=h.chunk_id,
                ))
    return hits + extra


def _stitch_prev_context(hits: list[Hit], max_extra: int = 2) -> list[Hit]:
    """父子块前邻窗口扩展：为表格/公式命中块自动补充紧邻前一块（表题/公式前置条件）。

    独立作为带自身 bbox 的 Hit 追加，绝不拼接污染主块文本与锚点坐标；
    若主块为页首（idx==0），自动跨页回溯上一页末尾块。
    """
    if not hits or max_extra <= 0:
        return hits
    targets = [h for h in hits[:5] if h.kind in ("table", "formula")]
    if not targets:
        return hits
    seen = {h.chunk_id for h in hits}
    extra: list[Hit] = []
    try:
        with SessionLocal() as db:
            for h in targets:
                if len(extra) >= max_extra:
                    break
                row = None
                if h.idx > 0:
                    row = db.execute(
                        select(Chunk.id, Chunk.page, Chunk.idx, Chunk.text, Chunk.bbox,
                               Chunk.section_path, Chunk.kind)
                        .where(Chunk.doc_id == h.doc_id,
                               Chunk.page == h.page,
                               Chunk.idx == h.idx - 1)
                        .limit(1)
                    ).first()
                elif h.page > 1:
                    row = db.execute(
                        select(Chunk.id, Chunk.page, Chunk.idx, Chunk.text, Chunk.bbox,
                               Chunk.section_path, Chunk.kind)
                        .where(Chunk.doc_id == h.doc_id, Chunk.page == h.page - 1)
                        .order_by(Chunk.idx.desc())
                        .limit(1)
                    ).first()
                if not row:
                    continue
                cid, pg, idx, text, bbox, sec, kind = row
                if cid in seen or not text:
                    continue
                seen.add(cid)
                extra.append(Hit(
                    chunk_id=cid, doc_id=h.doc_id, doc_name=h.doc_name,
                    page=int(pg), bbox=bbox or "0,0,0,0", text=(text or "").strip(),
                    section_path=sec or "", kind=kind or "text",
                    score=round(h.score * 0.85, 4), idx=int(idx),
                    stitched=True, neighbor_of=h.chunk_id,
                ))
    except Exception:  # noqa: BLE001
        log.debug("表格/公式前邻窗口扩展跳过", exc_info=True)
    return hits + extra


def _api_rerank(query: str, hits: list[Hit], top_k: int) -> list[Hit] | None:
    """调用重排模型（DashScope text-rerank 协议）。

    为什么要专门的 rerank：向量/BM25 都是"粗筛"，对比阅读和数值类问题经常
    把正确的段落排到第 4~6 位；重排模型是 cross-encoder，query 和文档一起进
    模型打分，精度显著更高。实测「训练用了多少块 GPU」把含 8×P100 的段落
    从第 4 位提到第 1 位（0.95 vs 0.35）。

    失败一律返回 None，由调用方退回本地规则重排——演示现场绝不能因为外部
    服务抖动而整条链路不可用。
    """
    # 离线模式绝不发网络请求：直接返回 None，由调用方退回"关键词覆盖率 + 位置先验"
    # 的本地规则重排。这一步是"完全断网"能成立的前提之一。
    from app.core.llm import gateway
    if runtime.is_offline() or gateway.route() == "local" or settings.rerank_provider.lower() == "none" or not hits:
        return None
    key = settings.rerank_api_key or settings.emb_api_key or settings.llm_api_key
    if not key or not settings.rerank_url:
        return None

    body = {
        "model": settings.rerank_model,
        "input": {"query": query[:1000], "documents": [h.text[:1500] for h in hits]},
        "parameters": {"return_documents": False, "top_n": min(top_k, len(hits))},
    }
    t0 = time.time()
    try:
        import httpx

        resp = httpx.post(
            settings.rerank_url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=body,
            timeout=25,
        )
        resp.raise_for_status()
        results = (resp.json().get("output") or {}).get("results") or []
        if not results:
            return None
        out: list[Hit] = []
        for r in results:
            idx = int(r.get("index", -1))
            if 0 <= idx < len(hits):
                h = hits[idx]
                h.score = float(r.get("relevance_score", 0.0))
                out.append(h)
        if not out:
            return None
        log.info(
            "rerank 生效：%d→%d 条，耗时 %dms，top1=%.3f",
            len(hits), len(out), int((time.time() - t0) * 1000), out[0].score,
        )
        return out
    except Exception as exc:  # noqa: BLE001 远程重排失败必须静默降级
        log.warning("重排服务不可用，退回本地规则重排：%s", exc)
        return None


def _scope_hits(hits: list[Hit], doc_ids: list[str] | None) -> list[Hit]:
    """限定范围的最终硬边界；None/空列表沿用全库语义。"""
    if not doc_ids:
        return hits
    allowed = set(doc_ids)
    return [h for h in hits if h.doc_id in allowed]


def _ensure_mentioned_docs(hits: list[Hit], query: str, top_k: int,
                           doc_ids: list[str] | None = None,
                           pool: list[Hit] | None = None) -> list[Hit]:
    """多篇对比或问题点名多篇（GPT-1/2/3、BERT、T5…）时，保证每篇达到最小证据配额。

    为什么不能只靠召回加权：加权发生在重排之前，而 cross-encoder 只看"这段文字
    与问题的字面相关性"——GPT-1 原文从不自称 GPT-1，重排会给它低分，把加权效果
    全部抵消。对比题恰恰要求"涉及的每篇都得有保底证据"，否则只能答"未提及"。
    """
    wanted_order: list[str] = list(_alias_boosts(query).keys())
    if doc_ids:
        allowed = set(doc_ids)
        wanted_order = [d for d in wanted_order if d in allowed]
        # 用户显式限定 2–6 篇文献做对比时，即使问句未写别名也给每篇保底配额
        if 2 <= len(doc_ids) <= 6:
            for d in doc_ids:
                if d not in wanted_order:
                    wanted_order.append(d)
    if not wanted_order:
        return _scope_hits(hits, doc_ids)

    # 2–4 篇对比且预算充足时，每篇保底 2 条；否则每篇保底 1 条
    min_per_doc = 2 if (2 <= len(wanted_order) <= 4 and top_k >= len(wanted_order) * 2) else 1

    counts: dict[str, int] = {}
    for h in hits:
        counts[h.doc_id] = counts.get(h.doc_id, 0) + 1

    need_docs = [d for d in wanted_order if counts.get(d, 0) < min_per_doc]
    if not need_docs:
        return _scope_hits(hits, doc_ids)

    existing_ids = {h.chunk_id for h in hits}
    pool_by_doc: dict[str, list[Hit]] = {}
    for h in (pool or []):
        if h.chunk_id not in existing_ids:
            pool_by_doc.setdefault(h.doc_id, []).append(h)

    extra: list[Hit] = []
    for doc_id in need_docs[:6]:
        deficit = min_per_doc - counts.get(doc_id, 0)
        picked = pool_by_doc.get(doc_id, [])[:deficit]
        if len(picked) < deficit:
            got = search(query, [doc_id], top_k=max(2, min_per_doc))
            picked_ids = existing_ids | {h.chunk_id for h in picked}
            for g in got:
                if g.chunk_id not in picked_ids:
                    picked.append(g)
                    picked_ids.add(g.chunk_id)
                if len(picked) >= deficit:
                    break
        extra.extend(picked[:deficit])

    if not extra:
        return _scope_hits(hits, doc_ids)

    # 先按每篇目标文献保底 min_per_doc 条挑出必留集合，剩余名额按原顺序/分数补齐
    merged = list(hits) + extra
    forced: list[Hit] = []
    forced_ids: set[str] = set()
    kept_counts: dict[str, int] = {}
    for d in wanted_order:
        for h in merged:
            if h.doc_id != d or h.chunk_id in forced_ids:
                continue
            forced.append(h)
            forced_ids.add(h.chunk_id)
            kept_counts[d] = kept_counts.get(d, 0) + 1
            if kept_counts[d] >= min_per_doc:
                break

    out: list[Hit] = list(forced[:top_k])
    seen: set[str] = {h.chunk_id for h in out}
    for h in merged:
        if len(out) >= top_k:
            break
        if h.chunk_id in seen:
            continue
        seen.add(h.chunk_id)
        out.append(h)
    return _scope_hits(out, doc_ids)


# 缓存"被文本版盖住的扫描版"，60 秒失效：入库后不用重启也能生效
_SHADOW: dict = {"at": 0.0, "ids": set()}


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fa5]+", "", (t or "").lower())[:80]


def _shadowed_scan_ids() -> set[str]:
    """同一篇论文同时存在文本版和扫描版时，返回扫描版的 doc_id。

    实测起因（2026-11-12）：库里同时有 `1706.03762v1.pdf`（文本层 36854 字）和
    `1706.03762v1_img.pdf`（纯图片，靠 OCR 出文本）。问"多头注意力的计算复杂度"
    时，向量检索挑中了扫描版——OCR 只出段落、把 Table 1 整张丢了，于是证据里
    只剩"与单一全维单头注意力的计算成本相似"，没有 `O(n²·d)`。模型照着残缺证据
    作答，看起来像"答不出来"，其实是证据被残缺版本占了位置。

    判据用标题归一化后相等（两版标题一字不差），不依赖文件名里的 `_img` 后缀。
    """
    now = time.time()
    if now - _SHADOW["at"] < 60:
        return _SHADOW["ids"]
    ids: set[str] = set()
    try:
        with SessionLocal() as db:
            rows = db.execute(select(Document.id, Document.title, Document.is_scanned)).all()
        with_text = {_norm_title(t) for _, t, scanned in rows if not scanned and _norm_title(t)}
        ids = {doc_id for doc_id, t, scanned in rows
               if scanned and _norm_title(t) in with_text}
    except Exception:  # noqa: BLE001 去重失败就退回原始结果，不影响检索主流程
        log.debug("扫描版去重查询失败", exc_info=True)
    _SHADOW.update({"at": now, "ids": ids})
    return ids


def _drop_shadowed_scans(hits: list[Hit], doc_ids: list[str] | None) -> list[Hit]:
    """把被文本版盖住的扫描版命中剔掉。

    两种情况下不动：用户显式只勾了扫描版（他就想看那一份），或者剔完一条不剩
    （库里只有扫描版，此时它是唯一证据来源）。
    """
    shadow = _shadowed_scan_ids()
    if not shadow:
        return hits
    if doc_ids and set(doc_ids) <= shadow:
        return hits
    kept = [h for h in hits if h.doc_id not in shadow]
    if not kept:
        return hits
    if len(kept) < len(hits):
        log.debug("检索剔除扫描版重复文献 %d 条（同标题已有文本版）", len(hits) - len(kept))
    return kept


# 数值/参数类提问：这类问题的答案极大概率落在表格里（复杂度、超参、BLEU、GPU 数）
_NUMERIC_HINT = re.compile(
    r"(多少|几块|几个|几层|几倍|维度|尺寸|参数量|超参|复杂度|数量|比例|占比|分数|准确率|"
    r"BLEU|F1|GPU|显存|耗时|成本|延迟|吞吐|对比|比较|差异)",
    re.IGNORECASE,
)
# 显式问参考文献/引用的问句，才把 kind=="reference" 当主证据；
# 否则降权参考文献块，防止问"本文作者/方法"时捞出第 10 页别人论文的参考文献条目。
_REF_INTENT = re.compile(r"(参考文献|引用|引文|references?\b|cited\b|citation|bibliography)", re.I)


_NOISE_CHUNK_RE = re.compile(
    r"^\s*(?:"
    r"arXiv:\s*\d{4}\.\d{4,5}(?:v\d+)?(?:\s*\[[^\]]+\])?(?:\s+\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})?"
    r"|preprint\.?\s*(?:under review|work in progress)\.?"
    r"|under review as a conference paper.*"
    r"|published as a conference paper.*"
    r"|journal of\s+latex\s+class\s+files.*"
    r"|proceedings of the\s+.*"
    r")\s*$",
    re.I,
)


def _is_noise_hit(h: Hit) -> bool:
    """过滤非正文页面噪音（arXiv 侧边水印、Preprint 页脚、期刊页眉、极短碎片）。"""
    txt = (h.text or "").strip()
    if len(txt) < 15:
        return True
    if len(txt) <= 140 and _NOISE_CHUNK_RE.match(txt):
        return True
    # 竖排被拆开的 arXiv 水印（如 "arXiv:2106.02277v1 [cs.CV] 4 Jun 2021"）
    if len(txt) <= 90 and re.search(r"\barXiv:\s*\d{4}\.\d{4,5}", txt, re.I) and h.kind != "reference":
        return True
    return False


def _drop_noise_hits(hits: list[Hit]) -> list[Hit]:
    kept = [h for h in hits if not _is_noise_hit(h)]
    return kept if kept else hits


def _demote_references(hits: list[Hit], query: str, top_k: int) -> list[Hit]:
    if not hits or _REF_INTENT.search(query or ""):
        return hits
    non_ref = [h for h in hits if h.kind != "reference"]
    ref = [h for h in hits if h.kind == "reference"]
    if not ref or len(non_ref) < max(1, min(top_k, 2)):
        return hits
    for h in ref:
        h.score = h.score * 0.35
    return non_ref + ref


def _ensure_table_candidates(query: str, hits: list[Hit], doc_ids: list[str] | None,
                             limit: int = 8) -> list[Hit]:
    """数值类问题额外补一批表格块进候选池。

    为什么需要单独一条通道：表格标题（含 complexity / BLEU / hyperparameter 这类词）
    常被切块规则留在表格块里，而正文段落在讲同一件事时会反复出现这些词，于是
    表格在 BM25 和向量两路都被正文压住——实测 Table 1 排第 55 名。
    候选池扩大能把它捞回来，但那是"碰运气"；这里直接按 kind 过滤再排一次名，
    让"问数值"的问题必然带上几张表，重排模型才有材料可挑。

    只在数词/参数类问句上启用，且候选里表格不足 3 条时才补，
    避免把"这篇论文讲了什么"这种宽泛问题也塞满表格。
    """
    if not hits or not _NUMERIC_HINT.search(query):
        return hits
    if sum(1 for h in hits if h.kind == "table") >= 3:
        return hits

    try:
        bm25, ids = _get_bm25(doc_ids)
        chunks, names = _load_corpus(doc_ids)
        if len(chunks) != len(ids):
            return hits
        have = {h.chunk_id for h in hits}
        by_id = {c.id: (i, c) for i, c in enumerate(chunks)}

        # 两路都要看：中文问句问英文表格时 BM25 命中的是 0（"复杂度" vs "complexity"），
        # 只有向量分能把表挑出来；反过来术语型提问（"BLEU 41.16"）BM25 更准。
        sparse = bm25.scores(tokenize(query))
        dense = dict(get_store().search(
            embed_query(query), doc_ids, top_k=200,
            column="local" if runtime.is_offline() else "embedding"))

        scored: list[tuple[float, float, int]] = []
        for cid, (i, c) in by_id.items():
            if c.kind != "table" or cid in have:
                continue
            d = float(dense.get(cid, 0.0))
            s = float(sparse[i])
            if d <= 0 and s <= 0:
                continue
            # 归一到 0–1 再相加：向量余弦 0.5–0.8 与 BM25 的几十，量纲差两个数量级
            scored.append((d + min(s / 40.0, 1.0) * 0.5, s, i))
        scored.sort(key=lambda x: -x[0])

        extra: list[Hit] = []
        for _, s, i in scored[:limit]:
            c = chunks[i]
            extra.append(
                Hit(
                    chunk_id=c.id, doc_id=c.doc_id, doc_name=names.get(c.doc_id, c.doc_id),
                    page=c.page, bbox=c.bbox, text=c.text, section_path=c.section_path,
                    kind=c.kind, score=s, sparse_score=s, idx=int(c.idx),
                )
            )
        if extra:
            log.debug("表格定向补召回 %d 条（问句含数值意图）", len(extra))
            return hits + extra
    except Exception:  # noqa: BLE001 补召回失败不能影响主链路
        log.debug("表格定向补召回失败", exc_info=True)
    return hits


def _ensure_table_slot(query: str, final: list[Hit], pool: list[Hit], top_k: int) -> list[Hit]:
    """数值类问题的证据里，保证至少有一张表。

    cross-encoder 判的是"这段文字像不像在回答问题"，而表格的字面观感很差
    （一堆列名和符号），所以它总输给"顺着讲这件事"的正文段落——哪怕答案
    就在表格里。实测「多头注意力的计算复杂度」重排 top1 是公式块（0.952），
    Table 1 连前 8 都进不去，模型只能回答"证据未给出"。

    这里不跟重排较劲，而是留一个位置：问数值时，如果 8 条证据里一张表都没有，
    就用候选池里分数最高的表格块替掉最后一条。代价是 1/8 的证据位，
    换来"数值题不再空手而归"。
    """
    if not _NUMERIC_HINT.search(query) or not pool:
        return final
    if any(h.kind == "table" for h in final):
        return final
    best = next((h for h in pool if h.kind == "table"), None)
    if best is None:
        return final
    if len(final) < top_k:
        return final + [best]
    out = list(final)
    out[-1] = best
    log.debug("数值题补一个表格位：p%d %s", best.page, best.text[:40])
    return out


def search_with_rerank(query: str, doc_ids: list[str] | None = None, top_k: int | None = None,
                       stitch_n: int = 3, profile: dict | None = None,
                       multi: bool = False, raw_query: str | None = None) -> list[Hit]:
    """召回 → 重排。优先用重排模型，不可用时用「关键词覆盖率 + 位置先验」兜底。

    候选池为什么是 top_k×4（而不是原来的 ×2）：cross-encoder 是唯一能把
    "字面不相关但语义对口"的段落捞上来的环节，而它只能重排喂进去的东西。
    实测「多头注意力的计算复杂度」这道题，含答案的 Table 1 在两路召回里都排
    第 55 名——候选池只有 16 条时它永远见不到重排模型，答案只能写"证据未给出"；
    候选池放到 40 条后它进了重排，得分 0.573 排到第一（详见缺陷 D-67）。
    代价是重排 token 约 ×2.5，单次调用约多花 0.001 元、多 100–200ms。

    `stitch_n` 是"给前 n 条补一个同页邻块"的条数。它默认 3 是历史行为，
    但调用方现在按问题类型给：数值题给 0（答案就在那一行，补出来的邻块只是
    表格的下一行，白占 prompt），对比题给 3。总量控制不住的话，top_k=5
    实际会变成 8 条，自适应就失去意义了。
    """
    prof = profile if profile is not None else {}
    _t = time.perf_counter()
    top_k = top_k or settings.top_k
    cand_n = max(top_k * 4, 40)
    # multi=True 时走三路异构召回：`query` 是改写后的检索式（用于重排与展示），
    # `raw_query` 是用户原话（词法路和结构路要走原话，改写会把术语磨平）。
    if multi:
        hits = search_multi(raw_query or query, doc_ids, top_k=cand_n, expanded=query)
    else:
        hits = search(query, doc_ids, top_k=cand_n, profile=prof)
    prof["recall_ms"] = round((time.perf_counter() - _t) * 1000, 1)
    prof["candidates"] = len(hits)
    if not hits:
        return []

    hits = _drop_shadowed_scans(hits, doc_ids)
    hits = _drop_noise_hits(hits)
    hits = _ensure_table_candidates(query, hits, doc_ids)

    # 重排多要一些：后面要从中挑"分数最高的表格"补位，只拿 8 条往往里面没有表
    _t = time.perf_counter()
    remote = _api_rerank(query, hits, min(max(top_k * 3, 24), len(hits)))
    prof["rerank_ms"] = round((time.perf_counter() - _t) * 1000, 1)
    prof["rerank_hits"] = len(remote or [])
    prof["rerank_by"] = "api" if remote else "local" 
    if remote:
        remote = _demote_references(remote, query, top_k)
        final = _ensure_mentioned_docs(remote[:top_k], query, top_k, doc_ids, pool=remote)
        # 补位用的表格池：优先用重排给过分数的，其次退回召回阶段的词法分。
        # 不能只从 remote 里挑——实测 Table 1 在重排前 24 名之外，
        # 只认 remote 的话这条规则等于没生效（D-67 复测发现的第二轮问题）。
        r_score = {h.chunk_id: h.score for h in remote}
        tables = sorted(
            (h for h in hits if h.kind == "table"),
            key=lambda h: r_score.get(h.chunk_id, 0) * 1000 + h.sparse_score,
            reverse=True,
        )
        final = _ensure_table_slot(query, final, tables or remote, top_k)
        scoped = _stitch(final, stitch_n) if stitch_n else final
        scoped = _stitch_prev_context(scoped, max_extra=2)
        return _drop_noise_hits(_scope_hits(scoped, doc_ids))

    q_tokens = set(tokenize(query))
    max_sparse = max((h.sparse_score for h in hits), default=0.0) or 1.0

    def local_score(h: Hit) -> float:
        body = set(tokenize(h.text))
        cover = len(q_tokens & body) / max(len(q_tokens), 1)
        sparse_norm = min(h.sparse_score / max_sparse, 1.0)
        # 摘要/前几页信息密度更高；图表块在"具体数值"类问题上更可能有答案
        prior = 1.05 if h.page <= 5 else 1.0
        kind_bonus = 1.12 if h.kind in ("table", "figure") else 1.0
        return (0.6 * cover + 0.4 * sparse_norm) * prior * kind_bonus

    reranked = sorted(hits, key=local_score, reverse=True)
    for h in reranked:
        h.score = local_score(h)
    reranked = _demote_references(reranked, query, top_k)
    out = _ensure_mentioned_docs(reranked[:top_k], query, top_k, doc_ids, pool=reranked)
    out = _ensure_table_slot(query, out, reranked, top_k)
    scoped = _stitch(out, stitch_n) if stitch_n else out
    scoped = _stitch_prev_context(scoped, max_extra=2)
    return _drop_noise_hits(_scope_hits(scoped, doc_ids))


# ---------------- 三路异构召回（Agent 协作层）----------------
# 为什么是"三路"而不是让模型自己多轮追问：
# 本机 3B 一次作答约 10s，串两次就是 20s，演示时观众以为卡死；而且 3B 自己
# 判断"该换个检索式"并不可靠。三路的意义是**把三种不同的看问题方式并行摆出来**，
# 各自在自己的分数空间里排序，再用 RRF 合并——每个通道的输入空间不同，
# 这才是"异构"，而不是同一个检索器重跑三次。
#
# 代价几乎为零：语料（_load_corpus）和倒排（_get_bm25）都带缓存，
# 三路只多算一次 BM25 打分（本地 numpy）和一次向量查询（本来就要发）。
_SECTION_RULES: list[tuple[re.Pattern, tuple[str, ...]]] = [
    # 位置型提问：答案在论文的固定章节里，不该靠字面相似度去猜
    (re.compile(r"(实验|数据集|训练|超参|学习率|批次|轮数|优化器|消融|实现细节|设置)"),
     ("experiment", "experimental", "setup", "implementation",
      "training", "hyperparam", "ablation", "pre-train")),
    (re.compile(r"(结果|性能|准确率|分数|指标|效果|提升|benchmark|BLEU)", re.IGNORECASE),
     ("result", "evaluation", "performance", "benchmark", "metric")),
    (re.compile(r"(方法|模型结构|架构|算法|机制|怎么实现|框架)"),
     ("method", "approach", "architecture", "model", "algorithm", "framework")),
    (re.compile(r"(局限|不足|缺点|未来工作|改进方向)"),
     ("limitation", "discussion", "future", "weakness")),
    (re.compile(r"(结论|总结)"), ("conclusion", "summary")),
    (re.compile(r"(相关工作|研究现状|背景)"), ("related work", "background", "introduction")),
]

# 附录章节（"A xxx"/"B. xxx"/"Appendix"）同名词命中时降权：
# 问"实验结果"会同时命中正文 Results 和附录 "E Full Experimental Results"，
# 后者动辄几千块，不压一下会把正文挤出候选池。
_APPENDIX_RE = re.compile(r"^(?:[A-Z]\s|[A-Z]\.|appendix)", re.IGNORECASE)


def _section_targets(query: str) -> tuple[str, ...]:
    """问题 → 该去哪些章节找。纯规则表，零模型调用。"""
    hits: list[str] = []
    for pat, words in _SECTION_RULES:
        if pat.search(query):
            hits.extend(w for w in words if w not in hits)
    return tuple(hits)


def _structural_hits(query: str, doc_ids: list[str] | None, top_k: int) -> list[Hit]:
    """结构路：只在章节名命中的块里排序。

    这一路救的是"问参数却检到引言"的经典失败：BM25 和向量都会命中正文里
    顺带提到该术语的句子，而正确答案在 Experiments 章节。
    """
    targets = _section_targets(query)
    if not targets:
        return []

    bm25, id_list = _get_bm25(doc_ids)
    chunks, names = _load_corpus(doc_ids)
    if not id_list or len(chunks) != len(id_list):
        return []

    sparse = bm25.scores(tokenize(query))
    cand: list[tuple[float, str]] = []
    for i, c in enumerate(chunks):
        sec = (c.section_path or "").lower()
        if not sec or not any(t in sec for t in targets):
            continue
        # 附录降权而不是直接排除：有些论文把关键超参只放在附录里
        w = 0.5 if _APPENDIX_RE.match(c.section_path or "") else 1.0
        cand.append((float(sparse[i]) * w - i * 1e-6, c.id))

    if not cand:
        return []
    cand.sort(reverse=True)

    by_id = {c.id: c for c in chunks}
    out: list[Hit] = []
    for score, cid in cand[:top_k]:
        c = by_id.get(cid)
        if c is None:
            continue
        out.append(Hit(
            chunk_id=c.id, doc_id=c.doc_id, doc_name=names.get(c.doc_id, c.doc_id),
            page=c.page, bbox=c.bbox, text=c.text, section_path=c.section_path,
            kind=c.kind, score=score, sparse_score=score, idx=int(c.idx),
        ))
    return out


def _rrf_merge(routes: list[tuple[float, list[Hit]]], top_k: int, k: int = 60) -> list[Hit]:
    """多路名次融合。`routes` 是 (权重, 该路结果)，权重体现可信度差异。

    只用名次不用分数：三路的分数量纲完全不同（BM25 可能是 12.7，向量余弦是
    0.63，结构路是带降权的 BM25），加权求和必须调三个权重且换语料就失效。
    RRF 只看"排第几"，天然可比。

    为什么不给每路同权（实测教训）：K 路（alpha=0.25）与 S 路（alpha=0.75）的
    top-8 零重合——两套排序完全分裂。等权融合会把单路 alpha=0.6 已经调好的
    精准排名打散：BLEU 那道题裸召回从第 1 名掉到第 3 名。主路给 2.0 的权重后，
    "原本答得对的"不会被稀释，其余三路只负责补它没捞到的东西。
    """
    score: dict[str, float] = {}
    best: dict[str, Hit] = {}
    support: dict[str, int] = {}

    for weight, hits in routes:
        for rank, h in enumerate(hits):
            cid = h.chunk_id
            score[cid] = score.get(cid, 0.0) + weight / (k + rank + 1)
            support[cid] = support.get(cid, 0) + 1
            prev = best.get(cid)
            # 保留各通道里分数最高的那份 Hit：后续表格补位要看 sparse_score
            if prev is None or h.score > prev.score:
                best[cid] = h

    # 多路共识加成：两路以上独立召回同一块，可信度更高
    for cid, n in support.items():
        if n >= 2:
            score[cid] *= 1.0 + 0.12 * (n - 1)

    ordered = sorted(score.items(), key=lambda kv: -kv[1])
    out: list[Hit] = []
    seen_page: set[tuple[str, int]] = set()
    for cid, sc in ordered:
        h = best[cid]
        h.score = round(float(sc), 6)
        key = (h.doc_id, h.page)
        # 同页去重与单路检索保持一致：只压正文块，图表是独立被引对象
        if h.kind == "text" and key in seen_page and len(out) >= top_k:
            continue
        seen_page.add(key)
        out.append(h)
        if len(out) >= top_k:
            break
    return out


def search_multi(
    query: str,
    doc_ids: list[str] | None = None,
    top_k: int | None = None,
    expanded: str | None = None,
) -> list[Hit]:
    """三路异构召回 → RRF 融合。`query` 是原问题，`expanded` 是改写后的检索式。"""
    top_k = top_k or settings.top_k
    n = max(top_k * 3, 30)
    exp = expanded or query

    # 为什么串行而不是并行：热态单次检索 33ms，四路并行最多省 100ms，对一条
    # 10s 的问答链路毫无意义；而向量库客户端（Chroma）不是线程安全的，并发调用
    # 会打断连接并静默降级到 SQLite 后端——检索质量悄悄下降，且只在日志里留一
    # 行 warning（实测踩过）。稳定性优于这点微优化。
    routes: list[tuple[float, list[Hit], str]] = []
    lanes = (
        # 主路必须用与单路完全相同的 top_k 调用。用 n（3×top_k）取回来再切前
        # top_k 条并不等价：search 内部的同页去重、表格补位都按 top_k 计算，
        # 取宽一点会让前几条的顺序轻微变化——那就是"零回归"承诺的漏洞。
        (2.0, "main", lambda: search(exp, doc_ids, top_k, None)),
        # 词法：alpha=0，纯 BM25 排序。术语、编号、专有名词只有精确匹配才靠得住，
        # 掺一点向量进来就会把"字面精确"的优势削掉。
        (0.9, "k", lambda: search(query, doc_ids, n, 0.0)),
        # 语义：alpha=1，纯向量排序。口语化提问（"这东西怎么省显存的"）字面完全
        # 对不上，只有向量能召回到。
        (0.9, "s", lambda: search(exp, doc_ids, n, 1.0)),
        # 结构：只在章节名命中的块里排序
        (0.9, "t", lambda: _structural_hits(query, doc_ids, n)),
    )
    for w, name, fn in lanes:
        try:
            got = fn()
        except Exception as exc:  # noqa: BLE001 单路失败不拖垮整条检索
            log.warning("检索通道 %s 失败，忽略该路：%s", name, exc)
            got = []
        if got:
            routes.append((w, got, name))

    if not routes:
        return []
    if len(routes) == 1:
        return routes[0][1][:top_k]
    return _merge_keep_main(routes, top_k)


def _merge_keep_main(routes: list[tuple[float, list[Hit], str]], top_k: int) -> list[Hit]:
    """主路全保留 + 补充通道只追加到尾部。

    这里的策略是被数据打回来的第三版。演进过程值得记下：

    1. 纯 RRF 等权融合：主路本来排第 1 的答案被稀释到第 3。理由是 K 路
       （alpha=0.25）与 S 路（0.75）的 top-8 零重合——两套排序完全分裂，
       等权平均等于对同一个问题求均值。
    2. 主路保留前一半、其余名额给补充通道：在 top_k=5 时只留主路前 2 条，
       把主路排第 3-5 的正确答案直接挤掉了。实测 R@5 从 65% 掉到 55%——
       三路比单路更差，等于花钱买了个负优化。
    3. 就是现在这版：主路一条不动，补充通道只往后追加，只在主路条数不够
       时才会露出。零回归是硬约束，召回池的宽度另算。

    代价要说清楚：top_k 之内 multi 与单路完全一致，三路真正的价值只剩
    "主路返回条数不足时兜底"和"候选池扩大"。这也是为什么 `retrieval_multi`
    默认关闭——它在当前语料上没有可测的正收益。
    """
    main = routes[0][1]
    out: list[Hit] = list(main[:top_k])
    seen = {h.chunk_id for h in out}
    if len(out) >= top_k:
        return out

    extras = [(w, hits) for w, hits, name in routes if name != "main"]
    if extras:
        for h in _rrf_merge(extras, top_k * 3):
            if h.chunk_id in seen:
                continue
            seen.add(h.chunk_id)
            out.append(h)
            if len(out) >= top_k:
                break
    return out
