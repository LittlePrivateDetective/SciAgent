"""Phase 2 回归测试：多用户反馈隔离与 User-CF 协同过滤推荐打分。"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base
from app.research import discover


def _make_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_user_cf_recommends_similar_user_likes():
    db = _make_db()
    try:
        # alice 与 bob 都喜欢 p1、p2；bob 额外喜欢 p3、讨厌 p4
        discover.feedback(db, "2401.00001", "like", actor="alice")
        discover.feedback(db, "2401.00002", "like", actor="alice")

        discover.feedback(db, "2401.00001", "like", actor="bob")
        discover.feedback(db, "2401.00002", "like", actor="bob")
        discover.feedback(db, "2401.00003", "like", actor="bob")
        discover.feedback(db, "2401.00004", "dislike", actor="bob")

        # charlie 与 alice 品味相反，不应拉高 p5
        discover.feedback(db, "2401.00001", "dislike", actor="charlie")
        discover.feedback(db, "2401.00002", "dislike", actor="charlie")
        discover.feedback(db, "2401.00005", "like", actor="charlie")

        scores = discover.cf_scores(db, "alice")
        assert scores.get("2401.00003", 0.0) > 0.8
        assert scores.get("2401.00004", 0.0) < -0.8
        assert "2401.00005" not in scores
    finally:
        db.close()


def test_multi_user_feedback_isolation_and_list():
    db = _make_db()
    try:
        discover.feedback(db, "2401.00010", "dislike", actor="nlp_researcher")
        discover.feedback(db, "2401.00010", "like", actor="agent_researcher")

        assert "2401.00010" in discover._disliked(db, "nlp_researcher")
        assert "2401.00010" not in discover._disliked(db, "agent_researcher")

        users = discover.list_users(db)
        by_id = {u["id"]: u for u in users}
        assert by_id["nlp_researcher"]["dislike"] == 1
        assert by_id["agent_researcher"]["like"] == 1
    finally:
        db.close()
