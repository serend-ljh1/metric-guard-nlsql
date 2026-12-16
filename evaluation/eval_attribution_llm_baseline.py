"""
evaluation/eval_attribution_llm_baseline.py
===========================================
归因层对照：确定性引擎 vs 纯 LLM。

两种对照模式（**结论口径不同，不可混引**）：

1. ``--mode table``（旧口径，保留用于复现历史报告）
   把评测侧 SQL 算好的「每段 上月/本月 GMV」整表喂给 LLM，让它做减法取 |变动| 最大。
   ⚠️ 这条对照把口径选择、SQL 编写、聚合、过滤都替 LLM 做完了，LLM 只需 argmax，
   与引擎在同一个算术任务上必然高度一致。**它测不出引擎的价值**，仅作历史基线保留。

2. ``--mode e2e``（默认，端到端）
   只给 LLM「问题 + 库 schema + 指标口径（自然语言）」，由 LLM **自己写 SQL**，
   评测侧执行它的 SQL 再判 top-1。测的是「口径能不能正确落成 SQL、聚合对不对」，
   这正是引擎（确定性编译）与纯 LLM 生成 SQL 的真实差异所在。

两臂判分尺子一致：
  - 引擎命中来自 ``reports/attribution.json``（其判定基于评测侧独立 SQL 复算的真值表）；
  - LLM 命中 = 它自己的 SQL 结果按 |delta| 降序里，注入段排第一且方向为降。
  - 口径校验：LLM SQL 的当期/上期合计与真值合计相对误差 ≤0.5% 才算口径正确，
    口径错误一律计 miss（并单列 ``caliber_ok`` 率，避免把"口径错但碰巧排序对"算命中）。

统计检验（两臂逐题配对）：
  - McNemar 精确二项检验（b=引擎对/LLM错，c=引擎错/LLM对）；
  - 配对 bootstrap 95% CI（命中率差）；
  - 各臂 Wilson 95% CI。

用法：
    python evaluation/eval_attribution_llm_baseline.py --mode e2e --limit 0 --seed 20260920
    python evaluation/eval_attribution_llm_baseline.py --mode table --limit 28 --seed 20260920
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import shutil
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from evaluation import eval_attribution as _ea  # noqa: E402

_LABEL = {"state": "州", "category": "品类"}
_FRAG = {"state": "c.customer_state", "category": "p.product_category_name"}
_JOIN = {
    "state": ("JOIN order_items oi ON o.order_id=oi.order_id "
              "JOIN customers c ON o.customer_id=c.customer_id"),
    "category": ("JOIN order_items oi ON o.order_id=oi.order_id "
                 "JOIN products p ON oi.product_id=p.product_id"),
}


# ---------------------------------------------------------------- 注入与真值

def _copy_and_inject(real_db: str, dim: str, value: str, cur_spec: str,
                     factor: float) -> Tuple[Path, sqlite3.Connection]:
    """拷贝真库 → 注入真因 → 返回**注入后的临时库**（供 LLM SQL 执行 / 真值复算）。"""
    c0, c1 = _ea.attribution._range_spec(cur_spec)
    _ea._TMP.mkdir(parents=True, exist_ok=True)
    work = _ea._TMP / f"att-{'e2e' if factor < 1.0 else 'base'}-{uuid.uuid4().hex[:10]}.db"
    shutil.copyfile(real_db, work)
    con = sqlite3.connect(work)
    _ea._INJECT_FN[dim](value, c0, c1, factor, con)
    con.commit()
    return work, con


def _truth_agg(con: sqlite3.Connection, dim: str, cur_spec: str, prev_spec: str,
               k: int = 0) -> tuple:
    """评测侧独立聚合：两期**并集**的分段表 + 当期/上期总 GMV + 表内合计自校验。

    公平性要点：
      1. 表取**两期并集**、缺失记 0（某段塌成 0 也是主因，不能因为"当期不存在"被藏起来）；
      2. 表与合计使用**同一套 FROM/WHERE**（NULL 段作为一行"（未标注）"保留）；
      3. 默认 k=0 表示全量段，排序只按当期体量（中性顺序，不泄漏 |变动| 排名）。
    """
    if not prev_spec:
        prev_spec = _ea.attribution._prev_label(cur_spec, _ea.attribution._now())
    c0, c1 = _ea.attribution._range_spec(cur_spec)
    p0, p1 = _ea.attribution._range_spec(prev_spec)
    frag, join = _FRAG[dim], _JOIN[dim]
    base_where = (f"o.order_status!='canceled' AND {frag} IS NOT NULL AND "
                  f"o.order_purchase_timestamp>={p0} AND o.order_purchase_timestamp<{c1}")
    limit_sql = f" LIMIT {int(k)}" if k and k > 0 else ""
    rows = con.execute(
        f"SELECT {frag} AS d, "
        f" COALESCE(SUM(CASE WHEN o.order_purchase_timestamp>={c0} "
        f"                   AND o.order_purchase_timestamp<{c1} THEN oi.price END), 0) AS cur, "
        f" COALESCE(SUM(CASE WHEN o.order_purchase_timestamp>={p0} "
        f"                   AND o.order_purchase_timestamp<{c0} THEN oi.price END), 0) AS prev "
        f"FROM orders o {join} WHERE {base_where} GROUP BY {frag} "
        f"ORDER BY cur DESC{limit_sql}"
    ).fetchall()
    totals = con.execute(
        f"SELECT "
        f" COALESCE(SUM(CASE WHEN o.order_purchase_timestamp>={c0} "
        f"                   AND o.order_purchase_timestamp<{c1} THEN oi.price END), 0) AS cur, "
        f" COALESCE(SUM(CASE WHEN o.order_purchase_timestamp>={p0} "
        f"                   AND o.order_purchase_timestamp<{c0} THEN oi.price END), 0) AS prev "
        f"FROM orders o {join} WHERE {base_where}"
    ).fetchone()
    table_sum = (sum(r[1] or 0 for r in rows), sum(r[2] or 0 for r in rows))
    sums_match = abs(table_sum[0] - (totals[0] or 0)) < 0.01 and \
        abs(table_sum[1] - (totals[1] or 0)) < 0.01
    return rows, (totals[0] or 0, totals[1] or 0), sums_match


def _inject_and_query(real_db: str, dim: str, value: str, cur_spec: str,
                      factor: float, k: int = 0,
                      prev_spec: Optional[str] = None) -> tuple:
    """table 模式用：copy→注入→独立聚合→删除临时库。

    参数顺序保持旧签名（``factor, k`` 在前）以兼容既有调用方/测试；
    ``prev_spec`` 走关键字，缺失时由 ``_truth_agg`` 按基准日推导。
    """
    work, con = _copy_and_inject(real_db, dim, value, cur_spec, factor)
    try:
        rows, totals, sums_match = _truth_agg(con, dim, cur_spec, prev_spec, k)
    finally:
        con.close()
        work.unlink(missing_ok=True)
    return rows, totals, sums_match


# ---------------------------------------------------------------- table 模式

def _prompt_table(dim: str, rows: List[tuple], totals: tuple) -> str:
    """旧口径：喂已聚合好的表。保留只为复现历史结论。"""
    cur_t, prev_t = totals
    chg = (cur_t - prev_t) / prev_t if prev_t else 0.0
    name = _LABEL[dim]
    lines = [f"- {seg}: 上月 {prev:.2f}, 本月 {cur:.2f}" for seg, cur, prev in rows]
    return (
        f"月度GMV归因判断题。某电商平台按{name}统计的GMV(上月 vs 本月)如下。\n"
        f"本月GMV合计={cur_t:.2f}，上月={prev_t:.2f}，总变动 {chg:+.1%}。\n"
        + "\n".join(lines) +
        f"\n请先对每个{name}计算**变动量 = 本月 − 上月**，再回答："
        f"本月GMV相对上月的变化，主要由哪一个{name}的变动主导"
        f"（即变动量**绝对值最大**的那一个）。\n"
        f"你拥有与确定性引擎完全相同的原始数据，可以做减法，不要只按体量大小判断。\n"
        f"只输出一个 JSON，格式 {{\"top\":\"<该{name}的名称>\"}}；"
        f"若数据确实不足或无法确定则输出 {{\"top\":null}}。不要其他任何文字。"
    )


_prompt = _prompt_table          # 兼容既有测试/外部调用的旧函数名


def _parse_top(text: str, candidates: Optional[List[str]] = None) -> Optional[str]:
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"```(?:json)?", "", t)
    m = re.search(r"\{.*?\}", t, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
        except Exception:  # noqa: BLE001
            obj = None
        if obj:
            v = obj.get("top")
            if isinstance(v, str) and v:
                return v
            if v is None or str(v).strip() in ("", "null", "None"):
                return None
    m2 = re.search(r'["\u201c]?top["\u201d]?\s*[:：]\s*["\u201c\']?([^"\u201d\'\s][^"\u201d\']*)'
                   r'["\u201d\']?', text, re.S)
    if m2:
        val = m2.group(1).strip().rstrip("}")
        if val and re.search(r"^(null|None)$", val, re.I):
            return None
        if val:
            return val
    if candidates:
        for cand in sorted(candidates, key=len, reverse=True):
            if cand and cand in text:
                return cand
    if re.search(r"null|无法确定|无法判断|None|不确定", text or "", re.I):
        return None
    return None


def run_case_table(llm, real_db: str, case: Dict, topk: int) -> Dict:
    dim, value = case["dim"], case["value"]
    cur_spec, prev_spec = case["current_spec"], case["previous_spec"]
    factor = 1.0 - case["inject_pct"]
    rows, totals, sums_match = _inject_and_query(
        real_db, dim, value, cur_spec, factor, topk, prev_spec=prev_spec)
    text = str(llm.complete(_prompt_table(dim, rows, totals)))
    llm_top = _parse_top(text, candidates=[str(r[0]) for r in rows][:topk or len(rows)])
    return {
        "mode": "table",
        "dim": dim, "value": value, "period": cur_spec, "previous_spec": prev_spec,
        "inject_pct": case["inject_pct"],
        "table_rows": len(rows), "table_sums_match_totals": bool(sums_match),
        "engine_top": case.get("dim_top_key"), "engine_hit": bool(case.get("hit")),
        "llm_top": llm_top,
        "llm_hit": bool(llm_top is not None and llm_top == value),
        "agree_with_engine": bool(llm_top is not None and llm_top == case.get("dim_top_key")),
        "parse_fail": bool(llm_top is None),
        "sql_ok": None, "caliber_ok": None, "llm_top3_hit": None,
        "raw": text,
    }


# ---------------------------------------------------------------- e2e 模式

_BANNED_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum)\b",
    re.I)


def _prompt_e2e(dim: str, cur_spec: str, prev_spec: str) -> str:
    """端到端：只给问题 + schema + 口径，**不给任何聚合结果**。"""
    name = _LABEL[dim]
    c0, c1 = _ea.attribution._range_spec(cur_spec)
    p0, p1 = _ea.attribution._range_spec(prev_spec)
    return (
        "你是数据分析师。SQLite 数据库表结构如下：\n"
        "orders(order_id TEXT, customer_id TEXT, order_purchase_timestamp TEXT, order_status TEXT)\n"
        "order_items(order_id TEXT, product_id TEXT, price REAL)\n"
        "products(product_id TEXT, product_category_name TEXT)\n"
        "customers(customer_id TEXT, customer_state TEXT)\n\n"
        f"问题：GMV 从 {prev_spec}（{p0} ~ {p1}，左闭右开）到 {cur_spec}（{c0} ~ {c1}，左闭右开）"
        f"的变化，主要由哪个{name}的变动主导（按变动量绝对值最大判断）？\n"
        "指标口径：GMV = 非取消订单（order_status != 'canceled'）的 order_items.price 之和。\n"
        f"请写一条 SQLite 查询，返回三列且顺序固定：seg（{name}取值）、cur（当期 GMV）、"
        f"prev（上期 GMV）。要求覆盖两期并集，某期缺失记 0。\n"
        "必须返回**所有分段**，不要用 LIMIT 截断（评测侧会自己排序取主因）。\n"
        "只输出 SQL，不要解释，不要输出 markdown 围栏。\n"
    )


def _extract_sql(text: str) -> Tuple[Optional[str], Optional[str]]:
    """从 LLM 输出里抽一条只读 SQL；返回 (sql, err)。支持 CTE（WITH ... AS ...）。"""
    t = re.sub(r"```(?:sql)?", "", str(text or "")).strip()
    m_sel = re.search(r"\bselect\b", t, re.I)
    if not m_sel:
        return None, "未找到 SELECT"
    start = m_sel.start()
    # 若 SELECT 之前紧邻一个 `WITH name AS (`，说明是 CTE —— 起点要提前到 WITH，
    # 否则会从 SELECT 截断，留下悬空的右括号（实测 qwen 就会这么写）。
    for mm in re.finditer(r"\bwith\b", t[:start], re.I):
        if re.match(r"\s+[\w\"`]+\s+as\s*\(", t[mm.end():], re.I):
            start = mm.start()
            break
    sql = t[start:].strip()
    parts = [p.strip() for p in sql.split(";") if p.strip()]
    if len(parts) != 1:
        return None, f"仅允许单条语句（解析到 {len(parts)} 条）"
    sql = parts[0]
    if _BANNED_SQL.search(sql):
        return None, "包含非只读语句"
    return sql, None


def _exec_llm_sql(con: sqlite3.Connection, sql: str) -> Tuple[Optional[List[tuple]], Optional[str]]:
    """执行 LLM 的 SQL；要求恰好 3 列（seg, cur, prev）。"""
    try:
        cur = con.execute(sql)
        rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"
    if not rows:
        return None, "查询无结果"
    if len(rows[0]) != 3:
        return None, f"列数应为 3（seg,cur,prev），实际 {len(rows[0])}"
    out = []
    for r in rows:
        seg = r[0]
        seg = "（未标注）" if seg is None else str(seg)
        try:
            out.append((seg, float(r[1] or 0), float(r[2] or 0)))
        except (TypeError, ValueError):
            return None, "cur/prev 不是数值"
    return out, None


def _rank_of(table: Dict[str, float], value: str) -> Tuple[Optional[int], Optional[float]]:
    """在 LLM 自己的 delta 表里按 |delta| 降序取排名。"""
    if not table:
        return None, None
    ranked = sorted(table.items(), key=lambda kv: abs(kv[1]), reverse=True)
    for i, (k, v) in enumerate(ranked, start=1):
        if k == value:
            return i, v
    return None, None


def run_case_e2e(llm, real_db: str, case: Dict) -> Dict:
    dim, value = case["dim"], case["value"]
    cur_spec, prev_spec = case["current_spec"], case["previous_spec"]
    factor = 1.0 - case["inject_pct"]

    work, con = _copy_and_inject(real_db, dim, value, cur_spec, factor)
    try:
        truth_rows, truth_totals, _sums = _truth_agg(con, dim, cur_spec, prev_spec, 0)
        truth_delta = {str(r[0]): float(r[1] or 0) - float(r[2] or 0) for r in truth_rows}
        truth_value_delta = truth_delta.get(value)

        text = str(llm.complete(_prompt_e2e(dim, cur_spec, prev_spec)))
        sql, sql_err = _extract_sql(text)
        llm_rows, exec_err = (None, sql_err) if sql is None else _exec_llm_sql(con, sql)
    finally:
        con.close()
        work.unlink(missing_ok=True)

    err = sql_err or exec_err
    sql_ok = llm_rows is not None
    caliber_ok = False
    llm_table: Dict[str, float] = {}
    if sql_ok:
        cur_sum = sum(r[1] for r in llm_rows)
        prev_sum = sum(r[2] for r in llm_rows)
        # 口径正确 = 沿用同一 GMV 定义与时间窗（合计与真值相对误差 ≤0.5%）
        caliber_ok = (abs(cur_sum - truth_totals[0]) <= max(0.005 * abs(truth_totals[0]), 1.0)
                      and abs(prev_sum - truth_totals[1]) <= max(0.005 * abs(truth_totals[1]), 1.0))
        llm_table = {seg: cur - prev for seg, cur, prev in llm_rows}
    rank, llm_delta = _rank_of(llm_table, value)
    llm_top = None
    if llm_table:
        top_seg = max(llm_table, key=lambda k: abs(llm_table[k]))
        llm_top = top_seg
    llm_hit = bool(caliber_ok and rank == 1 and (llm_delta or 0) < 0)
    llm_top3_hit = bool(caliber_ok and rank is not None and rank <= 3 and (llm_delta or 0) < 0)
    return {
        "mode": "e2e",
        "dim": dim, "value": value, "period": cur_spec, "previous_spec": prev_spec,
        "inject_pct": case["inject_pct"],
        "engine_top": case.get("dim_top_key"), "engine_hit": bool(case.get("hit")),
        "truth_value_delta": truth_value_delta,
        "truth_totals": list(truth_totals),
        "sql": sql, "sql_error": err, "sql_ok": sql_ok,
        "caliber_ok": caliber_ok, "llm_rows": len(llm_rows or []),
        "llm_top": llm_top, "llm_rank": rank, "llm_delta": llm_delta,
        "llm_hit": llm_hit, "llm_top3_hit": llm_top3_hit,
        "parse_fail": not sql_ok,
        "agree_with_engine": bool(llm_top is not None and llm_top == case.get("dim_top_key")),
        "raw": text,
    }


# ---------------------------------------------------------------- 统计检验

def mcnemar_exact(b: int, c: int) -> float:
    """配对 McNemar 精确检验（不一致格 b/c 的二项检验，双侧）。"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p_one = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * p_one)


def wilson_ci(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    """二项比例的 Wilson 95% 置信区间（小样本比 Wald 稳）。"""
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    center = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, center - half), min(1.0, center + half)


def paired_bootstrap_ci(diffs: List[int], iters: int = 5000,
                        alpha: float = 0.05, seed: int = 20260920) -> Tuple[float, float]:
    """配对 bootstrap 区间：对逐题差值(engine_hit - llm_hit)重采样。"""
    if not diffs:
        return 0.0, 0.0
    rng = random.Random(seed)
    n = len(diffs)
    means = []
    for _ in range(iters):
        means.append(sum(diffs[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    lo = means[int(math.floor(alpha / 2 * iters))]
    hi = means[int(math.ceil((1 - alpha / 2) * iters)) - 1]
    return lo, hi


def summarize_stats(results: List[Dict], llm_key: str = "llm_hit") -> Dict:
    """两臂配对统计：单臂 CI + McNemar + 配对差值 bootstrap。"""
    n = len(results)
    if n == 0:
        return {"n": 0}
    e_hit = sum(1 for r in results if r["engine_hit"])
    l_hit = sum(1 for r in results if r.get(llm_key))
    b = sum(1 for r in results if r["engine_hit"] and not r.get(llm_key))
    c = sum(1 for r in results if not r["engine_hit"] and r.get(llm_key))
    diffs = [int(bool(r["engine_hit"])) - int(bool(r.get(llm_key))) for r in results]
    e_ci = wilson_ci(e_hit, n)
    l_ci = wilson_ci(l_hit, n)
    boot = paired_bootstrap_ci(diffs, seed=20260920)
    return {
        "n": n,
        "engine_hits": e_hit, "llm_hits": l_hit,
        "engine_top1": round(e_hit / n, 4), "llm_top1": round(l_hit / n, 4),
        "engine_wilson95": [round(e_ci[0], 4), round(e_ci[1], 4)],
        "llm_wilson95": [round(l_ci[0], 4), round(l_ci[1], 4)],
        "diff": round((e_hit - l_hit) / n, 4),
        "diff_bootstrap95": [round(boot[0], 4), round(boot[1], 4)],
        "mcnemar": {"b_engine_only": b, "c_llm_only": c,
                    "exact_p": round(mcnemar_exact(b, c), 4)},
    }


# ---------------------------------------------------------------- 主流程

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="归因：确定性引擎 vs 纯 LLM 对照（table / e2e）")
    ap.add_argument("--mode", choices=["e2e", "table"], default="e2e",
                    help="e2e=只给问题+schema 让 LLM 自己写 SQL（默认）；table=旧口径（喂预聚合表）")
    ap.add_argument("--cases", default=str(ROOT / "evaluation" / "reports" / "attribution.json"))
    ap.add_argument("--db", default=None, help="真库；默认解析到全量库")
    ap.add_argument("--limit", type=int, default=30,
                    help="最多跑多少条 LLM（控 token/时间）；0 = 全部有效判题")
    ap.add_argument("--seed", type=int, default=20260920,
                    help="分层抽样随机种子（固定种子 → 抽样可复现、不是事后挑好看的子集）")
    ap.add_argument("--topk-table", type=int, default=0,
                    help="[仅 table 模式] 喂给 LLM 的分段表行数；0=全量段")
    ap.add_argument("--model", default=None)
    ap.add_argument("--workers", type=int, default=1,
                    help="并发线程数（默认 1=顺序；>1 时每线程独立客户端，结果仍按抽样顺序汇总）")
    ap.add_argument("--debug", action="store_true", help="打印每条 LLM 原始输出")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    import os
    from dotenv import load_dotenv
    load_dotenv()
    from sqlpa.config import ensure_utf8_console, repo_relative, resolve_db_path
    from sqlpa.llm.openai_compat import OpenAICompatLLM
    ensure_utf8_console()

    real = args.db or (resolve_db_path()[0] if isinstance(resolve_db_path(), tuple)
                       else resolve_db_path())
    model = args.model or os.environ.get("LLM_MODEL") or "deepseek-v4.1-flash-1017"
    llm = OpenAICompatLLM(model=model, temperature=0.0,
                          model_pool=[model], max_retries=2, timeout=180,
                          total_timeout=300)
    print(f"模式：{args.mode}  模型：{model}  真库：{real}")

    data = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    valid = [c for c in data["attribution"]["details"] if c.get("is_abnormal")]
    # ---- 分层抽样：按 (维度 × 期 × 注入档) 分层后**固定种子**随机抽，覆盖全部三层 ----
    strata: Dict[tuple, List[Dict]] = {}
    for c_ in valid:
        strata.setdefault((c_["dim"], c_["current_spec"], c_["inject_pct"]), []).append(c_)
    rng = random.Random(args.seed)
    picked: List[Dict] = []
    for key in sorted(strata):
        bucket = sorted(strata[key], key=lambda x: (x["value"],))
        rng.shuffle(bucket)
        picked.append(bucket[0])                      # 每层至少 1 条 → 覆盖面不偏
    rest = [c_ for c_ in valid if c_ not in picked]
    rng.shuffle(rest)
    picked += rest
    if args.limit and args.limit > 0:
        picked = picked[:args.limit]
    print(f"可用有效判题 {len(valid)} 条；分层 {len(strata)} 层，种子 {args.seed}，"
          f"跑 {len(picked)} 条（每层至少 1 条，其余随机补足）")

    def _emit(r: Dict) -> None:
        if args.mode == "e2e":
            mark = "H   " if r["llm_hit"] else ("SQLX" if not r["sql_ok"] else
                                               ("CAL " if not r["caliber_ok"] else "MISS"))
            print(f"  [{mark}] {r['dim']}='{r['value']}' @{r['period']}"
                  f"(注入{r['inject_pct']:.0%}) engine_top={r['engine_top']} "
                  f"llm_top={r['llm_top']} rank={r['llm_rank']} "
                  f"caliber={'ok' if r['caliber_ok'] else 'bad'}"
                  + (f" err={r['sql_error']}" if r["sql_error"] else ""), flush=True)
        else:
            mark = "H   " if r["llm_hit"] else ("X   " if not r["parse_fail"] else "PARSE")
            print(f"  [{mark}] {r['dim']}='{r['value']}' @{r['period']}"
                  f"(注入{r['inject_pct']:.0%}) engine_top={r['engine_top']} llm_top={r['llm_top']}",
                  flush=True)
        if args.debug:
            print("       RAW:", str(r["raw"])[:240].replace(chr(10), " "), flush=True)

    results: List[Dict] = []
    if args.workers and args.workers > 1 and len(picked) > 1:
        import threading
        from concurrent.futures import ThreadPoolExecutor
        _tl = threading.local()

        def _thread_llm() -> OpenAICompatLLM:
            if not hasattr(_tl, "llm"):
                _tl.llm = OpenAICompatLLM(model=model, temperature=0.0,
                                          model_pool=[model], max_retries=2, timeout=180,
                                          total_timeout=300)
            return _tl.llm

        def _run(case: Dict) -> Dict:
            if args.mode == "table":
                return run_case_table(_thread_llm(), real, case, args.topk_table)
            return run_case_e2e(_thread_llm(), real, case)

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for r in ex.map(_run, picked):
                results.append(r)
                _emit(r)
    else:
        for case in picked:
            if args.mode == "table":
                r = run_case_table(llm, real, case, args.topk_table)
            else:
                r = run_case_e2e(llm, real, case)
            results.append(r)
            _emit(r)

    n = len(results) or 1
    stats = summarize_stats(results)
    sql_ok = sum(1 for r in results if r.get("sql_ok"))
    caliber = sum(1 for r in results if r.get("caliber_ok"))
    top3 = sum(1 for r in results if r.get("llm_top3_hit"))
    print("=" * 66)
    print(f"确定性引擎 top@1: {stats['engine_hits']}/{n} = {stats['engine_top1']:.1%} "
          f"Wilson95={stats['engine_wilson95']}")
    print(f"纯 LLM     top@1: {stats['llm_hits']}/{n} = {stats['llm_top1']:.1%} "
          f"Wilson95={stats['llm_wilson95']}")
    print(f"差值(引擎−LLM): {stats['diff']:+.1%}  配对bootstrap95={stats['diff_bootstrap95']}")
    print(f"McNemar: b(引擎独对)={stats['mcnemar']['b_engine_only']} "
          f"c(LLM独对)={stats['mcnemar']['c_llm_only']} "
          f"p={stats['mcnemar']['exact_p']}")
    if args.mode == "e2e":
        print(f"LLM SQL 可执行 {sql_ok}/{n}；口径正确 {caliber}/{n}；"
              f"top@3 命中 {top3}/{n}")

    report = {
        "desc": ("同一批注入真因判题上，确定性算术引擎 vs 纯 LLM 的 top@1 对照。"
                 + ("e2e：只给问题+schema，LLM 自己写 SQL，评测侧执行后再判分。"
                    if args.mode == "e2e"
                    else "table：喂评测侧预聚合表（旧口径，仅作历史基线，不宜作为主结论）。")),
        "mode": args.mode,
        "db": repo_relative(real), "model": model, "limit": args.limit, "seed": args.seed,
        "workers": args.workers,
        "topk_table": args.topk_table if args.mode == "table" else None,
        "sampling": ("按 (维度×期×注入档) 分层，固定种子随机抽样；每层至少 1 条，"
                     "其余随机补足 —— 不是事后挑引擎表现好的时段"),
        "strata": len(strata), "valid_pool": len(valid),
        "command": ("python evaluation/eval_attribution_llm_baseline.py "
                    f"--mode {args.mode} --limit {args.limit} --seed {args.seed} "
                    f"--workers {args.workers} --model {model}"),
        "engine_basis": "replayed from attribution.json (its hits are truth-table based)",
        "stats": stats,
        # 顶层兼容字段：`run_all.py` 仍按旧键名读，保持一键汇总不因新结构而断
        "n": stats["n"],
        "engine_hits": stats["engine_hits"], "llm_hits": stats["llm_hits"],
        "engine_top1": stats["engine_top1"], "llm_top1": stats["llm_top1"],
        "llm_sql_ok": sql_ok if args.mode == "e2e" else None,
        "llm_caliber_ok": caliber if args.mode == "e2e" else None,
        "llm_top3_hits": top3 if args.mode == "e2e" else None,
        "agree_with_engine": round(
            sum(1 for r in results if r["agree_with_engine"]) / n, 4),
        "parse_fail": sum(1 for r in results if r["parse_fail"]),
        "details": results,
    }
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n产物 -> {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
