"""坏例标注闭环回归：权限 / gold 校验 / 导出同构 / 离线并入（dry-run + 去重）。

锁死三条不变量：
  1. 标注定义评测集 gold，只有 admin 能读写；analyst / 匿名一律 403 / 401。
  2. 系统**不推断**真值：expect 取值域、metric/dims 登记校验不通过就整批拒绝，
     反馈原行不被标注改写。
  3. 导出的已标注 JSONL 与 business_questions.jsonl 同构（不带 needs_annotation），
     并入脚本默认 dry-run、按 q 去重、写前备份，非法批次整批拒绝。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sqlpa.business import storage

ROOT = Path(__file__).resolve().parents[1]
_ADMIN = {"X-API-Token": "tok-admin"}
_ANALYST = {"X-API-Token": "tok-analyst"}


@pytest.fixture
def client(monkeypatch, tmpdir_clean):
    import api
    import apiroutes.deps as deps
    from sqlpa.business import audit
    monkeypatch.setenv("SQLPA_API_TOKENS", "tok-admin:admin,tok-analyst:analyst")
    monkeypatch.setattr(deps, "_RATE_MAX", 0)          # 避免测试间共享限速计数
    monkeypatch.setattr(audit, "_DEFAULT_LOG", tmpdir_clean / "audit.jsonl")
    return TestClient(api.app)


def _badcases():
    storage.insert_feedback("q1", "alice", "各州 GMV 是多少", "SELECT SUM(price) ...", -1, "口径不对")
    storage.insert_feedback("q2", "bob", "总订单数", "SELECT COUNT(*) ...", 1, "赞")


def _good_payload(fid: int, **overrides):
    body = {"feedback_id": fid, "q": "各州 GMV 是多少", "expect": "semantic",
            "metric": "gmv", "dims": ["state"], "note": "人工核对：问题确实要按州看 GMV"}
    body.update(overrides)
    return body


def test_annotation_endpoints_require_admin(client):
    _badcases()
    paths = ("/api/feedback/annotations/queue", "/api/feedback/annotations",
             "/api/feedback/annotations/export")
    for path in paths:
        assert client.get(path).status_code == 401
        r = client.get(path, headers=_ANALYST)
        assert r.status_code == 403 and "admin" in r.json()["detail"]
        assert client.get(path, headers=_ADMIN).status_code == 200

    payload = _good_payload(1)
    assert client.post("/api/feedback/annotations", json=payload).status_code == 401
    r = client.post("/api/feedback/annotations", json=payload, headers=_ANALYST)
    assert r.status_code == 403 and "admin" in r.json()["detail"]


def test_queue_submit_export_full_loop(client):
    _badcases()
    q = client.get("/api/feedback/annotations/queue", headers=_ADMIN).json()
    assert q["count"] == 1
    assert q["items"][0]["user_input"] == "各州 GMV 是多少"
    fid = q["items"][0]["id"]

    r = client.post("/api/feedback/annotations", json=_good_payload(fid), headers=_ADMIN)
    assert r.status_code == 200, r.text
    assert client.get("/api/feedback/annotations/queue", headers=_ADMIN).json()["count"] == 0

    listed = client.get("/api/feedback/annotations", headers=_ADMIN).json()
    assert listed["count"] == 1
    ann = listed["items"][0]
    assert ann["expect"] == "semantic" and ann["dims"] == ["state"]
    assert ann["metric"] == "gmv" and ann["annotated_by"]

    exported = client.get("/api/feedback/annotations/export", headers=_ADMIN)
    assert exported.status_code == 200
    assert "application/x-ndjson" in exported.headers["content-type"]
    assert exported.headers["x-annotation-count"] == "1"
    rows = [json.loads(line) for line in exported.text.strip().splitlines()]
    assert rows == [{"q": "各州 GMV 是多少", "expect": "semantic", "metric": "gmv",
                     "dims": ["state"], "note": "人工核对：问题确实要按州看 GMV"}]
    assert "needs_annotation" not in rows[0]          # 这是已标注，不是候选集
    assert "generated_sql" not in rows[0]             # 反馈噪声不进评测集

    # 原始反馈没被标注改写
    assert storage.list_feedback(rating=-1)[0]["comment"] == "口径不对"


@pytest.mark.parametrize("overrides", [
    {"q": ""},
    {"expect": "guessed"},
    {"expect": "semantic", "metric": "not_a_metric"},
    {"expect": "semantic", "dims": ["no_such_dim"]},
    {"expect": "semantic", "metric": None},
    {"expect": "semantic", "note": "x" * 501},
])
def test_invalid_gold_is_rejected_and_queue_untouched(client, overrides):
    _badcases()
    fid = storage.list_feedback(rating=-1)[0]["id"]
    r = client.post("/api/feedback/annotations", json=_good_payload(fid, **overrides),
                    headers=_ADMIN)
    assert r.status_code == 400, r.text
    assert storage.list_annotations() == []
    assert client.get("/api/feedback/annotations/queue", headers=_ADMIN).json()["count"] == 1


def test_reevaluating_overwrites_not_duplicates(client):
    _badcases()
    fid = storage.list_feedback(rating=-1)[0]["id"]
    assert client.post("/api/feedback/annotations", json=_good_payload(fid), headers=_ADMIN).status_code == 200
    r = client.post("/api/feedback/annotations",
                    json=_good_payload(fid, expect="reject", metric=None, dims=[], note="改判：应拒答"),
                    headers=_ADMIN)
    assert r.status_code == 200
    rows = storage.list_annotations()
    assert len(rows) == 1 and rows[0]["expect"] == "reject" and rows[0]["dims"] == []


def test_missing_feedback_id_is_404(client):
    _badcases()
    r = client.post("/api/feedback/annotations", json=_good_payload(999999), headers=_ADMIN)
    assert r.status_code == 404


def test_merge_script_dry_run_apply_dedup_and_backup(client, tmpdir_clean):
    _badcases()
    fid = storage.list_feedback(rating=-1)[0]["id"]
    assert client.post("/api/feedback/annotations", json=_good_payload(fid), headers=_ADMIN).status_code == 200
    exported = client.get("/api/feedback/annotations/export", headers=_ADMIN).text

    src = tmpdir_clean / "annotated.jsonl"
    src.write_text(exported, encoding="utf-8")
    ev = tmpdir_clean / "eval.jsonl"
    ev.write_text(json.dumps({"q": "已有题", "expect": "semantic", "metric": "gmv", "dims": []},
                             ensure_ascii=False) + "\n", encoding="utf-8")
    script = ROOT / "tools" / "merge_annotations.py"

    def run(*extra):
        return subprocess.run([sys.executable, str(script), "--input", str(src),
                               "--eval-file", str(ev), *extra],
                              capture_output=True, text=True)

    dry = run()
    assert dry.returncode == 0, dry.stderr
    assert "dry-run" in dry.stdout
    assert len(ev.read_text(encoding="utf-8").strip().splitlines()) == 1

    applied = run("--apply")
    assert applied.returncode == 0, applied.stderr
    assert len(ev.read_text(encoding="utf-8").strip().splitlines()) == 2
    assert list(tmpdir_clean.glob("eval.jsonl.*.bak"))

    again = run("--apply")
    assert again.returncode == 0 and "重复跳过 1 条" in again.stdout
    assert len(ev.read_text(encoding="utf-8").strip().splitlines()) == 2


def test_merge_script_rejects_invalid_batch_without_writing(tmpdir_clean):
    src = tmpdir_clean / "bad.jsonl"
    src.write_text(json.dumps({"q": "x", "expect": "guessed"}, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    ev = tmpdir_clean / "eval.jsonl"
    ev.write_text("", encoding="utf-8")
    script = ROOT / "tools" / "merge_annotations.py"
    r = subprocess.run([sys.executable, str(script), "--input", str(src),
                        "--eval-file", str(ev)], capture_output=True, text=True)
    assert r.returncode == 2
    assert "未写入任何内容" in r.stderr
    assert ev.read_text(encoding="utf-8") == ""
