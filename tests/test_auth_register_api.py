"""自助注册端点：只能注册 analyst、不能靠请求体提权、注册即签发会话。

这是独立登录/注册界面的后端支撑。刻意保持最小面：
  - 与 admin 建号共用用户名/口令策略；
  - 角色写死 analyst（extra 字段里的 role 不参与）；
  - 注册成功即登录，避免"注册完还要再输一遍"的割裂体验；
  - 审计记一条成功注册，便于运营追溯账号来源。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sqlpa.business import storage


@pytest.fixture
def client(monkeypatch):
    import api
    monkeypatch.delenv("SQLPA_API_TOKENS", raising=False)
    return TestClient(api.app)


def test_register_issues_session_with_analyst_role(client):
    r = client.post("/api/auth/register",
                    json={"username": "new.analyst", "password": "GoodPass123"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True and j["role"] == "analyst"
    assert j["username"] == "new.analyst" and len(j["token"]) >= 32

    me = client.get("/api/auth/me", headers={"X-API-Token": j["token"]})
    assert me.status_code == 200
    assert me.json() == {"username": "new.analyst", "role": "analyst", "source": "session"}
    assert storage.verify_user("new.analyst", "GoodPass123") == "analyst"


def test_register_cannot_self_promote_to_admin(client):
    """请求体里塞 role=admin 也必须拿到 analyst —— 提权只走 admin 用户管理。"""
    r = client.post("/api/auth/register", json={"username": "noadmin",
                                                 "password": "GoodPass123",
                                                 "role": "admin"})
    assert r.status_code == 200
    assert r.json()["role"] == "analyst"
    assert storage.verify_user("noadmin", "GoodPass123") == "analyst"


def test_register_rejects_duplicate_username(client):
    assert client.post("/api/auth/register",
                       json={"username": "dup", "password": "GoodPass123"}).status_code == 200
    r = client.post("/api/auth/register",
                    json={"username": "dup", "password": "Another123"})
    assert r.status_code == 400
    assert "已存在" in r.json()["detail"]


@pytest.mark.parametrize("username,password", [
    ("a", "GoodPass123"),          # 用户名太短
    ("bad name", "GoodPass123"),   # 用户名含空格
    ("weakuser", "short1"),        # 口令太短
    ("weakuser", "abcdefgh"),      # 口令无数字
    ("weakuser", "12345678"),      # 口令无字母
])
def test_register_enforces_identity_policy(client, username, password):
    r = client.post("/api/auth/register", json={"username": username, "password": password})
    assert r.status_code == 400, (username, password, r.text)


def test_register_writes_success_audit(client):
    client.post("/api/auth/register", json={"username": "audited", "password": "GoodPass123"})
    assert any((a.get("reject_reason") or "") == "auth register" and a.get("is_success")
               for a in storage.list_audit(limit=30))
