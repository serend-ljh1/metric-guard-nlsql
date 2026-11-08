"""同比（YoY）比较基期测试。

老师要求的是「同环比」，而旧实现只做「当期 vs 上一期/上月」的环比。本文件锁定：
  - 同比窗口 = 当期整段窗口平移一年（去年同期）；
  - 同比标签可再解析（HITL / 结果展示都能复用）；
  - 意图层从问题原文确定性识别「同比」；
  - analyze 真正按同比口径取到去年同期数据（不是把环比结果换个名字）。
"""
from __future__ import annotations

import datetime
import sqlite3

import pytest

from sqlpa import config as _config
from sqlpa.business import attribution
from sqlpa.business.attribution import analyze
from sqlpa.business.metric_config import load_config
from sqlpa.business.metric_matcher import detect_comparison, match

CFG = load_config()
ASOF = datetime.date(2018, 10, 17)


@pytest.fixture(autouse=True)
def _pin_asof():
    """把数据基准日钉在 2018-10，让相对时间词与经济时代数据窗口对齐。"""
    _config.set_data_asof(ASOF)
    yield
    _config.set_data_asof(None)


# ---------------- 窗口解析 ----------------

def test_yoy_window_is_year_ago_month():
    assert attribution._previous_window("2018-06", ASOF, "yoy") == (
        datetime.date(2017, 6, 1), datetime.date(2017, 7, 1))
    assert attribution._previous_window("本月", ASOF, "yoy") == (
        datetime.date(2017, 10, 1), datetime.date(2017, 11, 1))


def test_yoy_label_is_parsable():
    label = attribution._prev_label("2018-06", ASOF, "yoy")
    assert label == "2017-06"
    # 标签必须能被 _resolve_window 解析回同一窗口（HITL 重跑依赖）
    assert attribution._resolve_window(label, ASOF) == (
        datetime.date(2017, 6, 1), datetime.date(2017, 7, 1))


def test_mom_window_unchanged_by_default():
    """默认仍是环比：显式传 mom / 不传，都退一个月。"""
    assert attribution._previous_window("2018-06", ASOF) == (
        datetime.date(2018, 5, 1), datetime.date(2018, 6, 1))
    assert attribution._previous_window("2018-06", ASOF, "mom") == (
        datetime.date(2018, 5, 1), datetime.date(2018, 6, 1))
    assert attribution._prev_label("2018-06", ASOF) == "2018-05"


def test_leap_day_shifts_to_feb_28():
    """2020-02-29 的去年同期在平年不存在 → 回落到 2019-02-28，而不是抛异常。"""
    assert attribution._shift_year_date(datetime.date(2020, 2, 29)) == \
        datetime.date(2019, 2, 28)


def test_comparison_mode_normalization():
    assert attribution.comparison_mode("同比") == "yoy"
    assert attribution.comparison_mode("yoy") == "yoy"
    assert attribution.comparison_mode("比去年同期") == "yoy"
    assert attribution.comparison_mode(None, "上月") == "mom"


# ---------------- 意图识别 ----------------

@pytest.mark.parametrize("question", [
    "本月 GMV 同比怎么样",
    "GMV 比去年同期跌了多少",
    "和去年同期相比 GMV 有什么变化",
    "GMV YoY 表现如何",
])
def test_detect_comparison_positive(question):
    assert detect_comparison(question) == "yoy"


@pytest.mark.parametrize("question", [
    "本月 GMV 是多少",
    "GMV 去年同期是多少",          # 裸「去年同期」是取数，不是同比比较
    "GMV 比上月涨了多少",
])
def test_detect_comparison_negative(question):
    assert detect_comparison(question) is None


def test_match_carries_comparison():
    assert match("本月 GMV 同比如何", CFG).comparison == "yoy"
    assert match("本月 GMV 是多少", CFG).comparison is None


# ---------------- 端到端：同比真的取到去年同期 ----------------

@pytest.fixture
def db(tmpdir_clean):
    """2017-06=300（去年同期）、2018-05=100（上月）、2018-06=200（当期）。

    环比基期（上月）与同比基期（去年同期）数值刻意不同，
    才能证明 comparison="yoy" 真的换了取数窗口，而不是换了个标签。
    """
    p = tmpdir_clean / "yoy.db"
    con = sqlite3.connect(p)
    con.executescript("""
      CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT,
        order_purchase_timestamp TEXT, order_status TEXT);
      CREATE TABLE order_items(order_id TEXT, product_id TEXT, price REAL);
      CREATE TABLE products(product_id TEXT, product_category_name TEXT);
      CREATE TABLE customers(customer_id TEXT, customer_state TEXT);
      INSERT INTO customers VALUES ('c1','SP'),('c2','RJ');
      INSERT INTO orders VALUES
        ('o1','c1','2017-06-05','delivered'),
        ('o2','c2','2018-05-05','delivered'),
        ('o3','c1','2018-06-05','delivered');
      INSERT INTO order_items VALUES ('o1','p1',300),('o2','p1',100),('o3','p1',200);
      INSERT INTO products VALUES ('p1','alimentos');
    """)
    con.commit()
    yield con
    con.close()


def test_analyze_yoy_uses_year_ago_window(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", dims=["state"],
                threshold_pct=0.0, comparison="yoy")
    assert r["ok"] is True
    assert r["comparison"] == "yoy"
    assert r["current_total"] == 200.0
    assert r["previous_total"] == 300.0      # 去年同期，而不是上月的 100
    assert r["previous_spec"] == "2017-06"
    assert r["change_pct"] == pytest.approx(-0.3333, abs=1e-3)


def test_analyze_default_is_mom(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", dims=["state"],
                threshold_pct=0.0)
    assert r["comparison"] == "mom"
    assert r["previous_total"] == 100.0      # 上月
    assert r["previous_spec"] == "2018-05"


def test_drill_and_factorize_accept_yoy(db):
    d = attribution.drill(CFG, db, "gmv", current_spec="2018-06",
                          path=[{"dim": "state", "value": "SP"}],
                          next_dims=["category"], comparison="yoy")
    assert d["comparison"] == "yoy" and d["previous_spec"] == "2017-06"

    f = attribution.factorize(CFG, db, "gmv", current_spec="2018-06", comparison="yoy")
    assert f["ok"] and f["comparison"] == "yoy" and f["previous_spec"] == "2017-06"


def test_summarize_labels_yoy(db):
    r = analyze(CFG, db, "gmv", current_spec="2018-06", dims=[], threshold_pct=0.0,
                comparison="yoy")
    text = attribution.summarize(r)
    assert "去年同期" in text
