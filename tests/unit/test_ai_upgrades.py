"""1~6 号 AI 技术增强的单元测试：CRAG 门控、邻接块窗口、Ollama JSON Schema、GraphRAG-lite、语义缓存与可观测埋点。"""
from __future__ import annotations

from app.core.cache import ScopedSemanticCache
from app.core.telemetry import AITelemetry
from app.rag.crag import abstain_answer, assess_evidence, build_corrective_query
from app.rag.hybrid import Hit


def _hit(text: str, score: float = 0.8, kind: str = "text", doc_id: str = "d1") -> Hit:
    return Hit(
        chunk_id=f"c_{abs(hash(text))%10000}",
        doc_id=doc_id,
        doc_name="Attention Is All You Need",
        page=1,
        bbox="0,0,100,100",
        text=text,
        section_path="3 Model Architecture",
        kind=kind,
        score=score,
    )


def test_crag_sufficient_and_insufficient():
    good = [_hit("The Transformer achieves 28.4 BLEU on WMT 2014 English-to-German translation.", score=0.88)]
    r_ok = assess_evidence("Transformer 在 WMT 2014 上的 BLEU 分数是多少？", good)
    assert r_ok["status"] == "sufficient"

    bad = [_hit("We study image classification with convolutional kernels on CIFAR.", score=0.05)]
    r_bad = assess_evidence("这篇论文在 TPU v4 上的延迟和 ImageNet 准确率是多少？", bad)
    assert r_bad["status"] == "insufficient"

    ans = abstain_answer("这篇论文在 TPU v4 上的延迟是多少？", bad)
    assert "[1]" not in ans and "未提及" in ans

    corr = build_corrective_query("请问这篇论文中 FlashAttention 如何降低显存？")
    assert "flashattention" in corr.lower()


def test_scoped_semantic_cache_hit_and_guards():
    sc = ScopedSemanticCache(ttl=60, threshold=0.70)
    sc.put("scope_A", "FlashAttention 如何降低训练阶段的显存占用？", {"answer": "A"})

    # 1. 同作用域近义改写 -> 命中
    val, sim = sc.get("scope_A", "FlashAttention 是怎么降低训练阶段显存占用的？")
    assert val == {"answer": "A"} and sim >= 0.70

    # 2. 对立限定词（训练 vs 推理）-> 必须拦截，绝不误命中
    val2, _ = sc.get("scope_A", "FlashAttention 如何降低推理阶段的显存占用？")
    assert val2 is None

    # 3. 数字不同（Top-1 vs Top-5）-> 必须拦截
    sc.put("scope_A", "模型在 ImageNet 上的 Top-1 准确率是多少？", {"answer": "top1"})
    val3, _ = sc.get("scope_A", "模型在 ImageNet 上的 Top-5 准确率是多少？")
    assert val3 is None

    # 4. 作用域不同（scope_B）-> 严格隔离不命中
    val4, _ = sc.get("scope_B", "FlashAttention 如何降低训练阶段的显存占用？")
    assert val4 is None
    assert sc.stats()["guard_blocks"] >= 1


def test_ai_telemetry_summary():
    t = AITelemetry(maxlen=10)
    t.record(route="cloud", recall_ms=40, llm_ms=800, total_ms=840, crag_status="sufficient", avl_issues=1, avl_fixed=True, cache_hit="miss")
    t.record(route="local", recall_ms=20, llm_ms=0, total_ms=20, crag_status="insufficient", cache_hit="semantic")
    s = t.summary()
    assert s["count"] == 2
    assert s["cache"]["semantic"] == 1
    assert s["crag"]["insufficient"] == 1
    assert s["avl"]["fixed_count"] == 1
    assert s["routes"]["local"] == 1


def test_ollama_json_schema_payload(monkeypatch):
    from app.core.llm import LLMGateway

    captured = {}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"message": {"content": '{"title":"ok","sections":[]}'}, "model": "sciagent-3b-v5-q8"}

    class _FakeClient:
        def post(self, url, json=None, **kw):
            captured["url"] = url
            captured["json"] = json
            return _FakeResp()

    gw = LLMGateway()
    gw._client = _FakeClient()
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    res = gw._chat_ollama([{"role": "user", "content": "hi"}], json_mode=True, temperature=0.1, max_tokens=200, json_schema=schema)
    assert captured["json"]["format"] == schema
    assert res.route == "local"
