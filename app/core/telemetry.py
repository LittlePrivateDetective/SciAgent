"""轻量进程内 AI 可观测性埋点（环形缓冲，零外部依赖）。

记录每次问答的：路由（cloud/local/mock）、检索/重排/生成耗时、CRAG 门控状态、
邻接块扩展数量、GraphRAG 增强状态、AVL 核验修正数、缓存命中类型（exact/semantic/miss）。
供后台与 `/api/system/ai-telemetry` 实时查询，不落盘、不拖慢主链路。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any


class AITelemetry:
    def __init__(self, maxlen: int = 200) -> None:
        self._buf: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        route: str = "cloud",
        model: str = "",
        intent: str = "qa",
        recall_ms: float = 0.0,
        rerank_ms: float = 0.0,
        llm_ms: float = 0.0,
        total_ms: float = 0.0,
        crag_status: str = "sufficient",
        neighbor_added: int = 0,
        graph_added: int = 0,
        avl_issues: int = 0,
        avl_fixed: bool = False,
        cache_hit: str = "miss",
    ) -> None:
        entry = {
            "ts": round(time.time(), 2),
            "route": route,
            "model": model,
            "intent": intent,
            "recall_ms": round(float(recall_ms), 1),
            "rerank_ms": round(float(rerank_ms), 1),
            "llm_ms": round(float(llm_ms), 1),
            "total_ms": round(float(total_ms), 1),
            "crag_status": crag_status,
            "neighbor_added": int(neighbor_added),
            "graph_added": int(graph_added),
            "avl_issues": int(avl_issues),
            "avl_fixed": bool(avl_fixed),
            "cache_hit": cache_hit,
        }
        with self._lock:
            self._buf.append(entry)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def summary(self, recent: int = 10) -> dict[str, Any]:
        with self._lock:
            items = list(self._buf)
        n = len(items)
        if not n:
            return {
                "count": 0,
                "avg_total_ms": 0.0,
                "p50_total_ms": 0.0,
                "cache": {"exact": 0, "semantic": 0, "miss": 0, "hit_rate": 0.0},
                "crag": {"sufficient": 0, "ambiguous": 0, "insufficient": 0},
                "avl": {"issues_total": 0, "fixed_count": 0},
                "routes": {},
                "recent": [],
            }
        totals = sorted(x["total_ms"] for x in items)
        p50 = totals[n // 2]
        exact = sum(1 for x in items if x["cache_hit"] == "exact")
        sem = sum(1 for x in items if x["cache_hit"] == "semantic")
        miss = n - exact - sem
        crag_counts = {
            k: sum(1 for x in items if x["crag_status"] == k)
            for k in ("sufficient", "ambiguous", "insufficient")
        }
        routes: dict[str, int] = {}
        for x in items:
            routes[x["route"]] = routes.get(x["route"], 0) + 1
        return {
            "count": n,
            "avg_total_ms": round(sum(totals) / n, 1),
            "p50_total_ms": round(p50, 1),
            "avg_recall_ms": round(sum(x["recall_ms"] for x in items) / n, 1),
            "avg_llm_ms": round(sum(x["llm_ms"] for x in items) / n, 1),
            "cache": {
                "exact": exact,
                "semantic": sem,
                "miss": miss,
                "hit_rate": round((exact + sem) / n, 3),
            },
            "crag": crag_counts,
            "avl": {
                "issues_total": sum(x["avl_issues"] for x in items),
                "fixed_count": sum(1 for x in items if x["avl_fixed"]),
            },
            "neighbor_window_added": sum(x["neighbor_added"] for x in items),
            "graph_rag_added": sum(x["graph_added"] for x in items),
            "routes": routes,
            "recent": items[-recent:],
        }


ai_telemetry = AITelemetry()
