"""进程内的短时缓存：问答结果复用。

为什么需要：演示与评审的场景里，同一个问题经常被连着问两三遍（换个人点一次、
刷新一次页面）。每次重跑一遍完整链路要 3–16 秒，还要付一次模型调用费；
而同一个问题在同一份语料上的答案在几分钟内不会变。

为什么不用 Redis：这是个单进程部署的作品，多一个外部依赖就多一个"评审机器上
起不来"的理由。进程内 LRU 够用，进程重启自然失效，也不会留下"改了参数但缓存
还是旧的"那种幽灵问题。

三条硬约束（不遵守就是 bug 制造机）：
1. **key 里必须带模型与检索参数**——否则在后台把 trans_model 从 qwen-flash 换成
   qwen3.8-max，提问仍返回旧模型的答案，"改参数不生效"这种问题最难查。
2. **key 里必须带库规模**——上传新文献后，同一个问题本该命中新证据，
   只按问题做 key 会让新文献"怎么都搜不到"。
3. **mock 模式不缓存**——测试用例（api_params_effect）靠"改参数→行为变"来验证，
   mock 下缓存会把断言全搞坏。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any

from app.core.logger import get_logger

log = get_logger(__name__)

MAX_ITEMS = 200


class TTLCache:
    """带容量上限的 TTL 字典。get 命中会刷新 LRU 次序（但不续期）。"""

    def __init__(self, ttl: int = 600, max_items: int = MAX_ITEMS) -> None:
        self.ttl = max(0, int(ttl))
        self.max_items = max(1, int(max_items))
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        if self.ttl <= 0:
            return None
        with self._lock:
            item = self._data.get(key)
            if not item:
                self.misses += 1
                return None
            ts, val = item
            if time.time() - ts > self.ttl:
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return val

    def put(self, key: str, val: Any) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            self._data[key] = (time.time(), val)
            self._data.move_to_end(key)
            while len(self._data) > self.max_items:
                self._data.popitem(last=False)

    def clear(self) -> int:
        with self._lock:
            n = len(self._data)
            self._data.clear()
            self.hits = self.misses = 0
        return n

    def stats(self) -> dict:
        with self._lock:
            total = self.hits + self.misses
            return {
                "items": len(self._data),
                "ttl_s": self.ttl,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
            }


def make_key(**parts: Any) -> str:
    """稳定 key：字典按键排序，避免同一组参数因顺序不同算出两个 key。"""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# 问答缓存。构造时 ttl=0（等价关闭），真正生效的 TTL 每次调用前从后台参数同步——
# 后台把 ANSWER_CACHE_TTL 从 600 改成 0，下一问就必须真的不用缓存，
# 而不是等进程重启（否则"改参数不生效"又会变成一次排查）。
answer_cache = TTLCache(ttl=0)


def answer_ttl() -> int:
    """把后台参数同步到缓存实例上；归零时顺手清空，避免关闭后还留着旧数据。"""
    from app.core.config import settings

    ttl = int(getattr(settings, "answer_cache_ttl", 0) or 0)
    if answer_cache.ttl != ttl:
        answer_cache.ttl = ttl
        if ttl <= 0:
            answer_cache.clear()
    return ttl


# ---------------- 严格作用域隔离语义缓存（ScopedSemanticCache） ----------------
import math
import re

_SEM_NUM_RE = re.compile(r"\d+(?:\.\d+)?%?")
_SEM_ENT_RE = re.compile(r"\b[A-Z][A-Za-z0-9\-]{1,}\b")
_SEM_CONTRAST_GROUPS = (
    ("训练", "推理", "微调", "预训练"),
    ("优点", "缺点", "优势", "局限", "不足"),
    ("单篇", "跨篇", "多篇"),
    ("本地", "云端"),
    ("前向", "反向"),
    ("最大", "最小", "最高", "最低"),
    ("增加", "减少", "提升", "降低"),
)


def _sem_signature(query: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """提取不可放宽的硬约束签名：数字集合 + 专有缩写集合 + 关键对立限定词。"""
    q = query or ""
    nums = frozenset(_SEM_NUM_RE.findall(q))
    ents = frozenset(m.group(0).lower() for m in _SEM_ENT_RE.finditer(q))
    mods = frozenset(
        w for grp in _SEM_CONTRAST_GROUPS for w in grp if w in q
    )
    return nums, ents, mods


def _char_vec(text: str) -> dict[str, float]:
    """轻量字符 bi-gram / 词元向量（零外部模型依赖，支持外部传入 dense 向量）。"""
    s = re.sub(r"\s+", "", (text or "").lower())
    v: dict[str, float] = {}
    for i in range(max(len(s) - 1, 0)):
        bg = s[i : i + 2]
        v[bg] = v.get(bg, 0.0) + 1.0
    for w in re.findall(r"[a-z0-9]{2,}", (text or "").lower()):
        v[w] = v.get(w, 0.0) + 1.5
    norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {k: val / norm for k, val in v.items()}


def _cos_sparse(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


def _cos_dense(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


class ScopedSemanticCache:
    """严格作用域隔离的语义缓存。

    防误命中四重锁：
    1. scope_key 严格隔离（doc_ids / route / model / thinking / mode / corpus_fp 必须全等）；
    2. 向量相似度 >= threshold（默认 0.94）；
    3. 数字集合硬一致（Top-1 != Top-5）；
    4. 专有缩写与对立限定词硬一致（“训练显存”绝不命中“推理显存”）。
    """

    def __init__(self, ttl: int = 600, max_per_scope: int = 40, threshold: float = 0.94) -> None:
        self.ttl = max(0, int(ttl))
        self.max_per_scope = max(1, int(max_per_scope))
        self.threshold = float(threshold)
        self._buckets: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.guard_blocks = 0

    def get(self, scope_key: str, query: str, vec: list[float] | None = None) -> tuple[Any | None, float]:
        if self.ttl <= 0:
            return None, 0.0
        now = time.time()
        sig = _sem_signature(query)
        svec = None if vec else _char_vec(query)
        best_val = None
        best_sim = 0.0
        blocked = False
        with self._lock:
            items = self._buckets.get(scope_key) or []
            alive = [it for it in items if now - it["ts"] <= self.ttl]
            self._buckets[scope_key] = alive
            for it in alive:
                sim = _cos_dense(vec, it["vec"]) if (vec and it["vec"]) else _cos_sparse(svec or _char_vec(query), it["svec"])
                if sim < self.threshold:
                    continue
                if it["sig"] != sig:
                    blocked = True
                    continue
                if sim > best_sim:
                    best_sim = sim
                    best_val = it["val"]
            if best_val is not None:
                self.hits += 1
                return best_val, round(best_sim, 4)
            if blocked:
                self.guard_blocks += 1
            self.misses += 1
            return None, 0.0

    def put(self, scope_key: str, query: str, val: Any, vec: list[float] | None = None) -> None:
        if self.ttl <= 0:
            return
        entry = {
            "ts": time.time(),
            "query": query,
            "sig": _sem_signature(query),
            "vec": list(vec) if vec else None,
            "svec": _char_vec(query),
            "val": val,
        }
        with self._lock:
            bucket = self._buckets.setdefault(scope_key, [])
            bucket.append(entry)
            if len(bucket) > self.max_per_scope:
                del bucket[: len(bucket) - self.max_per_scope]

    def clear(self) -> int:
        with self._lock:
            n = sum(len(v) for v in self._buckets.values())
            self._buckets.clear()
            self.hits = self.misses = self.guard_blocks = 0
            return n

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "scopes": len(self._buckets),
                "items": sum(len(v) for v in self._buckets.values()),
                "threshold": self.threshold,
                "hits": self.hits,
                "misses": self.misses,
                "guard_blocks": self.guard_blocks,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
            }


semantic_cache = ScopedSemanticCache(ttl=600)
