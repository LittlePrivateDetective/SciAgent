"""阶段 2 单测：写作助手版本历史持久化（无损回退）+ 数据图表自然语言迭代修改。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import Base
from app.db.session import get_db
from app.main import app


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def _override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_write_versions_lifecycle(client: TestClient):
    # 保存 v1 初稿与 v2 修改版
    r1 = client.post("/api/write/versions", json={
        "tool_type": "outline",
        "session_key": "draft_1",
        "instruction": "初稿生成",
        "title": "Long-Doc RAG Paper",
        "payload": {"result": {"title": "Long-Doc RAG Paper", "sections": [{"key": "abstract", "text": "v1"}]}},
    })
    assert r1.status_code == 200
    v1 = r1.json()["version"]
    assert v1["version_num"] == 1

    r2 = client.post("/api/write/versions", json={
        "tool_type": "outline",
        "session_key": "draft_1",
        "instruction": "补充消融实验",
        "title": "Long-Doc RAG Paper v2",
        "payload": {"result": {"title": "Long-Doc RAG Paper v2", "sections": [{"key": "abstract", "text": "v2"}]}},
    })
    assert r2.status_code == 200
    v2 = r2.json()["version"]
    assert v2["version_num"] == 2

    # 列表按版本号递增返回
    ls = client.get("/api/write/versions?tool_type=outline&session_key=draft_1")
    assert ls.status_code == 200
    vers = ls.json()["versions"]
    assert [v["version_num"] for v in vers] == [1, 2]
    assert vers[0]["payload"]["result"]["sections"][0]["text"] == "v1"
    assert vers[1]["instruction"] == "补充消融实验"

    # 删除 v1 后仅剩 v2
    dl = client.delete(f"/api/write/versions/{v1['id']}")
    assert dl.status_code == 200
    ls2 = client.get("/api/write/versions?tool_type=outline&session_key=draft_1")
    assert len(ls2.json()["versions"]) == 1


def test_chart_natural_language_refine(client: TestClient):
    sample_csv = "Model,BLEU,Params\nTransformer,28.4,65\nBERT,34.5,110\nGPT-3,41.0,175"
    r = client.post("/api/write/chart/refine", json={
        "csv": sample_csv,
        "kind": "bar",
        "format": "mermaid",
        "title": "实验结果",
        "instruction": "切换为雷达图并按主指标降序排列，标题改为「多模型对比」，用 Nature 配色并显示数值标签",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["kind"] == "radar"
    assert data["title"] == "多模型对比"
    assert data["visual_hints"]["palette"] == "nature"
    assert data["visual_hints"]["showLabels"] is True
    # 降序后 GPT-3 (41.0) 应排第一行
    assert data["refined_csv"].splitlines()[1].startswith("GPT-3,")
