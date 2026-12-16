"""/api/report 交付产物回归：鉴权 / 口径外拒绝 / Markdown 报告 / 可选 CSV。

/api/query 与 /api/query/csv 已有覆盖；报告端点此前未测，但它会把口径说明与
结果落成可转发文件，属于交付主链，需锁住：
  - 与查询共用 token 鉴权（未带凭据 401）；
  - 口径外返回 ok=false + reject，不写文件；
  - 成功时写 Markdown、fmt=both 时同时写 CSV，返回路径与 markdown 正文；
  - SQLPA_REPORT_DIR 可重定向输出目录（测试不污染仓库 data/reports）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch, tmpdir_clean):
    import api
    import apiroutes.deps as deps
    import apiroutes.query as qm
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setenv("SQLPA_REPORT_DIR", str(tmpdir_clean / "reports"))
    monkeypatch.setattr(deps, "_RATE_MAX", 0)
    monkeypatch.setattr(qm, "_bind_asof", lambda: None)
    monkeypatch.setattr(qm, "_cfg", lambda: None)
    monkeypatch.setattr(qm, "_sandbox", lambda: None)
    monkeypatch.setattr(qm, "_db_path", lambda: "unused.db")
    monkeypatch.setattr(qm, "_llm", lambda: None)

    def fake_answer(question, *args, **kwargs):
        if "天气" in (question or ""):
            return {"ok": False, "reject": "口径外：无法回答天气问题"}
        return {
            "ok": True, "metric": "gmv", "metric_name": "GMV",
            "path": "semantic", "route": "semantic",
            "columns": ["state", "gmv"], "rows": [["SP", 123], ["RJ", 45]],
            "sql": "SELECT state, SUM(price) FROM x GROUP BY state",
            "compile": {"metric_expr": "SUM(price)", "owner": "数据组",
                        "version": "v1", "from_clause": "FROM orders",
                        "where_core": "1=1"},
        }

    monkeypatch.setattr(qm, "answer_impl", fake_answer)
    return TestClient(api.app)


def test_report_requires_credentials(client):
    r = client.post("/api/report", json={"question": "2018-06 GMV"})
    assert r.status_code == 401


def test_report_rejects_out_of_scope_without_writing_files(client, tmpdir_clean):
    r = client.post("/api/report", json={"question": "今天天气怎么样"}, headers=_ANALYST)
    assert r.status_code == 200
    body = r.json()
    assert body == {"ok": False, "reject": "口径外：无法回答天气问题"}
    assert not (tmpdir_clean / "reports").exists()


def test_report_markdown_contains_question_and_caliber(client, tmpdir_clean):
    r = client.post("/api/report", json={"question": "各州 GMV 是多少", "fmt": "markdown"},
                    headers=_ANALYST)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["metric"] == "gmv"
    assert body["csv"] is None, "fmt=markdown 不应导出 CSV"
    files = list((tmpdir_clean / "reports").glob("report-*.md"))
    assert len(files) == 1 and str(files[0]).endswith(".md")
    assert "各州 GMV 是多少" in body["markdown"]
    assert "口径说明" in body["markdown"]
    assert "GMV" in body["markdown"]


def test_report_both_exports_markdown_and_csv(client, tmpdir_clean):
    r = client.post("/api/report", json={"question": "各州 GMV 是多少", "fmt": "both"},
                    headers=_ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["csv"] and str(body["csv"]).endswith(".csv")
    csv_path = list((tmpdir_clean / "reports").glob("report-*.csv"))
    assert len(csv_path) == 1
    content = csv_path[0].read_text(encoding="utf-8-sig")
    assert "state,gmv" in content and "SP,123" in content
    md_files = list((tmpdir_clean / "reports").glob("report-*.md"))
    assert len(md_files) == 1 and md_files[0].exists()
