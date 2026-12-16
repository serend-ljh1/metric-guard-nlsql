"""外部数据库方言适配层（MySQL / PostgreSQL）单测：不连真实数据库、不依赖驱动安装。

用假连接/假驱动验证：
  - run_query 的行数截断、列名、连接必关（异常也关）与 ping 自检；
  - _schema_dict 的外键映射（大小写不敏感）与默认值补齐；
  - MySQL 只读事务序列 + 查询级超时降级（MAX_EXECUTION_TIME → max_statement_time）；
  - PostgreSQL 连接参数带 statement_timeout / default_transaction_read_only 与会话只读；
  - 缺驱动时给出可安装提示，make_connector 分发与非法 kind 报错。
"""
from __future__ import annotations

import sys

import pytest

from sqlpa.sandbox.dialects import (
    DbConnector, MySQLConnector, PostgresConnector, _schema_dict, make_connector,
)


class _FakeDriverConn:
    """通用假连接：记录执行语句、游标结果与关闭状态。"""

    def __init__(self, description=(("a",), ("b",)), rows=((1, "x"), (2, "y"), (3, "z"))):
        self.description = description
        self.rows = list(rows)
        self.executed = []
        self.closed = False
        self.autocommit_calls = []
        self.session = {}

    def cursor(self):
        return _FakeCursor(self)

    def autocommit(self, v):
        self.autocommit_calls.append(v)

    def set_session(self, **kw):
        self.session.update(kw)

    def close(self):
        self.closed = True


class _FakeCursor:
    def __init__(self, conn, fail_on="", rows_by_sql=None):
        self.conn = conn
        self.fail_on = fail_on
        self.rows_by_sql = rows_by_sql or {}
        self.description = conn.description
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.executed.append(sql if isinstance(sql, str) else str(sql))
        if self.fail_on and self.fail_on in str(sql):
            raise RuntimeError("driver refused: " + self.fail_on)
        if self.rows_by_sql:
            self._rows = []
            for marker, rows in self.rows_by_sql.items():
                if marker in str(sql):
                    self._rows = list(rows)
                    break

    def fetchmany(self, n):
        return self._rows[:n] if self.rows_by_sql else self.conn.rows[:n]

    def fetchall(self):
        return list(self._rows) if self.rows_by_sql else list(self.conn.rows)


class _FakeConnector(DbConnector):
    dialect = "fake"

    def __init__(self, conn=None, err=None):
        self.conn = conn
        self.err = err
        self.opens = 0

    def _open(self):
        self.opens += 1
        if self.err:
            raise self.err
        return self.conn

    def extract_schema(self, db_id=None):
        return {"db_id": db_id, "tables": []}


def test_run_query_returns_columns_rows_and_closes_connection():
    conn = _FakeDriverConn()
    c = _FakeConnector(conn)
    cols, rows = c.run_query("SELECT a, b FROM t", fetch_limit=2)
    assert cols == ["a", "b"]
    assert rows == [(1, "x"), (2, "y")]
    assert conn.closed is True
    assert conn.executed == ["SELECT a, b FROM t"]


def test_run_query_fetch_limit_zero_returns_all_rows():
    conn = _FakeDriverConn()
    c = _FakeConnector(conn)
    cols, rows = c.run_query("SELECT a, b FROM t", fetch_limit=0)
    assert cols == ["a", "b"]
    assert len(rows) == 3 and rows[0] == (1, "x")
    assert conn.closed is True


def test_run_query_closes_connection_on_error():
    class _BoomConn(_FakeDriverConn):
        def cursor(self):
            raise RuntimeError("cursor failed")

    conn = _BoomConn()
    c = _FakeConnector(conn)
    with pytest.raises(RuntimeError, match="cursor failed"):
        c.run_query("SELECT 1", 1)
    assert conn.closed is True


def test_ping_reports_success_and_failure():
    ok, msg = _FakeConnector(_FakeDriverConn()).ping()
    assert ok is True and "fake" in msg and "连接正常" in msg

    ok2, msg2 = _FakeConnector(err=RuntimeError("refused")).ping()
    assert ok2 is False and "fake" in msg2 and "连接失败" in msg2 and "refused" in msg2


def test_schema_dict_maps_foreign_keys_case_insensitively():
    tables = {
        "Orders": [
            {"name": "id", "dtype": "INTEGER", "primary_key": True, "nullable": False},
            {"name": "created_at", "dtype": "TEXT"},
        ],
        "Items": [
            {"name": "order_id", "dtype": "INTEGER"},
        ],
    }
    fks = [("items", "order_id", "orders", "id")]
    out = _schema_dict("shop", tables, fks)
    assert out["db_id"] == "shop"
    assert [t["name"] for t in out["tables"]] == ["Orders", "Items"]
    order_cols = out["tables"][0]["columns"]
    assert order_cols[0] == {
        "name": "id", "dtype": "INTEGER", "primary_key": True, "nullable": False,
        "references_table": None, "references_col": None,
    }
    # dtype 缺省补 TEXT、nullable 缺省 True
    assert order_cols[1]["dtype"] == "TEXT" and order_cols[1]["nullable"] is True
    assert out["tables"][1]["columns"][0]["references_table"] == "orders"
    assert out["tables"][1]["columns"][0]["references_col"] == "id"


def test_make_connector_dispatches_and_rejects_unknown_kind():
    my = make_connector({"kind": "mysql", "host": "h", "user": "u", "password": "p",
                         "database": "d", "port": "3307", "timeout": 3})
    assert isinstance(my, MySQLConnector)
    assert (my.host, my.port, my.database, my.timeout) == ("h", 3307, "d", 3)

    pg = make_connector({"kind": "postgresql", "host": "h", "user": "u", "database": "d"})
    assert isinstance(pg, PostgresConnector)
    assert (pg.port, pg.schema, pg.timeout) == (5432, "public", 8.0)

    pg2 = make_connector({"kind": "postgres", "host": "h", "user": "u", "database": "d",
                          "schema": "analytics", "port": 5433})
    assert isinstance(pg2, PostgresConnector) and pg2.schema == "analytics" and pg2.port == 5433

    with pytest.raises(ValueError, match="未知数据源类型"):
        make_connector({"kind": "oracle"})


def test_mysql_missing_driver_message(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)
    c = MySQLConnector(host="h", user="u", password="p", database="d")
    with pytest.raises(RuntimeError, match="未安装 pymysql"):
        c._open()


def test_postgres_missing_driver_message(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg2", None)
    c = PostgresConnector(host="h", user="u", password="p", database="d")
    with pytest.raises(RuntimeError, match="未安装 psycopg2"):
        c._open()


def test_mysql_open_readonly_sequence_and_timeout_fallback(monkeypatch):
    captured = {}

    class _FlakyCursor(_FakeCursor):
        def execute(self, sql, params=None):
            self.conn.executed.append(sql)
            if "MAX_EXECUTION_TIME" in sql:
                raise RuntimeError("unknown system variable")   # MariaDB/旧版不支持

    conn = _FakeDriverConn()
    conn.cursor = lambda: _FlakyCursor(conn)

    def fake_connect(**kw):
        captured["connect"] = kw
        return conn

    monkeypatch.setitem(sys.modules, "pymysql", type("M", (), {"connect": staticmethod(fake_connect)})())
    c = MySQLConnector(host="h", user="u", password="p", database="d", timeout=7.0)
    out = c._open()

    assert out is conn
    assert conn.autocommit_calls == [False]
    assert captured["connect"]["charset"] == "utf8mb4"
    assert captured["connect"]["connect_timeout"] == 7
    assert captured["connect"]["read_timeout"] == 7
    assert "SET SESSION TRANSACTION READ ONLY" in conn.executed
    assert "START TRANSACTION READ ONLY" in conn.executed
    assert any("MAX_EXECUTION_TIME=7000" in s for s in conn.executed)
    assert any("max_statement_time=7.0" in s for s in conn.executed)


def test_mysql_extract_schema_maps_columns_and_fks(monkeypatch):
    conn = _FakeDriverConn()
    cur = _FakeCursor(conn, rows_by_sql={
        "information_schema.columns": [
            ("users", "id", "int", "PRI", "NO"),
            ("users", "name", "varchar", "", "YES"),
            ("orders", "user_id", "int", "MUL", "YES"),
        ],
        "key_column_usage": [
            ("orders", "user_id", "users", "id"),
        ],
    })
    conn.cursor = lambda: cur
    c = MySQLConnector(host="h", user="u", password="p", database="shop")
    monkeypatch.setattr(c, "_open", lambda: conn)
    out = c.extract_schema("db1")
    assert out["db_id"] == "db1"
    by_name = {t["name"]: t for t in out["tables"]}
    assert by_name["users"]["columns"][0]["primary_key"] is True
    assert by_name["users"]["columns"][0]["nullable"] is False
    assert by_name["users"]["columns"][1]["nullable"] is True
    assert by_name["orders"]["columns"][0]["references_table"] == "users"
    assert conn.closed is True
    assert any("information_schema.columns" in s for s in conn.executed)
    assert any("key_column_usage" in s for s in conn.executed)


def test_postgres_open_sets_readonly_options(monkeypatch):
    captured = {}

    class _FakePGConn(_FakeDriverConn):
        pass

    conn = _FakePGConn()

    def fake_connect(**kw):
        captured["connect"] = kw
        return conn

    monkeypatch.setitem(sys.modules, "psycopg2", type("P", (), {"connect": staticmethod(fake_connect)})())
    c = PostgresConnector(host="h", user="u", password="p", database="d",
                          schema="s", timeout=5.0)
    out = c._open()
    assert out is conn
    kw = captured["connect"]
    assert kw["port"] == 5432 and kw["dbname"] == "d" and kw["connect_timeout"] == 5
    assert "statement_timeout=5000" in kw["options"]
    assert "default_transaction_read_only=on" in kw["options"]
    assert conn.session == {"readonly": True, "autocommit": True}


def test_postgres_extract_schema_maps_columns_and_fks(monkeypatch):
    conn = _FakeDriverConn()
    cur = _FakeCursor(conn, rows_by_sql={
        "information_schema.columns": [
            ("users", "id", "integer", "NO", True),
            ("users", "bio", "text", "YES", False),
            ("orders", "user_id", "integer", "YES", False),
        ],
        "FOREIGN KEY": [
            ("orders", "user_id", "users", "id"),
        ],
    })
    conn.cursor = lambda: cur
    c = PostgresConnector(host="h", user="u", password="p", database="shop", schema="public")
    monkeypatch.setattr(c, "_open", lambda: conn)
    out = c.extract_schema()
    assert out["db_id"] == "shop"
    by_name = {t["name"]: t for t in out["tables"]}
    assert by_name["users"]["columns"][0]["primary_key"] is True
    assert by_name["users"]["columns"][1]["nullable"] is True
    assert by_name["orders"]["columns"][0]["references_table"] == "users"
    assert conn.closed is True
    assert any("statement_timeout" not in s and "information_schema.columns" in s
               for s in conn.executed)
    # 第二个查询带 schema 参数（此处只验证发出了外键查询并完成映射）
    assert sum("FOREIGN KEY" in s for s in conn.executed) == 1
