"""同步查询 CSV 附件流回归：鉴权 / 文件头 / BOM / 口径外 400 / 不落盘。

此前前端分析台只有 SSE 分析流，`/api/query` 与 `/api/report` 都没有界面入口；
而 `/api/report` 只返回服务端路径，前端拿不到文件流。新增 `/api/query/csv`
让口径内取数可直接下载 CSV：与查询共用同一条确定性链路与角色判定，
不接受路径参数、不写服务端文件。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch):
    import api
    import apiroutes.deps as deps
    import apiroutes.query as qm
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setattr(deps, "_RATE_MAX", 0)

    def fake_answer(question, *args, **kwargs):
        if "天气" in (question or ""):
            return {"ok": False, "reject": "口径外：无法回答天气问题"}
        return {"ok": True, "columns": ["state", "gmv"],
                "rows": [["SP", 123], ["RJ", 45]], "path": "SELECT ..."}

    monkeypatch.setattr(qm, "answer_impl", fake_answer)
    return TestClient(api.app)


def test_csv_requires_credentials(client):
    body = {"question": "各州 GMV"}
    assert client.post("/api/query/csv", json=body).status_code == 401
    assert client.post("/api/query/csv", json=body, headers=_ANALYST).status_code == 200
    assert client.post("/api/query/csv", json=body, headers=_ADMIN).status_code == 200


def test_csv_attachment_has_bom_columns_rows_and_count(client):
    r = client.post("/api/query/csv", json={"question": "各州 GMV"}, headers=_ANALYST)
    assert r.status_code == 200
    assert "text/csv" in r.headers["content-type"]
    cd = r.headers.get("content-disposition", "")
    assert cd.startswith("attachment;") and cd.rstrip().endswith('.csv"')
    assert r.headers["x-result-rows"] == "2"
    assert r.content.startswith(b"\xef\xbb\xbf")
    text = r.content.decode("utf-8-sig")
    lines = [line for line in text.replace("\r\n", "\n").split("\n") if line]
    assert lines[0] == "state,gmv" and lines[1] == "SP,123" and lines[2] == "RJ,45"


def test_path_param_is_ignored_and_reject_is_400(client):
    base = {"question": "各州 GMV"}
    r1 = client.post("/api/query/csv", json=base, headers=_ANALYST)
    r2 = client.post("/api/query/csv?path=/tmp/pwned.csv", json=base, headers=_ANALYST)
    assert r2.status_code == 200 and r2.content == r1.content

    bad = client.post("/api/query/csv", json={"question": "今天天气怎么样"}, headers=_ANALYST)
    assert bad.status_code == 400 and "口径外" in bad.json()["detail"]
