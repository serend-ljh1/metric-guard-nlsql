"""数据源注册中心 API 回归：权限 / 口令只写不读 / 试连不落盘 / fail-closed 校验。

库层 `datasources.add_datasource/delete_datasource` 此前只有测试调用，前端换库只能
手改 YAML。本轮接出 admin-only 端点，必须锁死：
  1. 列表/新增/删除/试连都是 admin-only（连接信息含主机与账号，试连还能探内网）；
  2. 口令只写不读：任何响应都不回显明文或密文，只给掩码 display；
  3. 试连不落盘，复用方言层既有 ping()/只读 URI，非法规格 400 而不是静默猜默认。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch, tmpdir_clean):
    import api
    import apiroutes.deps as deps
    from sqlpa.business import audit, datasources as dss
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setattr(deps, "_RATE_MAX", 0)
    monkeypatch.setattr(dss, "_STORE", tmpdir_clean / "datasources.yaml")
    monkeypatch.setattr(dss, "_KEY_FILE", tmpdir_clean / ".datasource_key")
    monkeypatch.setattr(dss, "_SECRET", b"test-only-secret")
    monkeypatch.setattr(audit, "_DEFAULT_LOG", tmpdir_clean / "audit.jsonl")
    return TestClient(api.app)


def _mysql_payload(**over):
    body = {"id": "report_mysql", "name": "报表库", "kind": "mysql",
            "host": "db.internal", "port": 3306, "user": "reader",
            "password": "secret123", "database": "report", "timeout": 5.0}
    body.update(over)
    return body


def test_all_write_endpoints_require_admin(client):
    assert client.post("/api/datasources", json=_mysql_payload()).status_code == 401
    assert client.post("/api/datasources", json=_mysql_payload(), headers=_ANALYST).status_code == 403
    assert client.post("/api/datasources/test", json=_mysql_payload(), headers=_ANALYST).status_code == 403
    assert client.delete("/api/datasources/report_mysql", headers=_ANALYST).status_code == 403
    assert client.post("/api/datasources", json=_mysql_payload(), headers=_ADMIN).status_code == 200


def test_register_list_mask_delete(client):
    r = client.post("/api/datasources", json=_mysql_payload(), headers=_ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["id"] == "report_mysql"
    assert "secret123" not in r.text and "enc:" not in r.text

    rows = client.get("/api/datasources", headers=_ADMIN).json()
    ids = [d["id"] for d in rows]
    assert "builtin_sqlite" in ids and "report_mysql" in ids
    assert all("secret123" not in str(d) and "enc:" not in str(d) for d in rows)
    report = [d for d in rows if d["id"] == "report_mysql"][0]
    assert "db.internal" in report["display"] and "***" in report["display"]

    d = client.delete("/api/datasources/report_mysql", headers=_ADMIN)
    assert d.status_code == 200
    assert "report_mysql" not in [x["id"] for x in client.get("/api/datasources", headers=_ADMIN).json()]
    assert client.delete("/api/datasources/report_mysql", headers=_ADMIN).status_code == 404


def test_password_stored_encrypted_not_echoed(client, tmpdir_clean):
    from sqlpa.business import datasources as dss
    client.post("/api/datasources", json=_mysql_payload(), headers=_ADMIN)
    raw = (tmpdir_clean / "datasources.yaml").read_text(encoding="utf-8")
    assert "secret123" not in raw
    saved = dss.get_datasource("report_mysql")
    assert dss.decrypt_password(saved["password"]) == "secret123"


def test_test_connection_does_not_persist_and_invalid_spec_is_400(client):
    before = len(client.get("/api/datasources", headers=_ADMIN).json())
    r = client.post("/api/datasources/test", json=_mysql_payload(), headers=_ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False           # db.internal 不可达：如实报失败，不伪装成功
    assert "失败" in r.json()["message"]
    assert len(client.get("/api/datasources", headers=_ADMIN).json()) == before

    for bad in (_mysql_payload(kind="oracle"),
                _mysql_payload(host=""),
                _mysql_payload(id="bad id!")):
        resp = client.post("/api/datasources/test", json=bad, headers=_ADMIN)
        assert resp.status_code == 400, resp.text


def test_builtin_datasource_cannot_be_deleted_or_overwritten(client):
    r = client.delete("/api/datasources/builtin_sqlite", headers=_ADMIN)
    assert r.status_code == 400 and "内置" in r.json()["detail"]
    r = client.post("/api/datasources", json=_mysql_payload(id="builtin_sqlite"), headers=_ADMIN)
    assert r.status_code == 400
    assert len([d for d in client.get("/api/datasources", headers=_ADMIN).json()
                if d["id"] == "builtin_sqlite"]) == 1


def test_sqlite_test_connection_readonly_and_missing_file(client, tmpdir_clean):
    db = tmpdir_clean / "local.sqlite"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t(x INTEGER)")
    con.commit()
    con.close()
    payload = {"id": "local_sqlite", "name": "本地库", "kind": "sqlite",
               "database": str(db), "timeout": 3.0}
    ok = client.post("/api/datasources/test", json=payload, headers=_ADMIN)
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert "只读" in ok.json()["message"]

    missing = client.post("/api/datasources/test",
                          json={**payload, "database": str(tmpdir_clean / "nope.db")},
                          headers=_ADMIN)
    assert missing.status_code == 200 and missing.json()["ok"] is False
    assert "不存在" in missing.json()["message"]
    assert client.post("/api/datasources", json=payload, headers=_ADMIN).status_code == 200
    saved = client.post("/api/datasources/test", json={"saved_id": "local_sqlite"}, headers=_ADMIN)
    assert saved.status_code == 200 and saved.json()["ok"] is True
