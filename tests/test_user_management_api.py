"""用户管理 API 回归：admin-only / 口令策略 / 自保护 / 最后一个 admin / 停用即拒登。

此前账号只能靠 env bootstrap 或脚本 `create_user()` 建，页面上看不到、改不了、停不了。
本轮接出管理面，必须锁死：
  1. 只有 admin 能读写账号；口令哈希绝不出现在响应里；
  2. 不能删/改自己（防自降级自停用），不能拿掉最后一个可用 admin；
  3. 停用后旧口令登录失败，删除账号同时撤销其会话（旧 token 立即失效）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sqlpa.business import storage

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch, tmpdir_clean):
    import api
    import apiroutes.deps as deps
    from sqlpa.business import audit
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setattr(deps, "_RATE_MAX", 0)
    monkeypatch.setattr(audit, "_DEFAULT_LOG", tmpdir_clean / "audit.jsonl")
    return TestClient(api.app)


def _new(name="alice", role="analyst", pwd="Passw0rd!"):
    return {"username": name, "password": pwd, "role": role}


def test_user_management_requires_admin(client):
    for method, path, kwargs in (
        ("get", "/api/users", {}),
        ("post", "/api/users", {"json": _new()}),
        ("patch", "/api/users/alice", {"json": {"role": "admin"}}),
        ("delete", "/api/users/alice", {}),
    ):
        call = getattr(client, method)
        payload = dict(kwargs)
        if method == "post":
            payload["json"] = _new()   # 匿名也要给合法 body，才能测到鉴权而非 422
        assert call(path, **payload).status_code == 401
        r = call(path, headers=_ANALYST, **kwargs)
        assert r.status_code == 403 and "admin" in r.json()["detail"]


def test_create_list_update_disable_delete(client):
    assert client.post("/api/users", json=_new(), headers=_ADMIN).status_code == 200
    rows = client.get("/api/users", headers=_ADMIN).json()["items"]
    assert any(u["username"] == "alice" and u["role"] == "analyst" and u["active"] for u in rows)
    assert all("password" not in u for u in rows)

    r = client.patch("/api/users/alice", json={"role": "admin"}, headers=_ADMIN)
    assert r.status_code == 200, r.text
    assert [u for u in client.get("/api/users", headers=_ADMIN).json()["items"]
            if u["username"] == "alice"][0]["role"] == "admin"

    r = client.patch("/api/users/alice", json={"password": "NewPass123"}, headers=_ADMIN)
    assert r.status_code == 200
    assert storage.verify_user("alice", "Passw0rd!") is None
    assert storage.verify_user("alice", "NewPass123") == "admin"

    # 停用的是当前唯一 admin，先补一个再操作（这是保护策略的正确行为）
    assert client.post("/api/users", json=_new(name="admin2", role="admin"), headers=_ADMIN).status_code == 200
    r = client.patch("/api/users/alice", json={"active": False}, headers=_ADMIN)
    assert r.status_code == 200
    assert client.post("/api/auth/login", json={"username": "alice", "password": "NewPass123"}).status_code == 401

    assert client.delete("/api/users/alice", headers=_ADMIN).status_code == 200
    assert "alice" not in [u["username"] for u in client.get("/api/users", headers=_ADMIN).json()["items"]]


@pytest.mark.parametrize("bad", [
    _new(name="x"),                       # 用户名太短
    _new(name="bad id!"),                 # 非法字符
    _new(pwd="short1"),                   # 长度不足
    _new(pwd="abcdefgh"),                 # 无数字
    _new(pwd="12345678"),                 # 无字母
    _new(name="bob", role="superuser"),   # 角色越权
])
def test_invalid_user_input_is_400(client, bad):
    r = client.post("/api/users", json=bad, headers=_ADMIN)
    assert r.status_code == 400, r.text


def test_duplicate_username_is_400(client):
    assert client.post("/api/users", json=_new(), headers=_ADMIN).status_code == 200
    r = client.post("/api/users", json=_new(), headers=_ADMIN)
    assert r.status_code == 400 and "已存在" in r.json()["detail"]


def test_last_admin_cannot_be_demoted_or_deleted(client):
    client.post("/api/users", json=_new(name="admin1", role="admin"), headers=_ADMIN)
    for kwargs in ({"json": {"role": "analyst"}}, {"json": {"active": False}}):
        r = client.patch("/api/users/admin1", headers=_ADMIN, **kwargs)
        assert r.status_code == 400 and "最后一个" in r.json()["detail"]
    r = client.delete("/api/users/admin1", headers=_ADMIN)
    assert r.status_code == 400 and "最后一个" in r.json()["detail"]

    # 有第二个 admin 后即可安全降级/删除第一个
    assert client.post("/api/users", json=_new(name="admin2", role="admin"), headers=_ADMIN).status_code == 200
    assert client.patch("/api/users/admin1", json={"role": "analyst"}, headers=_ADMIN).status_code == 200
    assert client.delete("/api/users/admin1", headers=_ADMIN).status_code == 200


def test_cannot_modify_or_delete_self_and_session_revoked_on_delete(client):
    # 静态 token 的用户名是凭据指纹，测"自己"必须用登录会话
    storage.create_user("adminx", "Passw0rd!", role="admin")
    login = client.post("/api/auth/login", json={"username": "adminx", "password": "Passw0rd!"})
    assert login.status_code == 200
    sess = {"X-API-Token": login.json()["token"]}
    assert client.patch("/api/users/adminx", json={"role": "analyst"}, headers=sess).status_code == 400
    assert client.delete("/api/users/adminx", headers=sess).status_code == 400

    # 另一个 admin 删除 adminx 后，旧会话 token 立即失效
    assert client.post("/api/users", json=_new(name="admin2", role="admin"), headers=_ADMIN).status_code == 200
    d = client.delete("/api/users/adminx", headers=_ADMIN)
    assert d.status_code == 200, d.text
    assert client.get("/api/auth/me", headers=sess).status_code == 401


def test_update_user_revokes_existing_sessions(client):
    """降级/停用/重置口令后旧会话必须立即失效，新登录拿到新角色。"""
    storage.create_user("carol", "Passw0rd!", role="analyst")
    sess = storage.create_session("carol", "analyst", ttl_seconds=3600)
    headers = {"X-API-Token": sess["token"]}
    assert client.get("/api/auth/me", headers=headers).json()["role"] == "analyst"

    r = client.patch("/api/users/carol", json={"role": "admin"}, headers=_ADMIN)
    assert r.status_code == 200, r.text
    # 旧 token 已被撤销（配置了静态 token 后不再匹配 → 401）
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    login = client.post("/api/auth/login",
                        json={"username": "carol", "password": "Passw0rd!"})
    assert login.status_code == 200 and login.json()["role"] == "admin"

    # 即使会话行绕过了撤销，get_session 也以 users 当前状态为准
    stale = storage.create_session("carol", "analyst", ttl_seconds=3600)
    assert storage.get_session(stale["token"])["role"] == "admin"
    storage.update_user("carol", active=False)
    inactive = storage.create_session("carol", "admin", ttl_seconds=3600)
    assert storage.get_session(inactive["token"]) is None
