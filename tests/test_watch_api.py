"""主动异常巡检端点：只读快照 + admin 触发 + 角色隔离。

不碰真实 data/app.db：把 storage 的快照存取 monkeypatch 到内存桩，
只验证端点契约（权限 / 空态 / 触发后可读回），归因口径由现有订阅测试覆盖。
"""
import pytest
from fastapi.testclient import TestClient

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch):
    import api
    import apiroutes.deps as deps
    from sqlpa.business import storage
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setattr(deps, "_RATE_MAX", 0)
    state = {"snap": None}
    monkeypatch.setattr(storage, "latest_watch_snapshot", lambda: state["snap"])

    def fake_save(items):
        state["snap"] = {"run_at": "2026-01-01T00:00:00", "item_count": len(items),
                         "alert_count": 0, "items": items}
        return {k: state["snap"][k] for k in ("run_at", "item_count", "alert_count")}
    monkeypatch.setattr(storage, "save_watch_snapshot", fake_save)
    from sqlpa.business import deliver
    monkeypatch.setattr(deliver, "check_subscriptions", lambda *a, **k: [])
    return TestClient(api.app)


def test_watch_latest_requires_identity(client):
    assert client.get("/api/watch/latest").status_code == 401


def test_watch_latest_empty_state(client):
    r = client.get("/api/watch/latest", headers=_ANALYST)
    assert r.status_code == 200
    assert r.json()["snapshot"] is None


def test_watch_run_admin_only(client):
    assert client.post("/api/watch/run").status_code == 401
    assert client.post("/api/watch/run", headers=_ANALYST).status_code == 403


def test_watch_run_creates_snapshot(client):
    r = client.post("/api/watch/run", headers=_ADMIN)
    assert r.status_code == 200
    assert r.json()["item_count"] == 0
    snap = client.get("/api/watch/latest", headers=_ANALYST).json()["snapshot"]
    assert snap is not None and snap["items"] == []
