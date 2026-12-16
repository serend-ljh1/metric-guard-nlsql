"""请求上下文中间件：X-Request-ID 透传/生成 + 结构化访问日志（`sqlpa.access`）。"""
from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    import api
    return TestClient(api.app)


def test_request_id_generated_and_echoed(client):
    r = client.get("/health")
    assert r.status_code == 200
    rid = r.headers.get("X-Request-ID")
    assert rid and len(rid) == 16


def test_request_id_passthrough(client):
    r = client.get("/health", headers={"X-Request-ID": "trace-abc_1.2"})
    assert r.headers.get("X-Request-ID") == "trace-abc_1.2"


def test_invalid_request_id_is_replaced(client):
    r = client.get("/health", headers={"X-Request-ID": "bad value!!\n"})
    rid = r.headers.get("X-Request-ID")
    assert rid and rid != "bad value!!" and len(rid) == 16


def test_access_log_is_structured_json_line(client, caplog):
    with caplog.at_level(logging.INFO, logger="sqlpa.access"):
        r = client.get("/health")
    lines = [rec.getMessage() for rec in caplog.records if rec.name == "sqlpa.access"]
    assert lines
    payload = json.loads(lines[-1])
    assert payload["evt"] == "http_access"
    assert payload["method"] == "GET"
    assert payload["path"] == "/health"
    assert payload["status"] == 200
    assert payload["request_id"] == r.headers["X-Request-ID"]
    assert isinstance(payload["duration_ms"], (int, float)) and payload["duration_ms"] >= 0


def test_404_also_carries_request_id(client):
    r = client.get("/api/definitely-not-exist")
    assert r.status_code == 404
    assert r.headers.get("X-Request-ID")
