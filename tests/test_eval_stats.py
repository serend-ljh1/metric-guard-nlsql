"""端到端对照脚本里的统计检验与 SQL 解析单测（不调用真实 LLM）。"""
from __future__ import annotations

import sqlite3

import pytest

from evaluation.eval_attribution_llm_baseline import (
    _exec_llm_sql, _extract_sql, mcnemar_exact, paired_bootstrap_ci,
    summarize_stats, wilson_ci,
)


# ---------------- 统计检验 ----------------

def test_mcnemar_no_disagreement_is_p1():
    assert mcnemar_exact(0, 0) == 1.0


def test_mcnemar_one_sided_disagreement():
    # b=5, c=0 → 双侧 p = 2 * (1/32) = 0.0625
    assert mcnemar_exact(5, 0) == pytest.approx(0.0625)


def test_mcnemar_symmetric_ties():
    assert mcnemar_exact(3, 3) == 1.0


def test_wilson_ci_stays_in_bounds():
    lo, hi = wilson_ci(0, 10)
    assert lo == 0.0 and 0.0 < hi < 1.0
    lo2, hi2 = wilson_ci(10, 10)
    assert 0.0 < lo2 < 1.0 and hi2 == 1.0
    assert wilson_ci(0, 0) == (0.0, 0.0)


def test_bootstrap_ci_degenerate():
    assert paired_bootstrap_ci([0] * 20) == (0.0, 0.0)
    assert paired_bootstrap_ci([1] * 20) == (1.0, 1.0)
    assert paired_bootstrap_ci([]) == (0.0, 0.0)


def test_summarize_stats_pairing():
    results = [
        {"engine_hit": True, "llm_hit": True},
        {"engine_hit": True, "llm_hit": False},   # b
        {"engine_hit": False, "llm_hit": True},   # c
        {"engine_hit": False, "llm_hit": False},
    ]
    s = summarize_stats(results)
    assert s["n"] == 4 and s["engine_hits"] == 2 and s["llm_hits"] == 2
    assert s["mcnemar"]["b_engine_only"] == 1 and s["mcnemar"]["c_llm_only"] == 1
    assert s["diff"] == 0.0


# ---------------- SQL 抽取与执行 ----------------

def test_extract_sql_plain_and_fenced():
    assert _extract_sql("SELECT a, b FROM t")[0] == "SELECT a, b FROM t"
    sql, err = _extract_sql("```sql\nSELECT 1;\n```")
    assert err is None and sql.startswith("SELECT 1")


def test_extract_sql_keeps_cte_prefix():
    sql, err = _extract_sql("WITH base AS (SELECT 1 AS x) SELECT * FROM base")
    assert err is None and sql.startswith("WITH base AS")


def test_extract_sql_rejects_writes_and_multistatement():
    assert _extract_sql("DELETE FROM t")[1] == "未找到 SELECT"
    sql, err = _extract_sql("SELECT 1; DROP TABLE t")
    assert sql is None and "仅允许单条" in err
    sql2, err2 = _extract_sql("SELECT 1; INSERT INTO t VALUES (1)")
    assert sql2 is None and "仅允许单条" in err2


def test_extract_sql_rejects_banned_keyword():
    # 单条 SELECT 里混入写操作关键词也要拒绝
    assert _extract_sql("SELECT * FROM t WHERE 1=1; DROP TABLE t")[1].startswith("仅允许单条")
    assert _extract_sql("SELECT * FROM t")[1] is None
    # SQLite 合法函数 replace() 不应被误杀
    assert _extract_sql("SELECT replace(seg,'a','b'), cur, prev FROM t")[1] is None


def test_exec_llm_sql_requires_three_columns():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t(seg TEXT, cur REAL, prev REAL)")
    con.execute("INSERT INTO t VALUES ('a', 2, 1)")
    rows, err = _exec_llm_sql(con, "SELECT seg, cur, prev FROM t")
    assert err is None and rows == [("a", 2.0, 1.0)]
    _, err2 = _exec_llm_sql(con, "SELECT seg, cur FROM t")
    assert "列数应为 3" in err2
    _, err3 = _exec_llm_sql(con, "SELEC bad")
    assert err3
    con.close()
