"""登录失败锁定 + 多设备会话管理（`/api/auth/sessions`）。

锁定口径（不依赖外部服务的最小实现）：
  - 按用户名连续失败计数（不存在的用户名同样计数，避免枚举差异）；
  - 达到 SQLPA_LOGIN_MAX_FAILS（默认 5）后锁 SQLPA_LOGIN_LOCK_SECONDS（默认 300 秒），
    锁定期间即使口令正确也返回 429；
  - 成功登录清零；其他用户名不受影响。

会话管理：
  - GET /api/auth/sessions 只给指纹 id / 时间 / current 标记，绝不回显 token 明文；
  - DELETE /api/auth/sessions 撤销该用户名下全部会话（含本次），旧 token 立即失效；
  - 静态凭据 / 无凭据模式没有设备会话概念：GET 返回空并说明，DELETE 返回 400。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sqlpa.business import storage


@pytest.fixture
def client(monkeypatch):
    import api
    import apiroutes.auth as auth
    monkeypatch.delenv("SQLPA_API_TOKENS", raising=False)
    monkeypatch.setenv("SQLPA_LOGIN_MAX_FAILS", "3")
    monkeypatch.setenv("SQLPA_LOGIN_LOCK_SECONDS", "60")
    auth._LOGIN_FAILS.clear()
    yield TestClient(api.app)
    auth._LOGIN_FAILS.clear()


def _make_user(name="lock.user", pwd="GoodPass123", role="analyst"):
    assert storage.create_user(name, pwd, role=role)
    return name, pwd


def test_lockout_after_consecutive_failures_blocks_correct_password(client):
    name, pwd = _make_user()
    for _ in range(3):
        r = client.post("/api/auth/login", json={"username": name, "password": "WrongPass123"})
        assert r.status_code == 401
    # 第 4 次：即使口令正确也被锁定拦下
    r = client.post("/api/auth/login", json={"username": name, "password": pwd})
    assert r.status_code == 429
    assert "秒后再试" in r.json()["detail"]
    # 其他用户名不受影响
    other, pwd2 = _make_user("other.user")
    r = client.post("/api/auth/login", json={"username": other, "password": pwd2})
    assert r.status_code == 200


def test_successful_login_resets_failure_counter(client):
    name, pwd = _make_user()
    assert client.post("/api/auth/login",
                       json={"username": name, "password": "bad-pass-1"}).status_code == 401
    assert client.post("/api/auth/login",
                       json={"username": name, "password": "bad-pass-2"}).status_code == 401
    assert client.post("/api/auth/login",
                       json={"username": name, "password": pwd}).status_code == 200
    # 清零后再失败 2 次仍未达阈值（若未清零，第 3 次即锁）
    for i in range(2):
        assert client.post("/api/auth/login",
                           json={"username": name, "password": f"bad-{i}"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": name, "password": pwd}).status_code == 200


def test_failed_attempts_on_unknown_user_are_counted(client):
    for _ in range(3):
        assert client.post("/api/auth/login",
                           json={"username": "ghost.user", "password": "WrongPass123"}).status_code == 401
    r = client.post("/api/auth/login", json={"username": "ghost.user", "password": "WrongPass123"})
    assert r.status_code == 429


def test_login_lock_is_audited(client):
    name, _ = _make_user()
    for _ in range(3):
        client.post("/api/auth/login", json={"username": name, "password": "WrongPass123"})
    client.post("/api/auth/login", json={"username": name, "password": "WrongPass123"})
    reasons = [a.get("reject_reason") for a in storage.list_audit(limit=50)]
    assert "auth login_locked" in reasons and "auth login_failed" in reasons


def test_sessions_list_shows_both_devices_without_leaking_tokens(client):
    name, pwd = _make_user()
    t1 = client.post("/api/auth/login", json={"username": name, "password": pwd}).json()["token"]
    t2 = client.post("/api/auth/login", json={"username": name, "password": pwd}).json()["token"]
    assert t1 != t2

    r = client.get("/api/auth/sessions", headers={"X-API-Token": t1})
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert t1 not in r.text and t2 not in r.text
    assert sum(1 for it in body["items"] if it["current"]) == 1
    assert all(len(it["id"]) == 8 for it in body["items"])


def test_logout_all_revokes_every_session(client):
    name, pwd = _make_user()
    t1 = client.post("/api/auth/login", json={"username": name, "password": pwd}).json()["token"]
    t2 = client.post("/api/auth/login", json={"username": name, "password": pwd}).json()["token"]

    r = client.delete("/api/auth/sessions", headers={"X-API-Token": t1})
    assert r.status_code == 200
    assert r.json()["revoked"] == 2
    assert storage.get_session(t1) is None and storage.get_session(t2) is None
    # 旧 token 不再被认作登录会话
    me = client.get("/api/auth/me", headers={"X-API-Token": t2}).json()
    assert me["source"] != "session"
    assert client.get("/api/auth/sessions", headers={"X-API-Token": t2}).json()["count"] == 0


def test_static_token_cannot_use_session_management(client, monkeypatch):
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin")
    headers = {"X-API-Token": "tok-admin"}
    assert client.get("/api/auth/sessions", headers=headers).json()["count"] == 0
    assert client.delete("/api/auth/sessions", headers=headers).status_code == 400
