"""阶段 1 单测：账号免验证码注册/登录、记住密码、自动科研 ID 与本地 Ollama 配置接口。"""
from __future__ import annotations

import re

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


def test_register_login_research_id_and_logout(client: TestClient):
    # 未登录状态
    r0 = client.get("/api/auth/me")
    assert r0.status_code == 200
    assert r0.json()["authenticated"] is False

    # 免验证码注册 -> 自动分配 SA-XXXXXXXX 科研 ID
    r1 = client.post("/api/auth/register", json={
        "username": "alice_lab",
        "password": "secret123",
        "nickname": "林同学",
        "remember_me": True,
    })
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["remember_me"] is True
    rid = d1["user"]["research_id"]
    assert re.match(r"^SA-[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{8}$", rid)
    token = d1["token"]

    # 重复注册被拒
    r_dup = client.post("/api/auth/register", json={
        "username": "alice_lab",
        "password": "otherpassword",
    })
    assert r_dup.status_code == 409

    # 携带 Bearer token 获取当前用户 & 修改昵称
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["authenticated"] is True
    assert me.json()["user"]["research_id"] == rid

    upd = client.patch(
        "/api/auth/me",
        json={"nickname": "林博士", "bio": "Multimodal RAG"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert upd.status_code == 200
    assert upd.json()["user"]["nickname"] == "林博士"

    # 按科研 ID（带/不带前缀）搜索用户（供加好友/进群使用）
    lk1 = client.get(f"/api/auth/lookup?q={rid.lower()}")
    assert lk1.status_code == 200 and lk1.json()["found"] is True
    assert lk1.json()["user"]["username"] == "alice_lab"

    lk2 = client.get(f"/api/auth/lookup?q={rid[3:]}")
    assert lk2.status_code == 200 and lk2.json()["found"] is True

    # 支持用科研 ID 直接登录（不勾选记住密码）
    lg = client.post("/api/auth/login", json={
        "username": rid,
        "password": "secret123",
        "remember_me": False,
    })
    assert lg.status_code == 200
    assert lg.json()["remember_me"] is False

    # 密码错误 -> 401
    bad = client.post("/api/auth/login", json={
        "username": "alice_lab",
        "password": "wrong",
    })
    assert bad.status_code == 401

    # 退出登录 -> 原 token 立即失效
    out = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200
    me_after = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_after.json()["authenticated"] is False


def test_ollama_config_without_starting_ollama(client: TestClient):
    r = client.post("/api/system/ollama/config", json={
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen2.5:3b",
        "probe": False,
    })
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["local"]["url"] == "http://127.0.0.1:11434"
    assert data["local"]["model"] == "qwen2.5:3b"
