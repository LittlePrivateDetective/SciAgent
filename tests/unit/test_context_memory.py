"""上下文记忆增强单元测试：滚动增量摘要、文献实体锚点、路由自适应预算、Lesson 相关性排序。"""
from __future__ import annotations

from app.agents.middleware import ContextGuardMiddleware, ConversationSummaryMiddleware
from app.agents.nodes import _load_lessons, load_user_memories, save_user_memory
from app.db.models import Lesson, Memory
from app.db.session import SessionLocal


def test_incremental_summary_and_entity_anchors(monkeypatch):
    mw = ConversationSummaryMiddleware(trigger_tokens=100, keep_messages=2, local_trigger_tokens=50, local_keep_messages=2)

    class _FakeGW:
        def route(self):
            return "mock"

    monkeypatch.setattr("app.core.llm.gateway", _FakeGW())

    h1 = [
        {"role": "user", "content": "请介绍《FlashAttention》的核心显存优化机制，尤其是 IO-awareness。" + "说明" * 30},
        {"role": "assistant", "content": "FlashAttention 通过分块计算减少 HBM 读写开销。" + "细节" * 30},
        {"role": "user", "content": "那 BERT 呢？"},
        {"role": "assistant", "content": "BERT 采用双向 Transformer 编码器预训练。"},
    ]
    out1, m1 = mw.compress(h1, route="cloud")
    assert m1["triggered"] is True
    assert m1["incremental"] is False
    assert "FlashAttention" in m1["cited_entities"]
    assert "涉及文献/实体：" in out1[0]["content"]

    # 新增 1 轮（滑出 1 条旧消息），应命中滚动增量合并而非全量重算
    h2 = h1 + [{"role": "user", "content": "对比一下两者的复杂度"}]
    out2, m2 = mw.compress(h2, route="cloud")
    assert m2["triggered"] is True
    assert m2["incremental"] is True
    assert len(out2) == 3  # 1 system summary + 2 recent


def test_route_aware_budgets():
    cmw = ConversationSummaryMiddleware(trigger_tokens=4000, keep_messages=6, local_trigger_tokens=1500, local_keep_messages=4)
    assert cmw.effective_params("cloud") == (4000, 6, 600)
    assert cmw.effective_params("local") == (1500, 4, 400)

    cg = ContextGuardMiddleware()
    assert cg.effective_budgets("cloud") == (24_000, 3_000)
    assert cg.effective_budgets("local") == (6_000, 1_800)

    st = {
        "_route": "local",
        "evidence": [{"text": "A" * 2500}, {"text": "B" * 2500}, {"text": "C" * 2500}],
    }
    st = cg.before_node("answer", st)
    assert len(st["evidence"][0]["text"]) <= 1801
    assert st["middleware_metrics"]["context_guard"]["trimmed_chunks"] >= 1


def test_lesson_relevance_ranking_and_memory_roundtrip():
    with SessionLocal() as db:
        l1 = Lesson(scene="qa", error_type="formula_err_t", action="处理 softmax 归一化公式时必须保留温度系数。", weight=99.0, hits=999)
        l2 = Lesson(scene="qa", error_type="table_err_t", action="读取 PPO 表格超参数时必须核对列名 Horizon 和 Minibatch size。", weight=99.0, hits=0)
        db.add_all([l1, l2])
        db.commit()
        ids = (l1.id, l2.id)

    try:
        got = _load_lessons("qa", query="PPO 表格里的 Horizon 和 Minibatch size 数值是多少？", limit=3)
        assert any("PPO" in x for x in got)
        # 相关性更高的 table_err_t 应排在 hits=999 的 formula_err_t 前面
        idx_t = next((i for i, x in enumerate(got) if "table_err_t" in x), 99)
        idx_f = next((i for i, x in enumerate(got) if "formula_err_t" in x), 99)
        assert idx_t < idx_f
    finally:
        with SessionLocal() as db:
            for lid in ids:
                obj = db.get(Lesson, lid)
                if obj:
                    db.delete(obj)
            db.commit()

    save_user_memory("_test_pref_style", "偏好表格对比", kind="preference")
    try:
        mems = load_user_memories(limit=5)
        assert mems.get("_test_pref_style") == "偏好表格对比"
    finally:
        with SessionLocal() as db:
            obj = db.get(Memory, "_test_pref_style")
            if obj:
                db.delete(obj)
                db.commit()
