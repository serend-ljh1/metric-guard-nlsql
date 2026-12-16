"""分段显著性（surprise）测试。

背景：归因原有唯一一把尺子——贡献量（|delta| 降序）。但"谁动得多"不等于
"谁的波动异常"：SP 跌 91k 可能在它自身历史波动之内（常规大段），
MG 跌 60k 可能是 4σ（异常段）。诊断主因应优先看异常段。

本文件锁定显著性标注层的契约：
  1. **只加字段不改排序**：top_contributors 仍按 |delta| 降序；
  2. z≥阈值的分段进 abnormal_drivers，常规大段（大 |delta| 低 z）不进；
  3. 算不出的场景（同比/非整月窗/历史不足/阈值调高）显式 null + 原因，不硬凑；
  4. 结论文案只在有异常段时附加，无异常段与旧版逐字一致。
"""
from __future__ import annotations

import sqlite3

import pytest

from sqlpa.business import attribution
from sqlpa.business.attribution import analyze, drill, summarize
from sqlpa.business.metric_config import load_config

CFG = load_config()

# SP：历史平稳（pstdev≈10.6），当期骤降 → z≈5.7 应标异常
# RJ：历史大开大合（pstdev≈60.6），当期跌得比 SP 还多但 z≈1.4 → 常规波动
_HIST = {  # 月份 -> {分段: 值}
    "2018-01": {"SP": 100, "RJ": 40},
    "2018-02": {"SP": 110, "RJ": 100},
    "2018-03": {"SP": 95, "RJ": 30},
    "2018-04": {"SP": 105, "RJ": 110},
    "2018-05": {"SP": 100, "RJ": 90},
    "2018-06": {"SP": 40, "RJ": 5},
}


def _build_db(path, months=_HIST, include_2017=False):
    con = sqlite3.connect(path)
    con.executescript("""
      CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT,
        order_purchase_timestamp TEXT, order_status TEXT);
      CREATE TABLE order_items(order_id TEXT, product_id TEXT, price REAL);
      CREATE TABLE products(product_id TEXT, product_category_name TEXT);
      CREATE TABLE customers(customer_id TEXT, customer_state TEXT);
      INSERT INTO customers VALUES ('c_sp','SP'),('c_rj','RJ');
      INSERT INTO products VALUES ('pA','alimentos'),('pB','bebes');
    """)
    oid = 0
    for mo, segs in months.items():
        for state, val in segs.items():
            oid += 1
            cust, prod = ("c_sp", "pA") if state == "SP" else ("c_rj", "pB")
            con.execute("INSERT INTO orders VALUES (?,?,?,?)",
                        (f"o{oid}", cust, f"{mo}-15 10:00:00", "delivered"))
            con.execute("INSERT INTO order_items VALUES (?,?,?)", (f"o{oid}", prod, val))
    if include_2017:  # 同比测试用：去年同期有数据即可
        for state, val in (("SP", 90), ("RJ", 80)):
            oid += 1
            cust, prod = ("c_sp", "pA") if state == "SP" else ("c_rj", "pB")
            con.execute("INSERT INTO orders VALUES (?,?,?,?)",
                        (f"o{oid}", cust, "2017-06-15 10:00:00", "delivered"))
            con.execute("INSERT INTO order_items VALUES (?,?,?)", (f"o{oid}", prod, val))
    con.commit()
    return con


@pytest.fixture
def db(tmpdir_clean):
    return _build_db(tmpdir_clean / "surp.db")


def _state_row(result):
    return next(r for r in result["dims"] if r["dim"] == "state")


# ---------------- 标注正确性 + 排序不变 ----------------

def test_surprise_flags_abnormal_segment(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    assert r["ok"] and r["is_abnormal"]
    surp = _state_row(r).get("surprise") or {}
    assert surp["SP"]["surprise"] is True and surp["SP"]["z"] >= 2.0
    assert surp["RJ"]["surprise"] is False and surp["RJ"]["z"] < 2.0
    assert surp["SP"]["hist_points"] >= 3 and surp["SP"]["hist_std"] > 0


def test_abs_ranking_unchanged(db):
    """|delta| 贡献量排序是业务语义，不因显著性改序。

    analyze 的 top_contributors 每维只取 |delta| 最大的分段：
    RJ(-85) 是贡献量第一名但属常规波动（z≈1.4），
    真正的异常段 SP(-60) 屈居其后——正是"A1 要补的缺口"的最小复现。
    """
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    tops = r["top_contributors"]
    assert len(tops) == 1  # 单维度：每维一条
    assert tops[0]["key"] == "RJ" and tops[0]["delta"] == -85
    # 回挂字段：贡献量第一名是常规段
    assert tops[0]["surprise"] is False and tops[0]["z_score"] < 2.0
    # 异常段在 dims 明细里完整可见，且进入 abnormal_drivers
    surp = _state_row(r)["surprise"]
    assert surp["SP"]["surprise"] is True and surp["SP"]["z"] >= 2.0
    assert "SP" in [c["key"] for c in r["abnormal_drivers"]]


def test_abnormal_drivers_list(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    ab = r.get("abnormal_drivers") or []
    keys = [c["key"] for c in ab]
    assert "SP" in keys and "RJ" not in keys
    assert all(c["z_score"] >= 2.0 for c in ab)
    meta = r.get("surprise_meta")
    assert meta and meta["z_threshold"] == 2.0 and meta["min_hist_points"] == 3


def test_drill_surprise_within_path(db):
    """下钻的显著性尺子必须是**路径内**的（SP 州内品类的历史），不是全局的。"""
    r = drill(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
              path=[{"dim": "state", "value": "SP"}], next_dims=["category"])
    assert r["ok"]
    cat_row = next(x for x in r["dims"] if x["dim"] == "category")
    surp = cat_row.get("surprise") or {}
    assert surp.get("alimentos", {}).get("surprise") is True
    assert any(c["key"] == "alimentos" for c in (r.get("abnormal_drivers") or []))


# ---------------- 算不出 → 显式 null + 原因，不硬凑 ----------------

def test_yoy_not_supported(tmpdir_clean):
    con2 = _build_db(tmpdir_clean / "yoy.db", include_2017=True)
    r = analyze(CFG, con2, "gmv", current_spec="2018-06", comparison="yoy",
                dims=["state"], threshold_pct=0.05)
    assert r["ok"] and r["is_abnormal"]
    row = _state_row(r)
    assert "surprise" not in row
    assert "surprise_note" in row and "环比" in row["surprise_note"]
    assert "abnormal_drivers" not in r


def test_insufficient_history(tmpdir_clean):
    con = _build_db(tmpdir_clean / "short.db",
                    months={"2018-05": {"SP": 100}, "2018-06": {"SP": 40}})
    r = analyze(CFG, con, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    assert r["ok"] and r["is_abnormal"]
    surp = _state_row(r).get("surprise") or {}
    assert surp["SP"]["z"] is None and surp["SP"]["surprise"] is None
    assert "不足" in surp["SP"]["note"]
    assert "abnormal_drivers" not in r


def test_threshold_configurable(db, monkeypatch):
    """阈值可调：调到 100 后任何分段都不标记（读 settings，不写死常量）。"""
    real_get = attribution._config.get
    monkeypatch.setattr(
        attribution._config, "get",
        lambda p, d=None: 100.0 if p == "attribution.surprise_z_threshold" else real_get(p, d))
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    surp = _state_row(r).get("surprise") or {}
    assert surp["SP"]["z"] is not None and surp["SP"]["surprise"] is False
    assert "abnormal_drivers" not in r


def test_surprise_can_be_disabled(db, monkeypatch):
    """回退路径：总开关关闭后不跑任何历史查询，归因主结果一字不变。

    全量 Olist 库上显著性层有可观的额外 GROUP BY 开销，延迟敏感场景需要
    一条零开销的关闭路径；关闭时不能悄悄留下半截 surprise 字段。
    """
    real_get = attribution._config.get
    monkeypatch.setattr(
        attribution._config, "get",
        lambda p, d=None: False if p == "attribution.surprise_enabled" else real_get(p, d))
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    assert r["ok"] and r["is_abnormal"]
    assert r.get("surprise_disabled") is True
    assert "abnormal_drivers" not in r and "surprise_meta" not in r
    assert _state_row(r).get("surprise") is None
    assert all("z_score" not in c for c in r["top_contributors"])
    # 主排序与 delta 算术不受影响
    assert r["top_contributors"][0]["key"] == "RJ"
    assert _state_row(r)["delta"]["SP"] == -60.0


# ---------------- 结论文案：有异常段才附加 ----------------

def test_summarize_mentions_abnormal_drivers(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", previous_spec="2018-05",
                dims=["state"], threshold_pct=0.05)
    text = summarize(r)  # 无 LLM → 确定性兜底
    # 文案用维度值的中文标签（state 的 SP → 圣保罗），不是原始码
    assert "显著异常" in text and "圣保罗" in text
    assert "5.7σ" in text


def test_summarize_unchanged_without_abnormal():
    """无异常段时文案与旧版逐字一致（不引入任何新词）。"""
    base_result = {"ok": True, "metric": "gmv", "metric_name": "GMV",
                   "current_total": 100.0, "previous_total": 80.0,
                   "change": 20.0, "change_pct": 0.25, "comparison": "mom",
                   "top_contributors": [{"dim": "state", "key": "SP",
                                         "desc": "州「SP」变化+20.00",
                                         "pct_of_change": 1.0}]}
    assert "显著异常" not in summarize(dict(base_result))
    with_ab = dict(base_result)
    with_ab["abnormal_drivers"] = [{"dim": "state", "dim_name": "州", "key": "SP",
                                    "key_label": "SP", "delta": 20.0, "z_score": 5.0,
                                    "desc": "州「SP」变化+20.00，为自身历史波动的 5.0σ"}]
    text = summarize(with_ab)
    assert "显著异常" in text and "5.0σ" in text
