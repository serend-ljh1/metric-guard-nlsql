"""P1 回归测试：把「已承认但还没堵上」的边界逐一钉死。

覆盖（与 docs/limitations.md 口径一致）：
  1. 归因节点抛异常 / 归因未产出 → 结论与决策必须是"数据不足 / 无法判定"，
     绝不能被读成"正常波动、无需告警"（失败伪装成结论）。
  2. 分析链与取数链共用公式防篡改护栏（verify_formula）——分析入口不是第二扇后门。
  3. 无法识别的时间语义 fail-closed：编译器/归因/显著性算子都拒绝，不再静默回落"最近30天"。
  4. decide_drill：LLM 给出的 dim/value 必须过白名单（登记维度 + 指标支持 + 真实分段），
     越界回退规则建议并标记 gated_from。
  5. 配置缓存：命中返回深拷贝（调用方原地改不污染缓存），文件改动后按 mtime+size 立即失效。
  6. 分段显著性历史序列缓存：同库同 SQL 命中；库文件被改后自动失效重算。
"""
from __future__ import annotations

import datetime
import sqlite3

import pytest

from sqlpa.analysis import operators
from sqlpa.analysis.orchestrator import run_analysis
from sqlpa.business import attribution, metric_guard
from sqlpa.business.attribution import decide_drill
from sqlpa.business.compiler import (CompileError, QuerySpec, compile_spec,
                                     resolve_time_range)
from sqlpa.business.metric_config import clear_config_cache, load_config
from sqlpa.sandbox.sql_executor import ExecConfig, SqlSandbox

CFG = load_config()


def _make_db(tmpdir, months) -> str:
    """与 test_analysis_orchestrator 同构的最小分析库（两个月、SP/RJ 两州）。"""
    p = tmpdir / "p1.db"
    cur, prev, prev_late = (months["current"], months["previous"],
                            months["previous_late"])
    con = sqlite3.connect(p)
    con.executescript(f"""
      CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT,
        order_purchase_timestamp TEXT, order_status TEXT);
      CREATE TABLE order_items(order_id TEXT, product_id TEXT, price REAL);
      CREATE TABLE products(product_id TEXT PRIMARY KEY, product_category_name TEXT);
      CREATE TABLE customers(customer_id TEXT PRIMARY KEY, customer_state TEXT);
      INSERT INTO customers VALUES ('c1','SP'),('c2','RJ');
      INSERT INTO orders VALUES
        ('o1','c1','{prev}','delivered'),('o2','c1','{prev_late}','delivered'),
        ('o3','c2','{cur}','delivered');
      INSERT INTO order_items VALUES ('o1','p1',100),('o2','p1',50),('o3','p2',80);
      INSERT INTO products VALUES ('p1','alimentos'),('p2','alimentos');
    """)
    con.commit()
    con.close()
    return str(p)


def _sb(db_path):
    return SqlSandbox(db_path, ExecConfig(max_rows=2000))


# ================================================================ 1) 失败不能伪装成"正常波动"

def test_attribution_exception_is_reported_as_inconclusive(tmpdir_clean, business_months,
                                                           monkeypatch):
    """归因节点抛异常（而非返回 ok=False）时：结论/动作/决策仍必须是"无法判定"。"""
    db_path = _make_db(tmpdir_clean, business_months)

    def _boom(*a, **k):
        raise RuntimeError("surprise exploded")

    monkeypatch.setattr(attribution, "analyze", _boom)
    result = run_analysis("本月 GMV 为什么跌？", CFG, _sb(db_path), db_path, None,
                          role="analyst", alert_threshold_pct=0.05, emit=None)

    att = result.get("attribution") or {}
    assert att.get("ok") is False and "归因执行失败" in att.get("reason", ""), att
    # 结论不得出现"正常波动/无需干预/正常范围/无需告警"这类结论性表述
    for banned in ("正常波动", "无需干预", "正常范围", "无需告警", "未超过告警阈值"):
        assert banned not in result["conclusion"], f"异常被伪装成结论（出现「{banned}」）"
    assert "数据不足" in result["conclusion"]
    assert result["actions"]["confidence"] == "insufficient"
    assert result["actions"]["is_abnormal"] is None
    assert "正常" not in result["actions"]["action"]
    assert result["decision"]["inconclusive"] is True
    assert result["decision"]["alert"] is None
    assert result["decision"]["hitl_id"] is None
    assert "数据不足" in result["decision"]["reason"]
    # 没有归因结果时也不能调 LLM 编结论
    assert result["traceability"]["verified"] is True  # 空证据自洽（不冲突）


def test_missing_attribution_is_not_reported_as_normal(tmpdir_clean, business_months):
    """命中口径但未圈定时间范围（仅取数）：没有归因结果 ≠ 波动正常。"""
    db_path = _make_db(tmpdir_clean, business_months)
    result = run_analysis("各个品类的GMV", CFG, _sb(db_path), db_path, None,
                          role="analyst", emit=None)
    assert result["ok"] is True
    assert not result.get("attribution"), "本用例前提：无时间范围 → 跳过归因"
    assert result["actions"]["confidence"] == "insufficient"
    assert result["actions"]["is_abnormal"] is None
    assert "正常" not in result["actions"]["action"]
    assert result["decision"]["inconclusive"] is True
    assert result["decision"]["alert"] is None


# ================================================================ 2) 分析链公式护栏

def test_analysis_chain_enforces_formula_guard(tmpdir_clean, business_months, monkeypatch):
    """分析链也必须跑 verify_formula：一旦公式校验不通过 → 拒绝执行 + 审计留痕。"""
    db_path = _make_db(tmpdir_clean, business_months)
    monkeypatch.setattr(metric_guard, "verify_formula",
                        lambda *a, **k: ["生成 SQL 的口径列被篡改"])
    result = run_analysis("本月 GMV 为什么跌？", CFG, _sb(db_path), db_path, None,
                          role="analyst", emit=None)
    assert result["ok"] is False
    assert "篡改" in (result.get("reject") or "")
    assert not result.get("attribution"), "公式护栏失败后不得继续归因"
    from sqlpa.business import storage
    rows = storage.list_audit(limit=20)
    assert any("篡改" in (r.get("reject_reason") or "") and not r.get("is_success")
               for r in rows), "公式护栏拦截必须进审计"


# ================================================================ 3) 时间语义 fail-closed

def test_unknown_time_spec_rejected_by_compiler():
    with pytest.raises(CompileError) as e:
        compile_spec(CFG, QuerySpec(metric="gmv", filters=[("time_range", "最近一年")]))
    assert "无法识别的时间语义" in str(e.value)
    with pytest.raises(CompileError):
        resolve_time_range("2026Q1")
    with pytest.raises(CompileError):
        resolve_time_range("")
    # 已知语义不变；「上上个月」不再被「上个月」子串误判成上月
    s, e = resolve_time_range("上上个月", now=datetime.date(2018, 6, 15))
    assert (s, e) == ("'2018-04-01'", "'2018-05-01'")
    s, e = resolve_time_range("上月", now=datetime.date(2018, 6, 15))
    assert (s, e) == ("'2018-05-01'", "'2018-06-01'")


def test_unknown_time_spec_rejected_by_attribution_and_operator(tmpdir_clean):
    con = sqlite3.connect(str(tmpdir_clean / "empty.db"))
    try:
        bad = "最近一年"
        r1 = attribution.analyze(CFG, con, "gmv", current_spec=bad, dims=["state"])
        r2 = attribution.drill(CFG, con, "gmv", current_spec=bad, path=[], next_dims=["state"])
        r3 = attribution.factorize(CFG, con, "gmv", current_spec=bad)
        for r in (r1, r2, r3):
            assert r["ok"] is False and r.get("time_spec_error") is True, r
            assert "无法识别的时间语义" in r["reason"]
        ctx = operators.OpContext(cfg=CFG, db=con, metric="gmv", time_spec=bad)
        r4 = operators.run_op("check_significance", ctx, {})
        assert r4["ok"] is False and r4.get("time_spec_error") is True
        # 正常时间语义不受影响
        ok = attribution.analyze(CFG, con, "gmv", current_spec="2018-06")
        assert ok.get("time_spec_error") is not True
    finally:
        con.close()


# ================================================================ 4) decide_drill 白名单门控

class _Oracle:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def complete(self, prompt):
        self.calls += 1
        return self.text


def _att_fixture():
    return {
        "ok": True, "is_abnormal": True, "metric": "gmv",
        "current_total": 80, "previous_total": 150, "change": -70.0, "change_pct": -0.467,
        "dims": [{"dim": "state", "delta": {"SP": -90.0, "RJ": 20.0}}],
        "top_contributors": [{"dim": "state", "key": "SP", "delta": -90.0,
                              "desc": "州「SP」变化-90.00", "pct_of_change": 0.9}],
    }


def test_decide_drill_rejects_llm_dim_not_registered():
    oracle = _Oracle('{"action":"drill","dim":"evil_dim","value":"x","reason":"乱选"}')
    d = decide_drill(_att_fixture(), "那为什么呢？", llm=oracle, cfg=CFG)
    assert d["decision_source"] == "rule" and d.get("gated_from") == "drill"
    assert d["path"][0]["dim"] == "state", "越界目标被拒后必须回退规则建议"


def test_decide_drill_rejects_llm_value_outside_real_segments():
    oracle = _Oracle('{"action":"drill","dim":"state","value":"NOT_A_STATE","reason":"编取值"}')
    d = decide_drill(_att_fixture(), "那为什么呢？", llm=oracle, cfg=CFG)
    assert d["decision_source"] == "rule" and d.get("gated_from") == "drill"
    assert "白名单门控" in d["reason"]


def test_decide_drill_rejects_llm_dim_for_metric_without_filter_template():
    # status 对 gmv 是合法维度；customer 不在 gmv.support_dims → 必须拒
    oracle = _Oracle('{"action":"drill","dim":"customer","value":"u1","reason":"换客户"}')
    d = decide_drill(_att_fixture(), "那为什么呢？", llm=oracle, cfg=CFG)
    assert d["decision_source"] == "rule" and d.get("gated_from") == "drill"


def test_decide_drill_accepts_whitelisted_target():
    oracle = _Oracle('{"action":"drill","dim":"state","value":"RJ","reason":"看另一个州"}')
    d = decide_drill(_att_fixture(), "那为什么呢？", llm=oracle, cfg=CFG)
    assert d["decision_source"] == "llm"
    assert d["path"] == [{"dim": "state", "value": "RJ"}]


def test_decide_drill_rejects_llm_switch_dim_outside_support():
    oracle = _Oracle('{"action":"switch_dim","dim":"customer","reason":"换维"}')
    d = decide_drill(_att_fixture(), "那为什么呢？", llm=oracle, cfg=CFG)
    assert d["decision_source"] == "rule" and d.get("gated_from") == "switch_dim"


# ================================================================ 5) 配置缓存

def test_config_cache_is_isolated_and_invalidates(tmpdir_clean):
    from sqlpa.business import metric_config as mc
    clear_config_cache()
    a = load_config()
    b = load_config()
    assert a is not b, "缓存命中必须返回深拷贝，不能把缓存对象本身交出去"
    a.metrics["tampered_metric"] = a.metrics["gmv"]
    assert "tampered_metric" not in load_config().metrics, "调用方原地修改污染了缓存"

    # 文件改动（mtime+size 变化）→ 立即失效
    p = tmpdir_clean / "cfg.yaml"
    text = mc._DEFAULT.read_text(encoding="utf-8")
    p.write_text(text, encoding="utf-8")
    c1 = load_config(p)
    assert c1.metrics["gmv"].name == "GMV成交总额"
    p.write_text(text.replace("name: GMV成交总额", "name: GMV_NEW"), encoding="utf-8")
    c2 = load_config(p)
    assert c2.metrics["gmv"].name == "GMV_NEW"
    clear_config_cache()


# ================================================================ 6) 显著性历史序列缓存

def test_surprise_history_cache_hits_and_invalidates(tmpdir_clean):
    p = tmpdir_clean / "hist.db"
    con = sqlite3.connect(p)
    con.executescript("""
      CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT, order_status TEXT,
        order_purchase_timestamp TEXT);
      CREATE TABLE order_items(order_id TEXT, product_id TEXT, price REAL);
      CREATE TABLE customers(customer_id TEXT PRIMARY KEY, customer_state TEXT);
      INSERT INTO customers VALUES ('c1','SP');
      INSERT INTO orders VALUES
        ('o1','c1','delivered','2018-01-10 00:00:00'),
        ('o2','c1','delivered','2018-02-10 00:00:00'),
        ('o3','c1','delivered','2018-03-10 00:00:00'),
        ('o4','c1','delivered','2018-04-10 00:00:00'),
        ('o5','c1','delivered','2018-05-10 00:00:00'),
        ('o6','c1','delivered','2018-02-14 00:00:00');
      INSERT INTO order_items VALUES
        ('o1','p1',100),('o2','p1',120),('o3','p1',110),
        ('o4','p1',150),('o5','p1',130),('o6','p1',60);
    """)
    con.commit()
    attribution._SURPRISE_HISTORY_CACHE.clear()
    m = CFG.metrics["gmv"]
    cur_win = (datetime.date(2018, 5, 1), datetime.date(2018, 6, 1))
    prev_win = (datetime.date(2018, 4, 1), datetime.date(2018, 5, 1))
    delta = {"SP": -20.0}
    r1, err1 = attribution._segment_surprise(CFG, con, m, "state", ["state"], delta,
                                             cur_win, prev_win, "mom")
    assert err1 is None and r1["SP"]["hist_points"] >= 3, (r1, err1)
    assert len(attribution._SURPRISE_HISTORY_CACHE) == 1
    r2, err2 = attribution._segment_surprise(CFG, con, m, "state", ["state"], delta,
                                             cur_win, prev_win, "mom")
    assert err2 is None and r2 == r1
    # 改数据（库文件 mtime/size 变化）→ 缓存必须失效并重算
    con.execute("UPDATE order_items SET price = price * 10 WHERE order_id='o1'")
    con.commit()
    r3, err3 = attribution._segment_surprise(CFG, con, m, "state", ["state"], delta,
                                             cur_win, prev_win, "mom")
    assert err3 is None and r3 != r1, "数据库变更后仍命中旧缓存（脏读）"
    con.close()
    attribution._SURPRISE_HISTORY_CACHE.clear()