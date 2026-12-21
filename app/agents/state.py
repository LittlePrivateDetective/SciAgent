"""LangGraph 共享状态定义。

所有节点都是 SciState -> SciState 的纯函数，状态里只放数据不放连接，
这样任何一步都能单独重放/单测，也便于把 trace 落库做过程回放。
"""
from __future__ import annotations

from typing import TypedDict


class SciState(TypedDict, total=False):
    task_id: str
    goal: str
    mode: str                 # qa / compare / survey / review
    thinking: bool | None     # 本次任务是否开思维链；None=跟随后台全局设置
    doc_ids: list[str]
    plan: list[dict]
    cursor: int
    evidence: list[dict]
    draft: str
    answer: str
    answer_rendered: str
    citations: list[dict]
    verify: dict
    retries: int
    need_replan: bool
    replan_reason: str
    gap_queries: list[str]
    user_locked_single: bool
    expanded_query: str
    intent: str
    reflections: list[str]
    trace: list[dict]
    lessons_used: list[str]
    retrieval_query: str
    plan_reasoning: str
    confidence: str
    missing: str
    # 答案由确定性规则/数据库元数据直接得出（作者名单、矩阵参数计算）。
    # 审稿节点必须跳过：它只能看见证据片段，改这个方向的答案一定是改错。
    deterministic: bool
    review: dict
    reflection: dict
    middleware_metrics: dict
    error: str
