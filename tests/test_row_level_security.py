"""行级权限（RLS-lite）回归。

规则：行级过滤**只能收紧、不能失效**。谓词引用的表不在该指标取数范围时，
必须编译期拒绝，而不是"过滤没生效但照样返回全量"。此前系统只做到表/列白名单，
做不到"某商家只能看自己的订单"。
"""
from __future__ import annotations

import sqlite3

import pytest

from sqlpa.business.compiler import CompileError, QuerySpec, compile_spec
from sqlpa.business.metric_config import load_config
from sqlpa.business.permissions import missing_row_filter_aliases, row_filter_clauses
from sqlpa.business.service import answer
from sqlpa.sandbox.sql_executor import ExecConfig, SqlSandbox

CFG = load_config()
SELLER_FILTER = "oi.seller_id = '6560211a19b47992c3666cc44a7e94c0'"


# ---------------------------------------------------------------- 配置读取

def test_row_filter_clauses_reads_role_config():
    assert row_filter_clauses("seller", CFG.permissions) == [SELLER_FILTER]
    assert row_filter_clauses("analyst", CFG.permissions) == []
    assert row_filter_clauses("admin", CFG.permissions) == []
    assert row_filter_clauses("nobody", CFG.permissions) == []


def test_missing_alias_detection():
    sql = "SELECT SUM(oi.price) FROM orders o JOIN order_items oi ON o.order_id=oi.order_id"
    assert missing_row_filter_aliases(sql, [SELLER_FILTER]) == []
    assert missing_row_filter_aliases(sql, ["c.customer_state = 'SP'"]) == ["c"]


# ---------------------------------------------------------------- 注入与拒绝

def test_row_filter_is_injected_into_compiled_sql(tmpdir_clean, sample_db):
    cq = compile_spec(CFG, QuerySpec(metric="gmv", dims=["state"]),
                      row_filters=[SELLER_FILTER])
    assert "oi.seller_id" in cq.sql
    sb = SqlSandbox(sample_db, ExecConfig(max_rows=2000))
    assert sb.execute(cq.sql).ok
    # 未带过滤的同一指标（对照）
    plain = compile_spec(CFG, QuerySpec(metric="gmv", dims=["state"]))
    assert "oi.seller_id" not in plain.sql


def test_row_filter_fails_closed_when_table_absent():
    """谓词引用的表不在该指标取数范围 → 编译期拒绝（否则等于没有行级权限）。"""
    with pytest.raises(CompileError) as e:
        compile_spec(CFG, QuerySpec(metric="cancellation_rate", dims=[]),
                     row_filters=[SELLER_FILTER])
    assert "行级权限无法生效" in str(e.value)


def test_row_filter_applies_to_share_subquery(sample_db):
    """share 的分母子查询也必须带行级过滤，并且编译产物必须**真的能执行**。

    回归：旧实现把子查询的行级谓词另拼了一个 ` WHERE ...` 接在已有 WHERE 后面，
    所有 share@ + 行级角色都生成 `... WHERE a WHERE b` 的非法 SQL（报
    `near "WHERE": syntax error`）。旧测试只数子串出现次数、从不执行，漏掉了这个
    语法错误——所以这里必须执行并校验语义（占比合计 = 1）。
    """
    conn = sqlite3.connect(sample_db)
    seller = conn.execute(
        "SELECT oi.seller_id FROM order_items oi JOIN orders o ON o.order_id=oi.order_id "
        "WHERE o.order_status != 'canceled' GROUP BY oi.seller_id "
        "ORDER BY COUNT(*) DESC LIMIT 1").fetchone()[0]
    conn.close()
    flt = f"oi.seller_id = '{seller}'"
    sb = SqlSandbox(sample_db, ExecConfig(max_rows=2000))
    for metric in ("share@gmv", "share@canceled_order_count", "share@order_count"):
        cq = compile_spec(CFG, QuerySpec(metric=metric, dims=["state"]), row_filters=[flt])
        assert cq.sql.count(flt) >= 2, cq.sql
        r = sb.execute(cq.sql)
        assert r.ok, f"{metric} + 行级过滤生成了不可执行 SQL: {r.error}\n{cq.sql}"
    # 语义：同一角色可见范围内的各州占比合计必须 = 1（分母也是行级过滤后的全量）
    cq = compile_spec(CFG, QuerySpec(metric="share@gmv", dims=["state"]), row_filters=[flt])
    r = sb.execute(cq.sql)
    assert r.ok, r.error
    shares = [row[0] for row in r.rows if row[0] is not None]
    assert shares and abs(sum(shares) - 1.0) < 1e-6, shares


# ---------------------------------------------------------------- 端到端

def test_seller_role_sees_only_own_rows(sample_db):
    """同一问题、同一库，seller 角色拿到的 GMV 必须小于 analyst（行级过滤真的生效）。

    说明：过滤用的 seller_id 从**测试切片库**里动态取（样本库只含最早 1200 单，
    写死 Olist 头部商家会命中 0 行，那是切片问题而非权限问题）。
    """
    from dataclasses import replace

    conn = sqlite3.connect(sample_db)
    sellers = [r[0] for r in conn.execute(
        "SELECT seller_id FROM order_items GROUP BY seller_id "
        "ORDER BY COUNT(*) DESC").fetchall()]
    assert sellers, "样本库应含 order_items"
    flt = f"oi.seller_id = '{sellers[0]}'"
    perms = {**CFG.permissions, "roles": {**CFG.permissions["roles"]}}
    perms["roles"]["seller"] = {**CFG.permissions["roles"]["seller"], "row_filters": [flt]}
    cfg2 = replace(CFG, permissions=perms)

    sb = SqlSandbox(sample_db, ExecConfig(max_rows=2000))
    seller = answer("各个品类的GMV", cfg2, sb, sample_db, llm=None, role="seller",
                    username="s1")
    analyst = answer("各个品类的GMV", CFG, sb, sample_db, llm=None, role="analyst",
                     username="a1")
    assert seller["ok"] and analyst["ok"]
    assert seller["applied_row_filters"] == [flt]
    assert analyst["applied_row_filters"] == []
    s_total = sum(r[0] for r in seller["rows"] if isinstance(r[0], (int, float)))
    a_total = sum(r[0] for r in analyst["rows"] if isinstance(r[0], (int, float)))
    assert s_total > 0, "头部商家在切片里应有数据"
    if len(sellers) > 1:
        assert s_total < a_total, (s_total, a_total)


def test_seller_role_rejected_when_metric_cannot_be_scoped(sample_db):
    """该指标无法施加行级过滤时，seller 角色得到明确拒绝而不是全量数据。"""
    sb = SqlSandbox(sample_db, ExecConfig(max_rows=2000))
    res = answer("取消率是多少", CFG, sb, sample_db, llm=None, role="seller",
                 username="s1")
    assert res["ok"] is False
    assert "行级权限" in (res.get("reject") or "")


# ================================================================ 归因链的 RLS 闭环
# P0 回归：归因（analyze / drill / factorize / 显著性日序列）此前直接查库、不读
# 角色行级过滤 —— seller 主查询被收紧到自己的行，但同一响应的归因拆解/下钻却是
# 全量数据（越权 + 口径自相矛盾）。以下用自建小库给出可精确核对的真值。

TOY_FILTER = "oi.seller_id = 'seller_a'"


def _make_attribution_db(dest) -> str:
    """两个月（2018-01 / 2018-02）、两个卖家、两个州、两个品类的确定性小库。

    销售额（gmv，非取消即为有效）：
      seller_a: 2018-01 = 30+10+20 = 60；2018-02 = 10+30 = 40（-33.3%）
      seller_b: 2018-01 = 50+40 = 90；   2018-02 = 100
      全量    : 2018-01 = 150；          2018-02 = 140
    """
    conn = sqlite3.connect(str(dest))
    conn.executescript("""
        CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT, order_status TEXT,
          order_purchase_timestamp TEXT);
        CREATE TABLE order_items(order_id TEXT, order_item_id INTEGER, product_id TEXT,
          seller_id TEXT, price REAL, freight_value REAL);
        CREATE TABLE customers(customer_id TEXT PRIMARY KEY, customer_unique_id TEXT,
          customer_state TEXT);
        CREATE TABLE products(product_id TEXT PRIMARY KEY, product_category_name TEXT);
        INSERT INTO customers VALUES ('c1','u1','SP'),('c2','u2','RJ'),
                                     ('c3','u3','SP'),('c4','u4','RJ');
        INSERT INTO products VALUES ('p1','catA'),('p2','catB');
        INSERT INTO orders VALUES
          ('o1','c1','delivered','2018-01-10 10:00:00'),
          ('o2','c1','delivered','2018-01-11 10:00:00'),
          ('o3','c2','delivered','2018-01-12 10:00:00'),
          ('o4','c3','delivered','2018-01-13 10:00:00'),
          ('o5','c4','delivered','2018-01-14 10:00:00'),
          ('o6','c1','delivered','2018-02-10 10:00:00'),
          ('o7','c2','delivered','2018-02-11 10:00:00'),
          ('o8','c3','delivered','2018-02-12 10:00:00');
        INSERT INTO order_items VALUES
          ('o1',1,'p1','seller_a',30.0,0), ('o2',1,'p1','seller_a',10.0,0),
          ('o3',1,'p2','seller_a',20.0,0), ('o4',1,'p1','seller_b',50.0,0),
          ('o5',1,'p2','seller_b',40.0,0), ('o6',1,'p1','seller_a',10.0,0),
          ('o7',1,'p2','seller_a',30.0,0), ('o8',1,'p1','seller_b',100.0,0);
    """)
    conn.commit()
    conn.close()
    return str(dest)


def _cfg_with_seller_filter(flt: str = TOY_FILTER):
    """复制配置并把 seller 角色行级过滤换成小库里的 seller_a（不改全局 CFG）。"""
    from dataclasses import replace
    perms = dict(CFG.permissions)
    roles = dict(perms["roles"])
    roles["seller"] = {**roles["seller"], "row_filters": [flt]}
    perms["roles"] = roles
    return replace(CFG, permissions=perms)


def test_attribution_analyze_applies_row_filters(tmpdir_clean):
    """归因总额与维度拆解都只看本角色可见行（与取数链同一套 RLS）。"""
    from sqlpa.business import attribution
    db = _make_attribution_db(tmpdir_clean / "toy.db")
    con = sqlite3.connect(db)
    full = attribution.analyze(CFG, con, "gmv", current_spec="2018-02", dims=["state"],
                               threshold_pct=0.05)
    rls = attribution.analyze(CFG, con, "gmv", current_spec="2018-02", dims=["state"],
                              threshold_pct=0.05, row_filters=[TOY_FILTER])
    # role 形态与 row_filters 形态等价（同一个配置源）
    by_role = attribution.analyze(_cfg_with_seller_filter(), con, "gmv",
                                  current_spec="2018-02", dims=["state"],
                                  threshold_pct=0.05, role="seller")
    con.close()
    assert full["ok"] and rls["ok"] and by_role["ok"]
    assert (full["current_total"], full["previous_total"]) == (140.0, 150.0)
    assert (rls["current_total"], rls["previous_total"]) == (40.0, 60.0)   # 不再是全量
    assert (by_role["current_total"], by_role["previous_total"]) == (40.0, 60.0)
    state_delta = {k: v for k, v in rls["dims"][0]["delta"].items() if v}
    assert state_delta == {"SP": -30.0, "RJ": 10.0}, state_delta
    assert rls["dims"][0]["additive"] is True
    assert rls["top_contributors"][0]["key"] == "SP"
    assert rls["change_pct"] == round(-20.0 / 60.0, 4)


def test_attribution_drill_and_factorize_apply_row_filters(tmpdir_clean):
    """下钻与因子分解同样按行级过滤口径计算（否则会看到全量数据/口径分裂）。"""
    from sqlpa.business import attribution
    db = _make_attribution_db(tmpdir_clean / "toy.db")
    con = sqlite3.connect(db)
    dr = attribution.drill(CFG, con, "gmv", current_spec="2018-02", path=[],
                           next_dims=["category"], threshold_pct=0.05,
                           row_filters=[TOY_FILTER])
    dr_full = attribution.drill(CFG, con, "gmv", current_spec="2018-02", path=[],
                                next_dims=["category"], threshold_pct=0.05)
    # 路径合计必须与同角色的 analyze 口径一致（seller_a: 40-60 = -20；全量: 140-150 = -10）
    assert dr["ok"] and dr["path_change"] == -20.0, dr
    assert dr["top_contributors"][0]["key"] == "catA"
    assert dr_full["path_change"] == -10.0
    fz = attribution.factorize(CFG, con, "gmv", current_spec="2018-02",
                               row_filters=[TOY_FILTER])
    fz_full = attribution.factorize(CFG, con, "gmv", current_spec="2018-02")
    con.close()
    assert fz["ok"] and (fz["current_total"], fz["previous_total"]) == (40.0, 60.0), fz
    assert fz["main_factor"] == "order_count"
    assert fz_full["current_total"] == 140.0
    # 因子合计必须能重建受限角色的指标值（同一过滤口径，不能主指标受限、因子用全量）
    order_count = next(f for f in fz["factors"] if f["factor"] == "order_count")
    aov = next(f for f in fz["factors"] if f["factor"] == "aov")
    assert (order_count["current"], order_count["previous"]) == (2.0, 3.0)
    assert (aov["current"], aov["previous"]) == (20.0, 20.0)


def test_attribution_rls_fails_closed_when_filter_cannot_apply(tmpdir_clean):
    """指标取数范围里没有行级过滤引用的表别名 → 明确拒绝，绝不返回未过滤的归因。"""
    from sqlpa.business import attribution
    db = _make_attribution_db(tmpdir_clean / "toy.db")
    con = sqlite3.connect(db)
    bad = attribution.analyze(CFG, con, "cancellation_rate", current_spec="2018-02",
                              dims=["state"], row_filters=[TOY_FILTER])
    bad_drill = attribution.drill(CFG, con, "cancellation_rate", current_spec="2018-02",
                                  path=[], next_dims=["state"], row_filters=[TOY_FILTER])
    # 因子指标（gmv 的因子 order_count / aov）都带 oi；若过滤引用一个不存在的别名同样拒绝
    bad_fz = attribution.factorize(CFG, con, "gmv", current_spec="2018-02",
                                   row_filters=["x.no_such_col = 1"])
    con.close()
    assert bad["ok"] is False and bad.get("rls_blocked") is True
    assert "行级权限无法生效" in bad["reason"]
    assert "current_total" not in bad
    assert bad_drill["ok"] is False and bad_drill.get("rls_blocked") is True
    assert bad_fz["ok"] is False and bad_fz.get("rls_blocked") is True


def test_service_answer_seller_attribution_is_scoped(tmpdir_clean):
    """端到端：seller 取数响应里的归因总额必须与返回的受限结果集同口径。"""
    db = _make_attribution_db(tmpdir_clean / "toy.db")
    sb = SqlSandbox(db, ExecConfig(max_rows=2000))
    res = answer("2018年2月各州的GMV", _cfg_with_seller_filter(), sb, db, llm=None,
                 role="seller", username="s1")
    assert res["ok"], res
    assert res["applied_row_filters"] == [TOY_FILTER]
    rows_total = sum(r[0] for r in res["rows"] if isinstance(r[0], (int, float)))
    assert rows_total == 40.0
    att = res.get("attribution") or {}
    assert att.get("ok"), res.get("attribution")
    assert att["current_total"] == 40.0          # 旧实现会是全量 140.0
    assert att["previous_total"] == 60.0


def test_orchestrator_analysis_applies_role_row_filters(tmpdir_clean):
    """分析链：ExecutorAgent 与 AttributionAgent 用同一套行级过滤，不绕过权限。"""
    from sqlpa.analysis.orchestrator import run_analysis
    db = _make_attribution_db(tmpdir_clean / "toy.db")
    sb = SqlSandbox(db, ExecConfig(max_rows=2000))
    final = run_analysis("2018年2月 GMV 为什么跌？", _cfg_with_seller_filter(), sb, db,
                         llm=None, role="seller", username="s1",
                         alert_threshold_pct=0.05, dims_override=["state"])
    att = final.get("attribution") or {}
    assert att.get("ok"), att
    # seller_a 可见行：当期 40 / 上期 60；全量是 140 / 150（旧实现归因绕过了 RLS）
    assert att["current_total"] == 40.0 and att["previous_total"] == 60.0
    state_delta = {k: v for k, v in att["dims"][0]["delta"].items() if v}
    assert state_delta == {"SP": -30.0, "RJ": 10.0}, state_delta
