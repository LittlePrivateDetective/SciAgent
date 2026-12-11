"""QA-P2-04：摘要语义分数来自候选与库画像，不是泛词命中。"""
import numpy as np
from app.research import discover


def test_semantic_scores_use_candidate_embeddings(monkeypatch):
    def fake_embed(texts):
        assert len(texts) == 3
        return np.asarray([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    monkeypatch.setattr("app.rag.embed.embed_texts", fake_embed)
    items = [{"title": "RAG", "summary": "retrieval"}, {"title": "Tennis", "summary": "next shot"}]
    scores = discover._semantic_scores("language model retrieval", items)
    assert scores == [1.0, 0.0]


def test_semantic_scores_empty():
    assert discover._semantic_scores("profile", []) == []


def test_domain_hierarchy_rejects_generic_transformer_negatives():
    assert not discover._domains("Next-shot prediction in tennis using a Transformer")
    assert not discover._domains("Pyramidal columns acting as attention heads in neuroscience")
    assert not discover._domains("Vocabulary-free next-event prediction on temporal graphs")
    assert discover._domains("Sparse low-rank adaptation for language model reasoning") == {"nlp", "systems"}
    assert "vision" in discover._domains("Vision Transformer for object recognition")
    assert discover._NEGATIVE_DOMAIN.search("Vocabulary-Free Next-Event Prediction on Temporal Graphs")
    assert discover._NEGATIVE_DOMAIN.search("Pyramidal Columns Acting as Attention Heads")


def test_cross_discipline_recommendation_does_not_drop_non_ai_libraries(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.models import Base, Document

    # 1) 动态负向域：AI 库拦住 fMRI/neuroscience，但神经科学库自己放行
    assert discover._is_negative_for_library(
        "fMRI biomarkers in biological neuroscience",
        "Attention Is All You Need transformer language model",
    ) is True
    assert discover._is_negative_for_library(
        "fMRI biomarkers in biological neuroscience",
        "Cortical visual neuroscience via ultra-high-field biological fMRI",
    ) is False

    # 2) 非 AI 文献库（量子计算，lib_domains 为空）不应被 AI 子域闸门全部误杀
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        db.add(Document(
            id="q1", filename="q1.pdf", status="ready",
            title="Surface Code Quantum Error Correction on Superconducting Qubits",
            abstract="Fault-tolerant quantum error correction with superconducting qubits and syndrome decoding.",
        ))
        db.commit()

        monkeypatch.setattr(discover, "search_arxiv", lambda *a, **kw: [{
            "arxiv_id": "2601.12345",
            "title": "Low-Overhead Quantum Error Correction for Superconducting Qubits",
            "authors": ["A. Physicist"],
            "published": "2026-01-10",
            "updated": "2026-01-10",
            "summary": "We propose a superconducting surface code decoder reducing logical qubit error rates.",
            "comment": "",
            "category": "quant-ph",
            "abs_url": "https://arxiv.org/abs/2601.12345",
            "pdf_url": "https://arxiv.org/pdf/2601.12345",
        }])
        monkeypatch.setattr(discover, "_semantic_scores", lambda prof, items: [0.82] * len(items))
        monkeypatch.setattr(discover, "_gen_reasons", lambda items, topics, titles: {
            i["arxiv_id"]: "面向超导量子比特的低开销表面码纠错译码器。" for i in items
        })

        res = discover.recommend(db, limit=4, days=180, user_id="量子计算组")
        assert res["ok"] is True
        assert res["user_id"] == "量子计算组"
        assert len(res["items"]) == 1
        assert res["items"][0]["arxiv_id"] == "2601.12345"
    finally:
        db.close()
