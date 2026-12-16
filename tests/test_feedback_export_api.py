"""B2 反馈坏例导出端点回归：权限 / 格式 / 诚实边界。

背景：`storage.export_badcases(path)` 早就能把点踩坏例写成 JSONL 文件，但它是
「写服务端本地路径」的库函数，没有 API 也没有前端入口 —— 反馈闭环停在半路。
本轮接上 `GET /api/feedback/export`，因此必须锁死三件事：

  1. **权限**：`list_feedback` 是全量查询（无用户隔离），导出属跨用户数据读取，
     只能 admin；非 admin / analyst / 匿名一律不得拿到别人的反馈。
  2. **不落盘**：端点不接受任何路径参数，直接返回附件流，避免路径穿越与服务端残留。
  3. **诚实边界**：导出的是**待标注候选集**，不是可直接执行的评测集。
     feedback 行没有 gold（expect/metric/dims），每行必须带 `needs_annotation=True`
     且这些字段为空 —— 系统绝不自动推断真值，否则「用户点踩」会被伪装成
     「已标注评测集」，回归数字就失真了。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from sqlpa.business import storage

_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch):
    """静态凭据：admin / analyst 两种角色；storage 由 conftest 隔离到临时库。"""
    import api
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    return TestClient(api.app)


def _insert_badcases():
    storage.insert_feedback("q1", "alice", "各州 GMV", "SELECT SUM(price) ...", -1, "口径不对")
    storage.insert_feedback("q2", "bob", "总订单数", "SELECT COUNT(*) ...", -1, "答非所问")
    storage.insert_feedback("q3", "carol", "平均运费", "SELECT AVG(freight) ...", 1, "赞")


def test_export_requires_admin(client):
    """导出含跨用户数据：匿名 / analyst 都拿不到，admin 才能下载。"""
    _insert_badcases()
    assert client.get("/api/feedback/export").status_code == 401
    r = client.get("/api/feedback/export", headers=_ANALYST)
    assert r.status_code == 403 and "admin" in r.json()["detail"]
    assert client.get("/api/feedback/export", headers=_ADMIN).status_code == 200


def test_export_is_jsonl_attachment_without_path_param(client):
    """返回 JSONL 附件流、带下载头；不接受路径参数（不写服务端文件）。"""
    _insert_badcases()
    r = client.get("/api/feedback/export?rating=-1&limit=99999", headers=_ADMIN)
    assert r.status_code == 200
    assert "application/x-ndjson" in r.headers["content-type"]
    cd = r.headers.get("content-disposition", "")
    assert cd.startswith("attachment;") and cd.rstrip().endswith('.jsonl"')
    assert r.headers["x-badcase-count"] == "2"
    # 端点没有路径参数：即使攻击者塞 path / filename，也只被忽略，不会据此写文件
    r2 = client.get("/api/feedback/export?path=/tmp/pwned.jsonl", headers=_ADMIN)
    assert r2.status_code == 200
    assert r2.text == r.text
    assert json.loads(r2.text.strip().splitlines()[0])["rating"] == -1


def test_export_contains_only_badcases_and_gold_is_empty(client):
    """默认只导 rating=-1；每行是待标注候选，gold 列必须为空（不编造真值）。"""
    _insert_badcases()
    r = client.get("/api/feedback/export", headers=_ADMIN)
    rows = [json.loads(line) for line in r.text.strip().splitlines() if line.strip()]
    assert len(rows) == 2
    assert all(x["rating"] == -1 for x in rows)
    assert {x["user_input"] for x in rows} == {"各州 GMV", "总订单数"}
    for x in rows:
        assert x["needs_annotation"] is True
        hint = x["eval_schema_hint"]
        assert hint["q"] == x["user_input"]          # 问题原文：字段映射，非 gold
        assert hint["expect"] is None               # gold：需人工标注
        assert hint["metric"] is None
        assert hint["dims"] is None
        assert hint["note"] is None
    # 好评可用 rating=1 单独导出
    good = client.get("/api/feedback/export?rating=1", headers=_ADMIN)
    good_rows = [json.loads(l) for l in good.text.strip().splitlines() if l.strip()]
    assert len(good_rows) == 1 and good_rows[0]["rating"] == 1


def test_export_empty_and_invalid_rating(client):
    """无坏例时返回空附件而非报错；非法 rating 明确 400。"""
    assert client.get("/api/feedback/export", headers=_ADMIN).text == ""
    assert client.get("/api/feedback/export", headers=_ADMIN).headers["x-badcase-count"] == "0"
    for bad in ("0", "2", "abc"):
        assert client.get(f"/api/feedback/export?rating={bad}", headers=_ADMIN).status_code in (400, 422)


def test_list_feedback_still_scopes_non_admin(client):
    """只增不改：既有 /api/feedback 的角色隔离不受新端点影响。"""
    _insert_badcases()
    mine = client.get("/api/feedback", headers=_ANALYST).json()
    assert mine["count"] == 0  # analyst 用户 token:tok-analyst 没有自己的反馈
    all_fb = client.get("/api/feedback", headers=_ADMIN).json()
    assert all_fb["count"] == 3
